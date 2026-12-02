"""
Ansible Inventory Modul
"""
import json
import sys

import click

from mongoengine.errors import DoesNotExist

from rich.console import Console
from rich.table import Table

from application import app
from application.models.host import Host
from application.modules.debug import ColorCodes, attribute_table, \
                                    apply_debug_rules, clear_host_debug_cache
from application.modules.rule.filter import Filter
from application.modules.rule.rewrite import Rewrite
from application.helpers.cron import register_cronjob
from application.helpers.plugins import register_cli_group
from application.plugins.checkmk.models import CheckmkSettings
from application.modules.inventory import (
    list_inventory_providers,
    register_inventory_provider,
    register_inventory_provider_resolver,
    render_ansible_inventory,
)

from .models import (
    DEFAULT_PROJECT_NAME,
    AnsibleCustomVariablesRule,
    AnsibleFilterRule,
    AnsiblePlaybookFireRule,
    AnsibleProject,
    AnsibleRewriteAttributesRule,
    ensure_default_project,
)
from .rules import AnsibleVariableRule, InventoryHostSelection
from .inventory import AnsibleInventory
from .site_syncer import SyncSites

cli_ansible = register_cli_group(app, 'ansible', 'ansible',
                                 "Ansible Datasource and Debug")

#   .-- Load Rules
def load_rules(project=None):
    """
    Cache the rules feeding one Ansible inventory pass.

    `project=None` (default) resolves to the Default project — the one
    legacy project-less rules were migrated to and the one the static
    `ansible` provider serves. Pass an `AnsibleProject` to load only that
    project's rules (strict isolation). Resolving here means every caller
    (inventory, debug page, cache rebuild) sees the same rule set instead
    of the empty `project=None` slice that no rule lives in any more.

    The cache_name is namespaced per project so a cached run for one
    project cannot leak into another on the same host record.
    """
    if project is None:
        project = ensure_default_project()
    project_suffix = f'_{project.name}' if project else ''
    rule_filter = {'enabled': True, 'project': project}

    attribute_filter = Filter()
    attribute_filter.cache_name = f'ansible_filter{project_suffix}'
    attribute_filter.rules = AnsibleFilterRule.objects(**rule_filter).order_by('sort_field')

    attribute_rewrite = Rewrite()
    attribute_rewrite.cache_name = f'ansible_rewrite{project_suffix}'
    attribute_rewrite.rules = \
            AnsibleRewriteAttributesRule.objects(**rule_filter).order_by('sort_field')

    ansible_rules = AnsibleVariableRule()
    ansible_rules.cache_name = f'ansible_variables{project_suffix}'
    ansible_rules.rules = \
            AnsibleCustomVariablesRule.objects(**rule_filter).order_by('sort_field')

    return {
        'filter': attribute_filter,
        'rewrite': attribute_rewrite,
        'actions': ansible_rules,
        'cache_key': f'ansible{project_suffix}',
        'project': project,
    }
#.
#   .-- Debug Host — shared backend for CLI + HTML debug page
def _resolve_project(project_name):
    """Resolve a project name to an AnsibleProject, falling back to the
    Default project when the name is empty or unknown. Shared by the debug
    page and the CLI so both agree on which rules a name maps to."""
    if project_name:
        project = AnsibleProject.objects(name=project_name).first()
        if project:
            return project
    return ensure_default_project()


def get_ansible_debug_data(hostname, project_name=None):
    """Return debug data (attributes, extra_attributes, rule_logs) for `hostname`.

    Mirrors `get_device_debug_data` (Netbox) and `get_host_debug_data`
    (Checkmk) so the HTML debug view can reuse the shared renderer. The
    CLI variant (`debug_ansible_rules`) uses the same data but prints
    to stdout. `project_name` picks which project's rules to evaluate;
    empty means the Default project (same as the `ansible` provider).
    """
    rules = load_rules(project=_resolve_project(project_name))
    rule_logs = {}

    syncer = AnsibleInventory()
    apply_debug_rules(syncer, rules)

    db_host = clear_host_debug_cache(hostname, 'ansible')
    if not db_host:
        return None, None, None

    attributes = syncer.get_attributes(db_host, rules['cache_key'])
    extra_attributes = {}
    if attributes:
        hidden_fields = ('ansible_password', 'ansible_ssh_pass')
        extra_attributes = syncer.get_host_data(db_host, attributes['all']) or {}
        for key in list(extra_attributes.keys()):
            if key in hidden_fields:
                value = extra_attributes[key] or ''
                extra_attributes[key] = f"HIDDEN...{value[-3:]}" if value else 'HIDDEN'
        if not InventoryHostSelection(rules['project']).selects(hostname, attributes['all']):
            extra_attributes['ignore_host'] = \
                'not matched by the conditions of the Inventory Project'

    rule_logs['CustomAttributes'] = syncer.custom_attributes.debug_result()
    rule_logs['filter'] = rules['filter'].debug_result()
    rule_logs['rewrite'] = rules['rewrite'].debug_result()
    rule_logs['actions'] = rules['actions'].debug_result()

    return attributes, extra_attributes, rule_logs


@cli_ansible.command('debug_host')
@click.argument("hostname")
@click.option('--project', 'project_name', default=None,
              help='Project whose rules to evaluate (default: Default project)')
@click.option('--debug', is_flag=True, default=False)
def debug_ansible_rules(hostname, project_name, debug):  # pylint: disable=unused-argument
    """
    Print matching rules and Inventory Outcome for Host
    """
    rules = load_rules(project=_resolve_project(project_name))

    syncer = AnsibleInventory()
    apply_debug_rules(syncer, rules)

    db_host = clear_host_debug_cache(hostname, 'ansible')
    if not db_host:
        return

    attributes = syncer.get_attributes(db_host, rules['cache_key'])

    if not attributes:
        print(f"{ColorCodes.FAIL}THIS HOST IS IGNORED BY RULE{ColorCodes.ENDC}")
        return


    hidden_fields = ['ansible_password', 'ansible_ssh_pass']

    extra_attributes = syncer.get_host_data(db_host, attributes['all'])
    for attr in list(extra_attributes.keys()):
        if attr in hidden_fields:
            extra_attributes[attr] = "HIDDEN..."+ extra_attributes[attr][-3:]
    attribute_table("Full Attributes", attributes['all'])
    attributes['filtered'].update(extra_attributes)
    attribute_table("Final Attributes", attributes['filtered'])

#.
#   .-- Ansible Cache

def clear_ansible_cache():
    """
    Drop every Ansible cache slot of every host: the attribute set, the
    filter, rewrite and variable outcomes of all projects, and the custom
    attributes they are computed from.
    """
    slot_names = Host.objects.aggregate([
        {'$project': {'slot': {'$objectToArray': '$cache'}}},
        {'$unwind': '$slot'},
        {'$group': {'_id': '$slot.k'}},
    ])
    slots = [entry['_id'] for entry in slot_names
             if entry['_id'].lower().startswith('ansible')
             or entry['_id'] == 'CustomAttributeRule']
    if slots:
        Host.objects(cache__ne={}).update(
            **{f'unset__cache__{slot}': 1 for slot in slots})

def _inner_update_cache(account=False):
    """
    Update Cache of Ansible
    """
    # pylint: disable=unused-argument
    # Account Variable needed because of cronjobs
    print(f"{ColorCodes.OKGREEN}Delete current Cache{ColorCodes.ENDC}")
    clear_ansible_cache()
    print(f"{ColorCodes.OKGREEN}Build new Cache{ColorCodes.ENDC}")
    syncer = _build_ansible_provider()
    syncer.name = "Rebuild Ansible Cache"
    # Do the action which triggers the caches
    syncer.get_full_inventory(show_status=True)

@cli_ansible.command('update_cache')
def update_cache():
    """
    Update Cache for Ansible
    """
    _inner_update_cache()

#.
#   .-- Debug Filter
@cli_ansible.command('debug_filter')
@click.option('--list-rules', '-l', is_flag=True, help='List all available filter rules')
@click.option('--filter-name', '-f', default=None, help='Name of specific filter rule to test')
@click.option('--show-matched', '-m', is_flag=True,
              help='Show hosts matched by filter (will be processed)')
@click.option('--show-ignored', '-i', is_flag=True,
              help='Show hosts NOT matched (ignored by filter)')
def debug_filter(list_rules, filter_name, show_matched, show_ignored):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """
    Debug filter rules against all hosts.

    Examples:
        ansible debug_filter -l
        ansible debug_filter -m -i
        ansible debug_filter -f "MyRule" -m
        ansible debug_filter -f "MyRule" -i
    """
    console = Console()

    if list_rules:
        rules = AnsibleFilterRule.objects()
        table = Table(title="Ansible Filter Rules")
        table.add_column("Name", style="cyan")
        table.add_column("Enabled", style="green")
        table.add_column("Condition Type", style="yellow")
        table.add_column("Sort", style="magenta")
        table.add_column("Conditions", style="blue")

        for rule in rules:
            table.add_row(
                rule.name,
                "Yes" if rule.enabled else "No",
                rule.condition_typ,
                str(rule.sort_field),
                str(len(rule.conditions))
            )
        console.print(table)
        return

    with app.app_context():
        if filter_name:
            rules = AnsibleFilterRule.objects(name=filter_name, enabled=True)
            if not rules:
                console.print(f"[red]Rule '{filter_name}' not found or not enabled![/red]")
                return
        else:
            rules = AnsibleFilterRule.objects(enabled=True)

        if not rules:
            console.print("[yellow]No enabled filter rules found![/yellow]")
            return

        console.print(f"\n[green]Testing {rules.count()} filter rule(s)...[/green]\n")

        attribute_filter = Filter()
        attribute_filter.cache_name = 'ansible_filter_debug'
        attribute_filter.rules = rules.order_by('sort_field')

        # Outbound filter-rules debugger: only the active fleet would
        # actually be pushed, so we list dry-run results for that set.
        hosts = Host.get_export_hosts()
        total_hosts = hosts.count()

        console.print(f"Total active hosts in database: {total_hosts}\n")

        matched_table = Table(title="Hosts MATCHED by Filter (will be processed)")
        matched_table.add_column("Hostname", style="cyan")
        matched_table.add_column("Labels", style="yellow")

        ignored_table = Table(title="Hosts NOT matched (ignored by filter)")
        ignored_table.add_column("Hostname", style="cyan")
        ignored_table.add_column("Labels", style="yellow")

        matched_count = 0
        ignored_count = 0

        for db_host in hosts:
            hostname = db_host.hostname
            labels = str(db_host.labels)[:50] if db_host.labels else ""

            attributes = attribute_filter.get_outcomes(db_host, db_host.labels)

            if attributes.get('ignore_host'):
                ignored_count += 1
                if show_ignored:
                    ignored_table.add_row(hostname, labels)
            else:
                matched_count += 1
                if show_matched:
                    matched_table.add_row(hostname, labels)

        console.print(f"[green]Matched (will be processed): {matched_count}[/green]")
        console.print(f"[red]Ignored (filtered out): {ignored_count}[/red]")

        if matched_count > 0 and show_matched:
            console.print("\n")
            console.print(matched_table)

        if ignored_count > 0 and show_ignored:
            console.print("\n")
            console.print(ignored_table)

register_cronjob('Ansible: Build Cache', _inner_update_cache)


# .--- Inventory provider registration
# Both the CLI host inventory and the Checkmk-Sites inventory go through
# the cross-module registry so the unified
# `cmdbsyncer ansible inventory <provider>` CLI / `/api/v1/ansible/inventory`
# HTTP endpoint can serve them — and so other modules can register their
# own providers later without touching the Ansible plugin.
def _build_ansible_provider(project=None):
    """
    Fully configured AnsibleInventory rendered through `project`'s rules.

    When called without an explicit project (the static `ansible`
    provider's path) `load_rules` resolves to the Default project — that
    is what previously project-less rules were migrated to, and what the
    bundled manifest's `inventory: ansible` entries continue to mean.
    """
    rules = load_rules(project=project)
    syncer = AnsibleInventory()
    syncer.filter = rules['filter']
    syncer.rewrite = rules['rewrite']
    syncer.actions = rules['actions']
    syncer.cache_key = rules['cache_key']
    syncer.selection = InventoryHostSelection(rules['project'])
    return syncer


def _build_cmk_sites_provider():
    """Checkmk-Sites inventory used by the cmk_server_mngmt.yml playbook."""
    return SyncSites()


register_inventory_provider('ansible', _build_ansible_provider)
register_inventory_provider('cmk_sites', _build_cmk_sites_provider)

CMK_SITES_PREFIX = 'cmk_sites:'


class _CmkSitesSettingsResolver:
    """
    `cmk_sites:<settings name>` serves only the sites of one Checkmk
    Settings entry, so a server can have a site per settings.
    """

    def __call__(self, name):
        """Return a factory for `name` if it names known settings, else None."""
        if not name.startswith(CMK_SITES_PREFIX):
            return None
        settings = CheckmkSettings.objects(name=name[len(CMK_SITES_PREFIX):]).first()
        if settings is None:
            return None
        return lambda s=settings: SyncSites(settings=s)

    def list_names(self):
        """One provider name per enabled Checkmk Settings entry"""
        return [CMK_SITES_PREFIX + s.name
                for s in CheckmkSettings.objects(enabled__ne=False).only('name')]


register_inventory_provider_resolver(_CmkSitesSettingsResolver())


def cmk_sites_ssh_key(provider):
    """
    The SSH private key of the Checkmk Settings a `cmk_sites:<settings
    name>` provider names, so a run from the playbook page logs in like the
    Run Playbook button of the settings. None for any other provider.
    """
    if not provider or not provider.startswith(CMK_SITES_PREFIX):
        return None
    settings = CheckmkSettings.objects(name=provider[len(CMK_SITES_PREFIX):]).first()
    return settings.get_server_ssh_key() if settings else None


class _AnsibleProjectResolver:
    """
    Resolve dynamic provider names to per-project AnsibleInventory
    factories. Registered once at app startup; the lookup happens per
    request, so projects added or disabled at runtime via the admin UI
    take effect on the next inventory call without an app restart.
    """

    def __call__(self, name):
        """Return a factory for `name` if it is a known project, else None."""
        project = AnsibleProject.objects(name=name, enabled=True).first()
        if project is None:
            return None
        return lambda p=project: _build_ansible_provider(project=p)

    def list_names(self):
        """Enabled project names, exposed via the registry's listing API.

        The Default project is deliberately omitted: it is already served
        by the static `ansible` provider, so listing both `ansible` and
        `Default` showed two entries for the same rule set and confused
        users picking an inventory in the UI. `Default` still resolves if
        named explicitly (via `__call__`); it is only hidden from the
        listing. Custom projects are listed as their own providers.
        """
        return [
            p.name for p in AnsibleProject.objects(enabled=True).only('name')
            if p.name != DEFAULT_PROJECT_NAME
        ]


register_inventory_provider_resolver(_AnsibleProjectResolver())


# CLI front-end for the cross-module inventory registry, rendered as
# Ansible-format JSON. Lives under `cmdbsyncer ansible …` alongside
# the other Ansible-specific subcommands; the same render function
# backs `/api/v1/ansible/inventory/<provider>` so HTTP and CLI never
# drift.
@cli_ansible.command(name='inventory')
@click.argument('provider')
@click.option('--list', 'show_list', is_flag=True,
              help='Emit the full inventory (Ansible script contract).')
@click.option('--host', default=None,
              help="Emit a single host's vars dict (Ansible script contract).")
@click.option('--debug', is_flag=True, default=False,
              help='Accepted for consistency; this command does not produce extra output.')
def cli_ansible_inventory(provider, show_list, host, debug):  # pylint: disable=unused-argument
    """
    Render PROVIDER's inventory as Ansible JSON to stdout. Used by the
    cmdbsyncer-inventory plugin in `mode: local` and by anyone wiring
    `ansible-playbook -i` against a script that follows Ansible's
    dynamic-inventory script contract.
    """
    if host:
        result = render_ansible_inventory(provider, host=host)
        if result is None:
            click.echo(f"Unknown provider: {provider}", err=True)
            sys.exit(1)
        if result is False:
            click.echo(f"Host not found: {host}", err=True)
            sys.exit(1)
        print(json.dumps(result))
        return
    if show_list:
        result = render_ansible_inventory(provider)
        if result is None:
            click.echo(f"Unknown provider: {provider}", err=True)
            sys.exit(1)
        print(json.dumps(result))
        return
    click.echo("Pass --list or --host=NAME (Ansible script contract).", err=True)
    sys.exit(2)


@cli_ansible.command(name='list-inventory-providers')
@click.option('--debug', is_flag=True, default=False,
              help='Accepted for consistency; this command does not produce extra output.')
def cli_ansible_list_providers(debug):  # pylint: disable=unused-argument
    """Print every registered inventory provider name, one per line."""
    for name in list_inventory_providers():
        print(name)


# The one-time migration & default-project bootstrap used to run right
# here, on import. That made every single CLI call open a connection and
# write to the database before doing anything else, and an import that
# touches the database blocks for the full server-selection timeout when
# there is none. It lives in `admin_views.register_admin_views` now: the
# web layer is the only place that needs the project to exist before
# anybody asks for it, and it needs a database anyway. Every code path
# that works with projects calls `ensure_default_project()` itself.
# .---



from .playbook_rules import fire_playbook_rules  # pylint: disable=wrong-import-position


@cli_ansible.command('fire_playbook_rules')
def cli_fire_playbook_rules():
    """
    Evaluate AnsiblePlaybookFireRule rules and dispatch playbook runs for
    any (rule, host, playbook) combination that has not yet been fired.
    """
    fired = fire_playbook_rules()
    print(f"{ColorCodes.OKGREEN}Dispatched {fired} playbook run(s){ColorCodes.ENDC}")


register_cronjob('Ansible: Fire Playbook Rules', fire_playbook_rules)
