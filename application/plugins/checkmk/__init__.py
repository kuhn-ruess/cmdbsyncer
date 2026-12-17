"""
Commands to handle Checkmk Sync
"""
# pylint: disable=duplicate-code,import-outside-toplevel,broad-exception-caught
# pylint: disable=unused-argument,wrong-import-position,wrong-import-order
# pylint: disable=function-redefined

import click
from mongoengine.errors import DoesNotExist
from application import log
from .cmk2 import cli_cmk, CmkException
from . import asset_source  # noqa: F401  registers the asset compare source
from . import discovery_cli  # noqa: F401  registers checkmk discover_hosts
from application.helpers.cron import register_cronjob, register_import
from application.helpers.run_lock import exclusive_per_account
from application.helpers.task_status import task_failed
from application.modules.debug import ColorCodes, attribute_table
from application.models.host_templates import active_templates


from application.modules.rule.filter import Filter
from .models import CheckmkFilterRule

from application.modules.rule.rewrite import Rewrite
from .models import CheckmkRewriteAttributeRule

from .rules import CheckmkRule, CheckmkRulesetRule
from .models import CheckmkRule as CheckmkRuleModel, CheckmkRuleMngmt

from .inits import (
    export_bi_rules,
    export_bi_aggregations,
    export_rules,
    analyse_rules,
    import_project_rules_from_folder,
    assign_cmdb_template_from_folder,
    export_groups,
    activate_changes,
    bake_and_sign_agents,
    inventorize_hosts,
    show_missing,
    export_users,
    export_ldap_connections,
    generate_users,
    export_tags,
    export_downtimes,
    export_service_labels,
    export_dcd_rules,
    export_passwords,
    export_notifications,
    import_sites,
    sync_folderpools,
    sync_sitepools,
    reset_folderpools,
    reset_sitepools,
    pool_sticky_notes,
)

def _load_rules():
    """
    Cache all needed Rules for operation
    """
    attribute_filter = Filter()
    attribute_filter.cache_name = "checkmk_filter"
    attribute_filter.rules = CheckmkFilterRule.objects(enabled=True).order_by('sort_field')

    attribute_rewrite = Rewrite()
    attribute_rewrite.cache_name = 'checkmk_rewrite'
    attribute_rewrite.rules = \
                    CheckmkRewriteAttributeRule.objects(enabled=True).order_by('sort_field')

    checkmk_rules = CheckmkRule()
    checkmk_rules.rules = CheckmkRuleModel.objects(enabled=True).order_by('sort_field')
    return {
        'filter': attribute_filter,
        'rewrite': attribute_rewrite,
        'actions': checkmk_rules
    }

#   . -- Command: Show Hosts
@cli_cmk.command('show_hosts')
@click.option("--disabled-only", is_flag=True)
def show_hosts(disabled_only=False):
    """
    Print List of all Hosts currently synced to Checkmk
    Disabled_only means: All hosts not configured to sync to Checkmk

    ### Example
    _./cmdbsyncer checkmk show_hosts_

    Args:
        disabled_only (bool): Only not synced hosts
    """
    from .syncer import SyncCMK2
    from application.models.host import Host

    rules = _load_rules()
    syncer = SyncCMK2()
    syncer.filter = rules['filter']
    syncer.rewrite = rules['rewrite']
    syncer.actions = rules['actions']


    for db_host in Host.get_export_hosts():
        attributes = syncer.get_attributes(db_host, 'checkmk')
        if not attributes:
            if disabled_only:
                print(db_host.hostname)
            continue
        if not disabled_only:
            print(db_host.hostname, attributes['filtered'])
#.
#   . -- Show Labels
@cli_cmk.command('show_labels')
def show_labels():
    """
    Print unique list of labels which later will be in Checkmk

    ### Example
    _./cmdbsyncer checkmk show_labels_
    """
    from .syncer import SyncCMK2
    from application.models.host import Host

    rules = _load_rules()
    syncer = SyncCMK2()
    syncer.filter = rules['filter']
    syncer.rewrite = rules['rewrite']
    syncer.actions = rules['actions']

    outcome = []
    for db_host in Host.get_export_hosts():
        attributes = syncer.get_attributes(db_host, 'checkmk')
        if not attributes:
            continue

        for key, value in attributes['filtered'].items():
            if (key, value) not in outcome:
                outcome.append((key, value))

    for key, value in outcome:
        print(f"{key}:{value}")
#.
#   .-- Command: Export Hosts
@exclusive_per_account('Checkmk: Export Hosts')
# pylint: disable-next=too-many-arguments
def _inner_export_hosts(account, limit=False, debug=False, dry_run=False, save_requests=False,
                        *, force_delete=False):
    syncer = None
    try:
        from .syncer import SyncCMK2
        rules = _load_rules()
        syncer = SyncCMK2(account)
        syncer.dry_run = dry_run
        syncer.debug = debug
        syncer.save_requests = save_requests
        syncer.force_delete = force_delete
        if limit:
            syncer.config['limit_by_hostnames'] = limit

        syncer.filter = rules['filter']
        syncer.rewrite = rules['rewrite']
        syncer.actions = rules['actions']
        syncer.name = "Checkmk: Export Hosts"
        syncer.source = "cmk_host_sync"
        syncer.run()
    except Exception as error_obj:
        if debug:
            raise
        print(f'{ColorCodes.FAIL}CMK Connection Error: {error_obj} {ColorCodes.ENDC}')
        if syncer is not None:
            syncer.record_exception(error_obj)
        else:
            task_failed(error_obj)
            # Construction itself failed (e.g. unknown account) — there
            # is no plugin instance whose save_log will fire, so emit
            # one log entry directly.
            log.log(f"Export to Checkmk Account: {account} not started",
                    source="cmk_host_sync",
                    details=[('error', str(error_obj))])


@cli_cmk.command('export_hosts')
@click.argument("account")
@click.option("--limit", default='')
@click.option("--debug", default=False, is_flag=True)
@click.option("--dry-run", default=False, is_flag=True)
@click.option("--save-requests", default='')
@click.option("--force-delete", default=False, is_flag=True,
              help="Delete the hosts even when they are more than "
                   "dont_delete_hosts_if_more_then allows.")
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def export_hosts(account, limit, debug, dry_run, save_requests, force_delete):
    """
    Export Hosts to Checkmk

    ### Example
    _./cmdbsyncer checkmk export_hosts SITEACCOUNT_

    Args:
        account (string): Name Account Config
        limit (list): Comma separted list of Hosts
    """

    _inner_export_hosts(account, limit, debug, dry_run, save_requests,
                        force_delete=force_delete)
#.
#   .-- Command: Host Debug

def _debug_extra_engine(title, engine, rules_queryset, db_host, attributes):
    """
    Evaluate one additional rule engine for the host debug page and
    return its debug lines. Error-tolerant: a single bad rule must not
    tank the whole debug page.
    """
    try:
        engine.debug = True
        engine.rules = rules_queryset
        # use_cache=False: the debug run evaluates a different rule set
        # than the exports (all rules instead of the account's project
        # scope) and must neither poison the export's cache slot nor
        # short-circuit on a cached result (which would leave the debug
        # table empty).
        engine.get_outcomes(db_host, attributes['all'], use_cache=False)
        return engine.debug_result()
    except Exception as exp:  # pylint: disable=broad-exception-caught
        return {'rules': [{
            'name': f'ERROR evaluating {title}',
            'hit': False, 'last_match': '',
            'condition_type': '', 'no_match_reason': None,
            'error': str(exp),
        }], 'outcomes': {}}


def _debug_template_rules(syncer, db_host, attributes):
    """
    Debug lines of the Setup Rules evaluated per CMDB template: one
    section per template of the host, each against the attributes with
    only that template's labels, as the export renders them. A host
    without templates gets them once against its own attributes.
    """
    rules = CheckmkRuleMngmt.objects(enabled=True, per_template=True)
    if not rules.count():
        return {}
    templates = active_templates(db_host)
    if not templates:
        return {'Setup Rules per Template (host has none)': _debug_extra_engine(
            'Setup Rules per Template', CheckmkRulesetRule(),
            rules.order_by('sort_field'), db_host, attributes)}
    # The filter, rewrite and custom attribute sections show the host's
    # export attributes. Computing the set of each template must not add
    # its lines to them.
    engines = [engine for engine in (syncer.filter, syncer.rewrite,
                                     syncer.custom_attributes) if engine]
    sections = {}
    for template in templates:
        title = f'Setup Rules per Template: {template.hostname}'
        # syncer.debug as well: get_attributes hands it on to the custom
        # attribute engine.
        syncer.debug = False
        for engine in engines:
            engine.debug = False
        try:
            template_attributes = syncer.get_attributes(db_host, False,
                                                        template=template)
        finally:
            syncer.debug = True
            for engine in engines:
                engine.debug = True
        if not template_attributes:
            continue
        sections[title] = _debug_extra_engine(
            title, CheckmkRulesetRule(), rules.order_by('sort_field'),
            db_host, template_attributes)
    return sections


def _debug_service_label_rules(db_host, attributes):
    """
    The Service Label rules on the host debug page, and what the matching ones
    put out for this host. A host debug without such rules shows nothing.
    """
    from .models import CheckmkServiceLabelRule
    from .rules import ServiceLabelRule
    from .service_labels import CheckmkServiceLabelSync
    rules = CheckmkServiceLabelRule.objects(enabled=True).order_by('sort_field')
    result = _debug_extra_engine('Service Label Rules', ServiceLabelRule(), rules,
                                 db_host, attributes)
    if not rules:
        return result
    errors = [line['error'] for line in result['rules'] if line.get('error')]
    try:
        syncer = CheckmkServiceLabelSync(False, probe_version=False)
        outcomes = result['outcomes'].get('default', [])
        result['service_labels'] = {'errors': errors, 'matched': bool(outcomes),
                                    'rows': syncer.debug_host(outcomes, db_host, attributes)}
    except Exception as exp:  # pylint: disable=broad-exception-caught
        result['service_labels'] = {'rows': [], 'errors': errors + [str(exp)]}
    return result


def get_host_debug_data(hostname):
    """
    Returns Debug Data
    """
    from .syncer import SyncCMK2
    from application.models.host import Host

    rules = _load_rules()

    rule_logs = {}

    syncer = SyncCMK2()
    syncer.debug = True
    rules['filter'].debug = True
    syncer.filter = rules['filter']

    rules['rewrite'].debug = True
    syncer.rewrite = rules['rewrite']

    rules['actions'].debug=True
    syncer.actions = rules['actions']



    try:
        db_host = Host.objects.get(hostname=hostname)
        # Clear the host's whole cache: outcome caches use heterogeneous
        # keys (e.g. 'ExportDowntimes', 'cmk_tags_tag_choices', qualname
        # based keys), so the old 'checkmk' prefix filter missed them and
        # the debug run showed stale cached results for those engines.
        db_host.cache = {}
        db_host.save()
    except DoesNotExist:
        print(f"{ColorCodes.FAIL}Host not Found{ColorCodes.ENDC}")
        raise

    attributes = syncer.get_attributes(db_host, 'checkmk')

    if attributes:
        # The rule engine has rendered the outcome values. Rendering them
        # again here would evaluate an attribute value as a template, and
        # with that hand out account passwords through {{ACCOUNT:...}}.
        # A copy: the original is the cached outcome of the export.
        actions = dict(syncer.get_host_actions(db_host, attributes['all']))
        # Pool assignments are sticky. Without saying so here, a folder or
        # site that no longer fits the current pools/rules looks like a
        # wrong rule outcome instead of an old assignment being kept.
        # `actions` is a fresh copy at this point, so these notes reach the
        # debug output only, never the export.
        actions.update(pool_sticky_notes(db_host))
    else:
        actions = {}


    rule_logs['CustomAttributes'] = syncer.custom_attributes.debug_result()
    rule_logs['filter'] = rules['filter'].debug_result()
    rule_logs['rewrite'] = rules['rewrite'].debug_result()
    rule_logs['actions'] = rules['actions'].debug_result()

    if attributes:
        # Also exercise the Setup-Rules engine (CheckmkRuleMngmt → creates
        # Checkmk rules per ruleset) so admins can see *why* a host does or
        # does not end up with a given ruleset push.
        rule_logs['Setup Rules'] = _debug_extra_engine(
            'Setup Rules', CheckmkRulesetRule(),
            CheckmkRuleMngmt.objects(enabled=True, per_template__ne=True)
            .order_by('sort_field'),
            db_host, attributes)
        rule_logs.update(_debug_template_rules(syncer, db_host, attributes))
        # Static Setup rules carry no host data: on export their match
        # conditions are ignored and they are emitted for every host
        # (see CheckmkRuleSync.calculate_static_rules). The debug engine
        # above still condition-matches them against this host, so its
        # hit/miss is meaningless and misleads admins into reading a
        # global rule as host-specific. Flag them so the page renders
        # them as host-independent instead.
        static_ids = {str(_id) for _id in CheckmkRuleMngmt.objects(
            enabled=True, static_rule=True).scalar('id')}
        for line in rule_logs['Setup Rules']['rules']:
            if line.get('id') in static_ids:
                line['static'] = True
                line['hit'] = True  # always emitted on export

        # Same for the Downtime rules, so a downtime that unexpectedly is
        # not exported can be debugged in the GUI — including which
        # condition failed (requested from the field).
        from .models import CheckmkDowntimeRule
        from .rules import DefaultRule as CheckmkDefaultRule
        downtime_rules = CheckmkDefaultRule()
        rule_logs['Downtime Rules'] = _debug_extra_engine(
            'Downtime Rules', downtime_rules,
            CheckmkDowntimeRule.objects(enabled=True),
            db_host, attributes)
        rule_logs['Service Label Rules'] = _debug_service_label_rules(db_host, attributes)

    # We need to save the host,
    # Otherwise, if a rule with folder pools is executed at first time here,
    # the seat will be locked, but not saved by the host
    db_host.save()

    return attributes, actions, rule_logs


def _preview_setup_rule(syncer, db_host, rule, attributes, render):
    """
    The outcomes of a Setup Rule for the host's preview, rendered once
    per CMDB template for a rule flagged ``per_template``, as the export
    does. The export hands a per host Setup Rule the host's folder too.
    """
    from .rules import with_host_folder
    templates = active_templates(db_host) \
        if getattr(rule, 'per_template', False) else []
    if not templates:
        return render(rule, with_host_folder(db_host, attributes['all']))
    outcomes = []
    for template in templates:
        template_attributes = syncer.get_attributes(db_host, False,
                                                    template=template)
        if not template_attributes:
            continue
        for outcome in render(rule, with_host_folder(db_host,
                                                     template_attributes['all'])):
            outcome['meta'] = f"template={template.hostname} · {outcome['meta']}"
            outcomes.append(outcome)
    return outcomes


def get_rule_preview(hostname, rule_type, rule_id):
    """
    GUI helper: render every outcome of one rule against the live
    attributes of ``hostname``. Dispatches by ``rule_type`` against
    the registry from ``cmk_rules.get_preview_providers()``. Returns
    ``(preview, error)`` — exactly one of which is set.
    """
    from .syncer import SyncCMK2
    from .cmk_rules import get_preview_providers
    from application.models.host import Host

    providers = get_preview_providers()
    provider = providers.get(rule_type)
    if not provider:
        return None, f"Unknown rule type: {rule_type}"

    try:
        db_host = Host.objects.get(hostname=hostname)
    except DoesNotExist:
        return None, "Host not found"

    try:
        rule = provider['model'].objects.get(id=rule_id)
    except (DoesNotExist, Exception):  # pylint: disable=broad-except
        return None, f"{provider['label']} not found"

    syncer = SyncCMK2()
    attributes = syncer.get_attributes(db_host, 'checkmk')
    if not attributes:
        return None, "Host is disabled by a filter rule — no attributes available for preview"

    if rule_type == 'setup_rule':
        outcomes = _preview_setup_rule(syncer, db_host, rule, attributes,
                                       provider['render'])
    else:
        outcomes = provider['render'](rule, attributes['all'])

    return {
        'rule_name': rule.name,
        'rule_id': str(rule.id),
        'rule_type': rule_type,
        'rule_type_label': provider['label'],
        'outcomes': outcomes,
    }, None


@cli_cmk.command('debug_host')
@click.argument("hostname")
@click.option("--debug", default=False, is_flag=True)
def debug_host(hostname, debug):
    """
    Debug Host Configuration

    ### Example
    _./cmdbsyncer checkmk debug_host HOSTNAME_

    Args:
        hostname (string): Name of Host
    """

    try:
        attributes, actions, _debug_log  = get_host_debug_data(hostname)
    except DoesNotExist:
        return

    if not attributes:
        print(f"{ColorCodes.FAIL}THIS HOST IS IGNORED BY RULE{ColorCodes.ENDC}")
        return

    attribute_table("Full Attribute List", attributes['all'])
    attribute_table("Filtered Labels for Checkmk", attributes['filtered'])
    attribute_table("Actions", actions)
    additional_attributes = {}
    additional_attributes =  actions.get('custom_attributes', {})

    for additional_attr in actions.get('attributes',[]):
        if attr_value := attributes['all'].get(additional_attr):
            additional_attributes[additional_attr] = attr_value

    if 'remove_attributes' in actions and 'remove_attributes' in additional_attributes:
        # Do not show Removed Attributes in the Custom Attributes list
        for del_attr in additional_attributes['remove_attributes']:
            try:
                del additional_attributes[del_attr]
            except KeyError:
                pass
    attribute_table("Custom Attributes", additional_attributes)


#.
#   .-- Command: Weekly run of a CMK Server Settings, now
@cli_cmk.command('run_weekly_now')
@click.option("--debug", is_flag=True)
@click.argument('settings_name')
def cli_run_weekly_now(settings_name, debug):  # pylint: disable=unused-argument
    """
    Run the weekly run of SETTINGS_NAME (CMK Server Settings) right now,
    whatever weekday and hour say: version check, playbook, log entry
    """
    # pylint: disable=import-outside-toplevel
    from .models import CheckmkSettings
    from .server_schedule import has_action, run_now
    setting = CheckmkSettings.objects(name=settings_name).first()
    if not setting:
        print(f"{ColorCodes.FAIL}No CMK Server Settings named {settings_name}{ColorCodes.ENDC}")
        raise SystemExit(1)
    if not has_action(setting):
        print(f"{ColorCodes.FAIL}{settings_name}: tick Check for new version or "
              f"Install and update the sites first{ColorCodes.ENDC}")
        raise SystemExit(1)
    if run_now(setting) is not None:
        raise SystemExit(1)

#.
#   .-- Command: Export Downtimes
@cli_cmk.command('export_downtimes')
@click.option("--debug", is_flag=True)
@click.option("--debug-rules", default="")
@click.argument('account')
def cli_export_downtimes(account, debug, debug_rules):
    """
    Export Dowtimes to Checkmk

    ### Example
    _./cmdbsyncer checkmk export_downtimes SITEACCOUNT_

    Args:
        account (string): Name Checkmk Account Config
    """
    export_downtimes(account, debug, debug_rules)


#.
#   .-- Command: Export Service Labels
@cli_cmk.command('export_service_labels')
@click.option("--dry-run", default=False, is_flag=True)
@click.option("--debug", is_flag=True)
@click.option("--debug-rules", default="")
@click.argument('account')
def cli_export_service_labels(account, dry_run, debug, debug_rules):
    """
    Export the Service Label rules to Checkmk

    ### Example
    _./cmdbsyncer checkmk export_service_labels SITEACCOUNT --dry-run_

    Args:
        account (string): Name Checkmk Account Config
        dry_run (bool): Only show what would change in Checkmk
    """
    export_service_labels(account, dry_run, debug, debug_rules)



#.
#   .-- Command: Export Tags
@cli_cmk.command('export_tags')
@click.argument('account')
@click.option("--dry-run", default=False, is_flag=True)
@click.option("--save-requests", default='')
@click.option("--debug", is_flag=True)
def cli_export_tags(account, dry_run, save_requests, debug=False):
    """
    Export Hosttags Groups to Checkmk

    ### Example
    _./cmdbsyncer checkmk show_missing_hosts SITEACCOUNT_

    Args:
        account (string): Name Checkmk Account Config
    """
    export_tags(account, dry_run, save_requests, debug)

#.
#   .-- Command: Show Hosts not in Syncer
@cli_cmk.command('show_missing_hosts')
@click.argument('account')
def cli_missing_hosts(account):
    """
    Check which Hosts are in Checkmk but not in Syncer

    ### Example
    _./cmdbsyncer checkmk show_missing_hosts SITEACCOUNT_

    Args:
        account (string): Name Checkmk Account Config
    """
    show_missing(account)
#.
#   .-- Command: Export Rulesets

@cli_cmk.command('export_rules')
@click.argument("account")
@click.option("--dry-run", default=False, is_flag=True)
@click.option("--debug", is_flag=True)
def cli_export_rules(account, dry_run, debug):
    """
    Export all configured Rules to given Checkmk Installations

    ### Example
    _./cmdbsyncer checkmk export_rules SITEACCOUNT_
    _./cmdbsyncer checkmk export_rules SITEACCOUNT --dry-run_


    Args:
        account (string): Name Checkmk Account Config
        dry_run (bool): Only print what would change ( default is False )
    """
    export_rules(account, dry_run=dry_run, debug=debug)

#.
#   .-- Command: Analyse Rule Optimization

@cli_cmk.command('analyse_rules')
@click.argument("account", required=False)
@click.option("--min-hosts", default=10, show_default=True,
              help="Only report rules built from at least this many hosts.")
@click.option("--top", default=20, show_default=True,
              help="How many of the largest rules to report.")
@click.option("--apply", "do_apply", is_flag=True,
              help="Rewrite the Setup Rules a label covers exactly. "
                   "Without this flag it is a report only.")
@click.option("--hash-labels", "hash_labels", is_flag=True,
              help="With --apply: match on a hash instead of letting raw "
                   "attribute values through as Checkmk labels.")
@click.option("--debug", is_flag=True)
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def cli_analyse_rules(account, min_hosts, top, do_apply, hash_labels, debug):
    """
    Find rules built from a long list of hostnames and suggest a label

    Rules whose condition names every host individually are rewritten
    whenever a single host joins or leaves them. This reports the biggest
    ones and which host label covers exactly the same hosts.

    Reads the Syncer database only, nothing is sent to Checkmk. The
    account is optional and only narrows the picture to what that account
    would export. With --apply the Setup Rules a label covers exactly are
    changed for you, and the attribute is let through the export filter
    if it does not pass it yet.

    ### Example
    _./cmdbsyncer checkmk analyse_rules SITEACCOUNT --min-hosts 50_


    Args:
        account (string): Name Checkmk Account Config, optional
    """
    analyse_rules(account, min_hosts=min_hosts, top=top, apply=do_apply,
                  hash_labels=hash_labels, debug=debug)

#.
#   .-- Command: Export Ruleset Catalog for the UI autocomplete
@cli_cmk.command('export_rulesets')
@click.argument("account")
@click.option("--debug", is_flag=True)
def cli_export_rulesets(account, debug):
    """
    Fetch the full ruleset list from a Checkmk installation and store it as
    application/plugins/checkmk/data/rulesets_<version>.json. This feeds the
    ruleset autocomplete on the Setup-Rule edit form. Re-run per Checkmk
    version you want offered as a suggestion.

    ### Example
    _./cmdbsyncer checkmk export_rulesets SITEACCOUNT_

    Args:
        account (string): Name Checkmk Account Config
    """
    from .rulesets_catalog import RulesetCatalog
    try:
        catalog = RulesetCatalog(account)
        out_path, count = catalog.export_to_file()
        print(f"{ColorCodes.OKGREEN}Wrote {count} rulesets "
              f"(Checkmk {catalog.checkmk_version}) to {out_path}"
              f"{ColorCodes.ENDC}")
    except CmkException as error_obj:
        print(f'{ColorCodes.FAIL}Checkmk Error: {error_obj}{ColorCodes.ENDC}')

#.
#   .-- Command: Import Project Rules from Checkmk Folder
@cli_cmk.command('import_project_rules')
@click.argument("project")
@click.argument("account")
@click.argument("folder")
@click.option("--recursive", is_flag=True)
@click.option("--debug", is_flag=True)
def cli_import_project_rules(project, account, folder, recursive, debug):
    """
    Import all Checkmk Setup Rules of a folder into a Project

    ### Example
    _./cmdbsyncer checkmk import_project_rules MYPROJECT SITEACCOUNT /server_

    Args:
        project (string): Name of the target Project
        account (string): Checkmk account to read the rules from
        folder (string): Checkmk folder to import rules from
    """
    try:
        import_project_rules_from_folder(project, account, folder, recursive, debug)
    except CmkException as error_obj:
        print(f'{ColorCodes.FAIL}Checkmk Error: {error_obj}{ColorCodes.ENDC}')

#.
#   .-- Command: Assign CMDB Template to Checkmk Folder Hosts
@cli_cmk.command('assign_template')
@click.argument("account")
@click.argument("folder")
@click.argument("template")
@click.option("--dry-run", is_flag=True)
@click.option("--debug", is_flag=True)
def cli_assign_template(account, folder, template, dry_run, debug):
    """
    Assign a CMDB template to all syncer hosts in a Checkmk folder

    Reads the hosts directly in the given Checkmk folder and appends the
    named CMDB template to each host that exists in the syncer.

    ### Example
    _./cmdbsyncer checkmk assign_template SITEACCOUNT /server/linux LINUX_BASE_

    Args:
        account (string): Checkmk account to read the folder hosts from
        folder (string): Checkmk folder, e.g. /server/linux
        template (string): Name of the CMDB template to assign
    """
    try:
        assign_cmdb_template_from_folder(account, folder, template, dry_run, debug)
    except CmkException as error_obj:
        print(f'{ColorCodes.FAIL}Checkmk Error: {error_obj}{ColorCodes.ENDC}')

#.
#   .-- Command: Export Group
@cli_cmk.command('export_groups')
@click.argument("account")
@click.option('-t', '--test-run', is_flag=True)
@click.option("--debug", is_flag=True)
def cli_export_groups(account, test_run, debug=False):
    """
    Create Groups in Checkmk

    ### Example
    _./cmdbsyncer checkmk export_groups SITEACCOUNT_


    Args:
        account (string): Name Account Config
        test_run (bool): Only Print Result ( default is False )
    """
    export_groups(account, test_run, debug)


#.
#   .-- Command: Export Notification Rules
@cli_cmk.command('export_notifications')
@click.argument("account")
@click.option("--dry-run", default=False, is_flag=True)
@click.option("--debug", is_flag=True)
def cli_export_notifications(account, dry_run=False, debug=False):
    """
    Export configured Notification Rules to a Checkmk Account.

    Requires Checkmk 2.4 or 2.5.

    ### Example
    _./cmdbsyncer checkmk export_notifications SITEACCOUNT_

    Args:
        account (string): Name Account Config
        dry_run (bool): Only print what would change ( default is False )
    """
    export_notifications(account, dry_run=dry_run, debug=debug)

#.
#   .-- Command: Activate Changes
@cli_cmk.command('activate_changes')
@click.argument("account")
def cli_activate_changes(account):
    """
    Activate Changes in given Checkmk Instance

    ### Example
    _./cmdbsyncer checkmk activate_changes SITEACCOUNT_


    Args:
        account (string): Name CHeckmk Account Config
    """
    activate_changes(account)



#.
#   .-- Command: Bake and Sign agents
@cli_cmk.command('bake_and_sign_agents')
@click.argument("account")
def cli_bake_and_sign_agents(account):
    """
    Bake and Sign Agents for given Checkmk Instance

    ### Example
    _./cmdbsyncer checkmk bake_and_sign_agents SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    bake_and_sign_agents(account)

#.
#   .-- Command: Host Inventory

@cli_cmk.command('inventorize_hosts')
@click.argument('account')
@click.option("--debug", is_flag=True)
def cli_inventorize_hosts(account, debug=False):
    """
    Do an Status Data inventory on given Checkmk Instance.
    Requires CMK Version greater then 2.1p9

    ### Example
    _./cmdbsyncer checkmk inventorize_hosts SITEACCOUNT_

    Args:
        account (string): Name Checkmk Account Config
    """
    inventorize_hosts(account, debug)
#.
#   .-- Command: Checkmk BI

@cli_cmk.command('export_bi_rules')
@click.argument("account")
@click.option("--debug", is_flag=True)
def cli_export_bi_rules(account, debug=False):
    """
    Export all BI Rules to given Checkmk Installations

    ### Example
    _./cmdbsyncer checkmk export_bi_rules SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_bi_rules(account, debug)

@cli_cmk.command('export_bi_aggregations')
@click.argument("account")
@click.option("--debug", is_flag=True)
def cli_export_bi_aggregations(account, debug=False):
    """
    Export all BI Aggregations to given Checkmk Installations

    ### Example
    _./cmdbsyncer checkmk export_bi_aggregations SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_bi_aggregations(account, debug)
#.
#   .-- Command: Export User
@cli_cmk.command('export_users')
@click.argument("account")
def cli_cmk_users(account):
    """
    Export configured Users and their settings to Checkmk

    ### Example
    _./cmdbsyncer checkmk export_users SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_users(account)
#.
#   .-- Command: Export LDAP Connections
@cli_cmk.command('export_ldap_connections')
@click.argument("account")
@click.option("--debug", is_flag=True)
def cli_cmk_ldap_connections(account, debug=False):
    """
    Export the LDAP Connections for the Checkmk Login

    ### Example
    _./cmdbsyncer checkmk export_ldap_connections SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_ldap_connections(account)
#.
#   .-- Command: Generate Users
@cli_cmk.command('generate_users')
@click.option('--search-filter', '-f', default='',
              help="Overwrite the group search filter of every rule. The users are "
                   "still written, so try a filter out before it goes into a rule")
@click.option("--debug", is_flag=True)
def cli_cmk_generate_users(search_filter, debug=False):
    """
    Create Checkmk Users out of Host Attributes

    ### Example
    _./cmdbsyncer checkmk generate_users_
    """
    generate_users(debug=debug, search_filter=search_filter)
#.
#   .-- Command: Export DCD Rules
@cli_cmk.command('export_dcd_rules')
@click.option("--debug-rules", default="")
@click.option("--debug", is_flag=True)
@click.argument("account")
def cli_cmk_dcd(account, debug_rules, debug=False):
    """
    Export Rules for DCD Deamon

    ### Example
    _./cmdbsyncer checkmk export_dcd_rules SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_dcd_rules(account, debug, debug_rules)
#.
#   .-- Command: Export Passwords
@cli_cmk.command('export_passwords')
@click.argument("account")
def cli_cmk_passwords(account):
    """
    Export Rules for Password Export

    ### Example
    _./cmdbsyncer checkmk export_passwords SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    export_passwords(account)
#.
#   .-- Command: Import Sites
@cli_cmk.command('import_sites')
@click.argument("account")
def cli_cmk_import_istes(account):
    """
    Import Checkmk Sites into the Object Table

    ### Example
    _./cmdbsyncer checkmk import_sites SITEACCOUNT_


    Args:
        account (string): Name Checkmk Account Config
    """
    import_sites(account)
#.
#   .-- Command: Import Sites
@cli_cmk.command('sync_folderpools')
def cli_cmk_sync_folderpools():
    """
    Import Checkmk Sites into the Object Table

    ### Example
    _./cmdbsyncer checkmk sync_folderpools

    """
    sync_folderpools()
#.
#   .-- Command: Reset Folder Pools
@cli_cmk.command('reset_folderpools')
@click.option("--debug", default=False, is_flag=True)
def cli_cmk_reset_folderpools(debug=False):
    """
    Clear all Checkmk Folder Pool assignments, so they are calculated again

    ### Example
    _./cmdbsyncer checkmk reset_folderpools

    """
    reset_folderpools(_debug=debug)
#.
#   .-- Command: Sync Site Pools
@cli_cmk.command('sync_sitepools')
@click.option("--debug", default=False, is_flag=True)
def cli_cmk_sync_sitepools(debug=False):
    """
    Recount hosts_taken on every Checkmk Site Pool from current host counts

    ### Example
    _./cmdbsyncer checkmk sync_sitepools

    """
    sync_sitepools(_debug=debug)
#.
#   .-- Command: Reset Site Pools
@cli_cmk.command('reset_sitepools')
@click.option("--debug", default=False, is_flag=True)
def cli_cmk_reset_sitepools(debug=False):
    """
    Clear all Checkmk Site Pool assignments, so they are calculated again

    ### Example
    _./cmdbsyncer checkmk reset_sitepools

    """
    reset_sitepools(_debug=debug)
#.
#   .-- Import Checkmk V1
from .import_v1 import ImportCheckmk1
@cli_cmk.command('import_v1')
@click.argument("account")
def get_cmk_data(account):
    """Get All hosts from a CMK 1.x Installation and add them to local db"""
    from application.helpers.get_account import get_account_by_name
    source_config = get_account_by_name(account)
    if source_config:
        getter = ImportCheckmk1(source_config)
        getter.run()
    else:
        print("Source not found")
#.
#   .-- Import Checkmk V2
from .import_v2 import import_hosts
@cli_cmk.command('import_v2')
@click.argument("account")
@click.option("--debug", default=False, is_flag=True)
def get_cmk_data(account, debug=False):
    """Get All hosts from a CMK 2.x Installation and add them to local db"""
    try:
        import_hosts(account, debug)
    except CmkException as error_obj:
        if debug:
            raise
        print(f'CMK Connection Error: {error_obj}')
#.

register_cronjob('Checkmk: Export Hosts', _inner_export_hosts)
register_cronjob('Checkmk: Export Rules', export_rules)
register_cronjob('Checkmk: Export Groups', export_groups)
register_cronjob('Checkmk: Export BI Rules', export_bi_rules)
register_cronjob('Checkmk: Export BI Aggregations', export_bi_aggregations)
register_cronjob('Checkmk: Inventorize', inventorize_hosts)
register_cronjob('Checkmk: Service Discovery', discovery_cli.discover_hosts)
register_cronjob('Checkmk: Activate Changes', activate_changes)
register_cronjob('Checkmk: Bake and Sign Agents', bake_and_sign_agents)
register_cronjob('Checkmk: Export Users', export_users)
register_cronjob('Checkmk: Export LDAP Connections', export_ldap_connections)
register_cronjob('Checkmk: Generate Users', generate_users)
register_cronjob('Checkmk: Export Tags', export_tags)
register_cronjob('Checkmk: Export Downtimes', export_downtimes)
register_cronjob('Checkmk: Export Service Labels', export_service_labels)
register_cronjob('Checkmk: Export DCD Rules', export_dcd_rules)
register_cronjob('Checkmk: Export Passwords', export_passwords)
register_cronjob('Checkmk: Import Hosts (V2)', import_hosts)

from .server_schedule import CRON_TASK, connect_signals, run_scheduled_updates
register_cronjob(CRON_TASK, run_scheduled_updates)
connect_signals()
register_cronjob('Checkmk: Import Sites', import_sites)
register_cronjob('Checkmk: Sync Folder Pools', sync_folderpools)
register_cronjob('Checkmk: Sync Site Pools', sync_sitepools)
register_import('cmkv2', import_function=import_hosts,
                inventorize_function=inventorize_hosts)
