"""
Data Quality / Reconciliation Dashboard

Shows what an operator usually has to discover by scrolling and
filtering through Hosts: how many objects each source delivered, how
many are stale or archived, which hostnames look like duplicates,
which configured CMDB fields are most often empty and which configured
accounts never delivered anything. Duplicates can be archived from the
page, other actions stay on the relevant list views. CSV export is
offered per section so findings can be handed off to ticketing.
"""
import csv
import io
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import re

from flask import Response, request, url_for, flash, redirect, abort
from flask_admin import BaseView, expose
from flask_login import current_user
from mongoengine import Q

from application import app
from application.docu_links import docu_links
from application.helpers.host_import_file import column_values
from application.helpers.pasted_hostnames import pasted_table, split_pasted_hostnames
from application.models.account import Account
from application.models.host import Host


def _host_filter_indices():
    """
    Look up the Flask-Admin filter position for each caption used by
    the dashboard's deep-links. Computed from the HostModelView class
    so the indices stay correct if column_filters is reordered.
    """
    # pylint: disable=import-outside-toplevel
    from application.views.host import HostModelView
    by_name = {}
    for idx, flt in enumerate(HostModelView.column_filters):
        # BaseMongoEngineFilter.name carries the filter caption.
        caption = getattr(flt, 'name', None)
        if caption:
            by_name[caption] = idx
    return by_name


_DUPLICATE_HOST_LIMIT = 50
_EMPTY_FIELD_HOST_LIMIT = 50
_MISSING_FIELD_FREQ_LIMIT = 25
_SOURCE_STALE_HOURS = 24
_SOURCE_VERY_STALE_DAYS = 7
# Host list template page: mode -> helper in application.models.host_templates.
_TEMPLATE_MODES = {
    'assign': 'assign_template_by_hostname',
    'remove': 'remove_template_by_hostname',
}


_CLEANUPS = ('lowercase', 'empty_labels', 'template_labels', 'attribute',
             'account_hosts')
_CLEANUP_LIST_LIMIT = 500


def _run_cleanup(op, params, apply):
    """Plan or apply one cleanup of the Cleanup tab."""
    # pylint: disable=import-outside-toplevel
    from application.helpers import host_maintenance as hm
    if op == 'lowercase':
        return hm.lowercase_all_hostnames(apply=apply)
    if op == 'empty_labels':
        return {'hosts': hm.remove_empty_labels(apply=apply)}
    if op == 'template_labels':
        return {'hosts': hm.remove_template_labels(apply=apply)}
    if op == 'account_hosts':
        return _archive_account_hosts(params['account'], apply)
    return {'hosts': hm.remove_attribute(params['field'], params['name'],
                                         params['mode'], apply=apply)}


def _archive_account_hosts(account_name, apply):
    """
    The hosts and objects an account imported, archived when ``apply``.
    Hosts with No Autodelete and templates stay. For a source that now
    delivers the same hosts under other names.
    """
    # pylint: disable=import-outside-toplevel
    from application.views.host import _scope_hosts_to_user, archive_hosts
    account = Account.objects(name=account_name).first()
    if not account:
        raise ValueError("Pick an account")
    hosts = _scope_hosts_to_user(Host.objects(
        source_account_id=str(account.id), deleted_at__exists=False,
        object_type__ne='template'))
    archive = list(hosts.filter(no_autodelete__ne=True).order_by('hostname'))
    kept = hosts.filter(no_autodelete=True).count()
    if apply:
        archive_hosts(archive, f'All hosts of account {account.name} deleted '
                               f'(by {current_user.email})')
    return {'account': account.name, 'kept': kept,
            'archive': [host.hostname for host in archive]}


def _cleanup_summary(op, result, applied):
    """One line about what a cleanup does or did."""
    if op == 'account_hosts':
        verb = 'Moved' if applied else 'Would move'
        text = (f"{verb} {len(result['archive'])} host(s) of account "
                f"{result['account']} to the Archive")
        if result['kept']:
            text += f", {result['kept']} with No Autodelete stay"
        return text
    if op == 'lowercase':
        verb = 'Renamed' if applied else 'Would rename'
        text = f"{verb} {len(result['renamed'])} host(s)"
        if result['collisions']:
            text += (f", {len(result['collisions'])} skipped: the lowercase name "
                     "already exists, merge by hand")
        return text
    verb = 'Removed' if applied else 'Would remove'
    count = sum(len(entry['keys']) for entry in result['hosts'])
    return f"{verb} {count} attribute(s) on {len(result['hosts'])} host(s)"


def _normalize_hostname(name):
    """Strip known noise from a hostname so probable duplicates collide."""
    if not name:
        return ''
    base = name.lower().strip()
    base = re.split(r'[.\s]', base, maxsplit=1)[0]
    base = re.sub(r'[^a-z0-9]', '', base)
    return base


def _missing_cmdb_fields(host, cmdb_models, all_required):
    """
    Return the list of CMDB field names that the configured schema
    requires for this host's object_type but that are blank or absent.
    Empty list = nothing missing or no schema applies.
    """
    expected = set(cmdb_models.get(host.object_type, {}).keys()) | all_required
    if not expected:
        return []
    got = {f.field_name: (f.field_value or '').strip()
           for f in (host.cmdb_fields or [])
           if getattr(f, 'field_name', None)}
    return [k for k in expected if not got.get(k, '').strip()]


def _attach_duplicate_attributes(clusters):
    """
    Give every member of the shown duplicate groups the labels and
    inventory of its host as (name, text) pairs, for the attribute panel.
    One query for all of them, the dashboard pass reads only a few fields.
    """
    ids = [member['id'] for cluster in clusters for member in cluster]
    hosts = {str(host.id): host for host in
             Host.objects(id__in=ids).only('labels', 'inventory')}
    for cluster in clusters:
        for member in cluster:
            host = hosts.get(member['id'])
            member['attributes'] = _attribute_pairs(
                {**(host.labels or {}), **(host.inventory or {})}) if host else []


def _duplicate_clusters(normalized):
    """
    Turn the normalized-name buckets into the duplicate list.

    A duplicate is only a problem while both names are in use. An archived
    partner is not one — it is the normal result of a host being renamed or
    replaced, and reporting those buried the real duplicates. So a cluster
    needs at least two LIVE members to be listed; archived members ride
    along on those clusters as context (they explain where a name comes
    from). Archived entries sort last, then alphabetically. All groups,
    the biggest first; the dashboard shows the first _DUPLICATE_HOST_LIMIT.
    """
    clusters = [
        sorted(cluster, key=lambda m: (m['archived'], m['name'].lower()))
        for cluster in normalized.values()
        if sum(1 for member in cluster if not member['archived']) > 1
    ]
    clusters.sort(key=lambda members: -len(members))
    return clusters


def _annotate_freshness(per_source, now):
    """
    Tag each per-source row with a freshness bucket so the template
    can colour-code in one lookup. Returns the number of sources that
    fall into the never/very_old buckets (the "silent" ones).
    """
    stale_24h = now - timedelta(hours=_SOURCE_STALE_HOURS)
    stale_7d = now - timedelta(days=_SOURCE_VERY_STALE_DAYS)
    silent = 0
    for row in per_source.values():
        ts = row['last_seen']
        if ts is None:
            row['freshness'] = 'never'
        elif ts < stale_7d:
            row['freshness'] = 'very_old'
        elif ts < stale_24h:
            row['freshness'] = 'old'
        else:
            row['freshness'] = 'fresh'
        if row['freshness'] in ('never', 'very_old'):
            silent += 1
    return silent


def _collect_silent_sources(seen_names):
    """
    Enabled, non-CMDB-store accounts that have not delivered any
    live host. Spots forgotten imports and quietly broken auth.
    """
    out = []
    try:
        for acc in Account.objects(enabled=True).only(
                'name', 'type', 'cmdb_object'):
            if acc.cmdb_object or acc.name in seen_names:
                continue
            out.append({
                'id': str(acc.id),
                'name': acc.name,
                'type': acc.type or '(unknown)',
            })
        out.sort(key=lambda r: r['name'])
    except Exception:  # pylint: disable=broad-except
        # Account collection issues should never break the dashboard.
        return []
    return out


def _archive_pass(archive_q, per_source, normalized):
    """
    Fold the archived hosts into the per-source archive counts and the
    duplicate-name clustering (marked ``archived``). Returns the total count.
    """
    total = 0
    for host in archive_q.only('source_account_name', 'hostname'):
        total += 1
        per_source[host.source_account_name or '(none)']['archived'] += 1
        key = _normalize_hostname(host.hostname)
        if key:
            normalized[key].append({'name': host.hostname, 'archived': True,
                                    'account': host.source_account_name or '',
                                    'id': str(host.id)})
    return total


def _collect(now):  # pylint: disable=too-many-locals
    """
    One pass over the live host collection plus a tiny pass over the
    archive. Returns every aggregate the dashboard needs so the view
    function can stay declarative.
    """
    live_q = Host.objects(is_object__ne=True, deleted_at__exists=False)
    archive_q = Host.objects(is_object__ne=True, deleted_at__exists=True)

    cmdb_models = app.config.get('CMDB_MODELS', {}) or {}
    all_required = set(cmdb_models.get('all', {}).keys())
    has_cmdb_schema = bool(all_required) or any(
        cmdb_models.get(t) for t in cmdb_models if t != 'all'
    )

    per_source = defaultdict(lambda: {
        'total': 0, 'stale': 0, 'archived': 0, 'last_seen': None,
    })
    per_type = defaultdict(lambda: {
        'total': 0, 'stale': 0, 'with_missing_fields': 0,
    })
    lifecycle_counts = Counter()
    missing_field_freq = Counter()
    normalized = defaultdict(list)
    empty_fields = []
    hosts_with_missing = 0
    total_live = 0
    total_stale = 0

    fields = ('hostname', 'source_account_name', 'is_stale',
              'last_import_seen', 'lifecycle_state',
              'object_type', 'cmdb_fields')
    for host in live_q.only(*fields):
        total_live += 1
        src_row = per_source[host.source_account_name or '(none)']
        src_row['total'] += 1
        type_row = per_type[host.object_type or '(none)']
        type_row['total'] += 1
        if host.is_stale:
            src_row['stale'] += 1
            type_row['stale'] += 1
            total_stale += 1
        if host.last_import_seen and (src_row['last_seen'] is None
                                      or host.last_import_seen > src_row['last_seen']):
            src_row['last_seen'] = host.last_import_seen
        lifecycle_counts[host.lifecycle_state or 'active'] += 1

        key = _normalize_hostname(host.hostname)
        if key:
            normalized[key].append({'name': host.hostname, 'archived': False,
                                    'account': host.source_account_name or '',
                                    'id': str(host.id)})

        if has_cmdb_schema:
            missing = _missing_cmdb_fields(host, cmdb_models, all_required)
            if missing:
                hosts_with_missing += 1
                type_row['with_missing_fields'] += 1
                missing_field_freq.update(missing)
                if len(empty_fields) < _EMPTY_FIELD_HOST_LIMIT:
                    empty_fields.append({
                        'hostname': host.hostname,
                        'object_type': host.object_type,
                        'missing': missing,
                    })

    # Fold archived hosts into the archive counts and the duplicate clustering.
    # They are kept in a cluster as context (an archived twin explains a name),
    # but a cluster only counts as a duplicate when at least two LIVE hosts
    # share the name — see below.
    total_archived = _archive_pass(archive_q, per_source, normalized)

    sources_silent_count = _annotate_freshness(per_source, now)

    sources = sorted(({'name': k, **v} for k, v in per_source.items()),
                     key=lambda r: -r['total'])
    types = sorted(({'name': k, **v} for k, v in per_type.items()),
                   key=lambda r: -r['total'])
    duplicate_clusters = _duplicate_clusters(normalized)
    missing_top = missing_field_freq.most_common(_MISSING_FIELD_FREQ_LIMIT)

    seen_source_names = {n for n in per_source if n != '(none)'}
    silent_sources = _collect_silent_sources(seen_source_names)

    return {
        'sources': sources,
        'types': types,
        'lifecycle_counts': dict(lifecycle_counts),
        'duplicates': duplicate_clusters,
        'empty_fields': empty_fields,
        'missing_top': missing_top,
        'silent_sources': silent_sources,
        'totals': {
            'live': total_live,
            'stale': total_stale,
            'archived': total_archived,
            'with_missing': hosts_with_missing,
            'duplicate_clusters': len(duplicate_clusters),
            'silent_sources': len(silent_sources) + sources_silent_count,
        },
        'has_cmdb_schema': has_cmdb_schema,
    }


def _change_templates(mode, template, names, apply):
    """
    Assign ``template`` to the hosts ``names`` or remove it from them
    (``mode``), only planning unless ``apply``. Archived hosts and hosts the
    current user may not see count as missing. Returns the hostnames per outcome:
    ``changed``, ``unchanged`` and ``missing``.
    """
    # pylint: disable=import-outside-toplevel
    from application.models import host_templates
    from application.views.host import _scope_hosts_to_user
    visible = set(_scope_hosts_to_user(
        Host.objects(hostname__in=names, object_type__ne='template',
                     deleted_at__exists=False)
    ).scalar('hostname'))
    change = getattr(host_templates, _TEMPLATE_MODES[mode])
    outcome = change(template, [name for name in names if name in visible],
                     dry_run=not apply)
    changed, unchanged = (('assigned', 'already') if mode == 'assign'
                          else ('removed', 'not_carried'))
    return {
        'changed': outcome[changed],
        'unchanged': outcome[unchanged],
        'missing': outcome['missing']
                   + [name for name in names if name not in visible],
    }


def _host_name(name):
    """A pasted hostname as the import stores it."""
    return name.lower() if app.config.get('LOWERCASE_HOSTNAMES') else name


def _column_templates(form, by_id):
    """
    ``{hostname: [template]}`` for the rows of pasted CSV whose value in the
    chosen column has templates, as picked per value on the page.
    """
    table = pasted_table(form['hostnames'])
    try:
        value_map = json.loads(form['template_map'] or '{}')
    except ValueError:
        value_map = {}
    if not table or not form['template_column'] or not isinstance(value_map, dict):
        return {}
    _columns, rows, host_column = table
    found = {}
    for row in rows:
        chosen = []
        for value in column_values(row.get(form['template_column']),
                                   form['template_split']):
            template = by_id.get(str(value_map.get(value, '')))
            if template and template not in chosen:
                chosen.append(template)
        if chosen:
            found[_host_name(row[host_column])] = chosen
    return found


def _templates_per_host(form, templates):
    """
    The templates each pasted host gets or loses: the picked ones and, for
    a host of pasted CSV whose value in the chosen column has templates,
    those ahead of them, as in the host import.
    Returns the hostnames in pasted order and ``{hostname: [template]}``.
    """
    by_id = {str(tpl.id): tpl for tpl in templates}
    picked = [by_id[tid] for tid in form['template_ids'] if tid in by_id]
    names = list(dict.fromkeys(_host_name(name) for name
                               in split_pasted_hostnames(form['hostnames'])))
    by_column = _column_templates(form, by_id)
    # The templates of the column first: the more specific one wins between
    # templates of the same priority
    return names, {name: by_column.get(name, []) + [tpl for tpl in picked
                                                    if tpl not in by_column.get(name, [])]
                   for name in names}


def _change_template_plan(mode, names, plan, apply):
    """
    Carry out ``plan`` (see _templates_per_host), only planning unless
    ``apply``. Returns ``changed`` as (hostname, template names) pairs,
    ``unchanged`` and ``missing`` hostnames, and ``no_template`` for hosts
    nothing was picked for.
    """
    changed, missing = defaultdict(list), set()
    # In rounds, the first template of every host first: with the same
    # priority the template assigned first wins, so the order counts.
    for position in range(max((len(tpls) for tpls in plan.values()), default=0)):
        hosts_of = defaultdict(list)
        for name in names:
            if position < len(plan[name]):
                hosts_of[plan[name][position]].append(name)
        for template, hosts in hosts_of.items():
            outcome = _change_templates(mode, template, hosts, apply)
            for name in outcome['changed']:
                changed[name].append(template.hostname)
            missing.update(outcome['missing'])
    return {
        'changed': [(name, changed[name]) for name in names if name in changed],
        'unchanged': [name for name in names if plan[name] and name not in changed
                      and name not in missing],
        'missing': [name for name in names if name in missing],
        'no_template': [name for name in names if not plan[name]],
    }


def _attribute_pairs(attributes):
    """The attributes as sorted (name, text) pairs for the attribute panel."""
    return sorted((name, value if isinstance(value, str)
                   else json.dumps(value, default=str))
                  for name, value in attributes.items())


def _filter_modules():
    """
    The modules with Filter rules, label -> loader of their rules (a dict
    with 'filter' and 'rewrite'). Ansible has a rule set per project.
    """
    # pylint: disable=import-outside-toplevel
    from application.modules.rule.filter import Filter
    from application.modules.rule.rewrite import Rewrite
    from application.plugins.checkmk import _load_rules as checkmk_rules
    from application.plugins.ansible import load_rules as ansible_rules
    from application.plugins.ansible.models import AnsibleProject
    from application.plugins.jira_cloud.models import (
        JiraCloudFilterRule, JiraCloudRewriteAttributeRule)

    def jira_rules():
        host_filter, rewrite = Filter(), Rewrite()
        host_filter.cache_name, rewrite.cache_name = 'jira_cloud_filter', 'jira_cloud_rewrite'
        host_filter.rules = JiraCloudFilterRule.objects(enabled=True).order_by('sort_field')
        rewrite.rules = \
            JiraCloudRewriteAttributeRule.objects(enabled=True).order_by('sort_field')
        return {'filter': host_filter, 'rewrite': rewrite}

    modules = {'Checkmk': checkmk_rules, 'Jira Cloud': jira_rules}
    for project in AnsibleProject.objects.order_by('name'):
        modules[f'Ansible: {project.name}'] = \
            lambda project=project: ansible_rules(project)
    return modules


_FILTERED_LIMIT = 1000


def _filtered_hosts(module):
    """
    The live hosts and objects the user may see that the Filter rules of
    ``module`` leave out of its export, sorted by name, at most
    _FILTERED_LIMIT, each as (host, attributes): the attributes the
    filter saw, after the rewrites of the module, as sorted (name, text)
    pairs. Returns
    (hosts, total, checked). Nothing is written to the hosts, and account
    secrets in rule outcomes show as a placeholder.
    """
    # pylint: disable=import-outside-toplevel
    from application.helpers.get_account import mask_account_secrets
    from application.modules.plugin import Plugin
    from application.views.host import _scope_hosts_to_user
    rules = _filter_modules()[module]()
    plugin = Plugin()
    plugin.rewrite = rules['rewrite']
    query = _scope_hosts_to_user(Host.objects(
        object_type__ne='template', deleted_at__exists=False)).exclude('cache')
    hosts = []
    with mask_account_secrets():
        for host in query.order_by('hostname'):
            attributes = plugin.get_attributes(host, False)['all']
            outcomes = rules['filter'].get_outcomes(
                host, attributes, persist_cache=False, use_cache=False)
            if outcomes.get('ignore_host'):
                hosts.append((host, _attribute_pairs(attributes)))
    return hosts[:_FILTERED_LIMIT], len(hosts), query.count()


_UNTEMPLATED_LIMIT = 1000


def _untemplated_hosts(hidden_accounts=()):
    """
    The live hosts and objects without any template the user may see,
    sorted by name, at most _UNTEMPLATED_LIMIT, leaving out the hosts of
    ``hidden_accounts`` ('' = hosts without an account). Each comes as
    (host, attributes), its labels and inventory as (name, text) pairs.
    Returns (hosts, total, accounts), accounts being the (name, count) of
    every source account among them before the hiding.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.views.host import _scope_hosts_to_user
    query = _scope_hosts_to_user(Host.objects(
        Q(cmdb_templates__size=0) | Q(cmdb_templates__exists=False),
        object_type__ne='template', deleted_at__exists=False,
    )).only('hostname', 'source_account_name', 'object_type', 'labels', 'inventory')
    accounts = Counter()
    for row in query.aggregate([{'$group': {'_id': '$source_account_name',
                                            'count': {'$sum': 1}}}]):
        accounts[row['_id'] or ''] += row['count']
    if hidden_accounts:
        hidden = list(hidden_accounts)
        if '' in hidden:
            # $nin with null also drops the hosts where the field is missing
            hidden.append(None)
        query = query.filter(source_account_name__nin=hidden)
    # Labels and inventory, the inventory wins as in the exports
    hosts = [(host, _attribute_pairs({**(host.labels or {}), **(host.inventory or {})}))
             for host in query.order_by('hostname').limit(_UNTEMPLATED_LIMIT)]
    return hosts, query.count(), sorted(accounts.items())


def _csv_response(filename, header, rows):
    """Build a streamed CSV response so operators can hand off findings."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    return Response(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition':
                 f'attachment; filename="{filename}"'},
    )


class DataQualityView(BaseView):
    """
    Read-only Reconciliation / Data Quality landing page. Lives next
    to the Hosts list rather than under any plugin so any account can
    see its own footprint.
    """

    def is_accessible(self):
        return current_user.is_authenticated and current_user.has_right('data_quality')

    @expose('/')
    def index(self):
        """Render the dashboard or stream a section as CSV."""
        # The dashboard counts CMDB data (lifecycle, stale, CMDB fields), so
        # in plain syncer mode the area opens with the attribute values.
        if not app.config.get('CMDB_MODE'):
            return redirect(url_for('.attributes'))
        now = datetime.utcnow()
        data = _collect(now)

        export = request.args.get('export')
        if export:
            return self._export(export, data)

        all_duplicates = request.args.get('duplicates') == 'all'
        if not all_duplicates:
            data['duplicates'] = data['duplicates'][:_DUPLICATE_HOST_LIMIT]
        _attach_duplicate_attributes(data['duplicates'])
        idx = _host_filter_indices()
        try:
            account_edit_url = url_for('accounts.edit_view')
        except Exception:  # pylint: disable=broad-except
            account_edit_url = None
        try:
            # Archive view has Hostname at flt0 and Account at flt1.
            archive_list_url = url_for('archive.index_view')
        except Exception:  # pylint: disable=broad-except
            archive_list_url = None
        return self.render(
            'admin/data_quality.html',
            now=now,
            host_list_url=url_for('host.index_view'),
            account_edit_url=account_edit_url,
            archive_list_url=archive_list_url,
            lifecycle_filter_idx=idx.get('Lifecycle State'),
            account_filter_idx=idx.get('Account'),
            hostname_filter_idx=idx.get('Hostname'),
            stale_filter_idx=idx.get('Stale'),
            all_duplicates=all_duplicates,
            duplicate_limit=_DUPLICATE_HOST_LIMIT,
            **data,
        )

    @expose('/duplicates/archive', methods=['POST'])
    def archive_duplicates(self):
        """
        Archive the ticked hosts of the duplicate list, like Delete in the
        host list: restorable from the Archive, an import does not bring
        them back. Needs the Hosts right.
        """
        # pylint: disable-next=import-outside-toplevel
        from application.views.host import _scope_hosts_to_user, archive_hosts
        target = url_for('.index') + '#duplicates'
        if not current_user.has_right('host'):
            flash('You need the Hosts right to archive hosts.', 'error')
            return redirect(target)
        ids = request.form.getlist('host_id')
        hosts = _scope_hosts_to_user(Host.objects(
            id__in=ids, object_type__ne='template', deleted_at__exists=False))
        actor = getattr(current_user, 'email', None) or 'web UI'
        count = archive_hosts(hosts, f"deleted via Data Quality by {actor}")
        flash(f'Archived {count} host(s). Restore them from Objects > Archive.',
              'success' if count else 'info')
        return redirect(target)

    @expose('/attributes')
    def attributes(self):
        """Values of the attributes across the live hosts, or their CSV."""
        # pylint: disable=import-outside-toplevel
        from application.views import data_quality_attributes as dqa
        field = request.args.get('field', 'labels')
        if field not in dqa.FIELDS:
            field = 'labels'
        mode = request.args.get('mode', 'prefix')
        if mode not in dqa.MODES:
            mode = 'prefix'
        name = request.args.get('name', '').strip()
        export = bool(request.args.get('export'))
        overview, attributes = dqa.collect(field, name, mode,
                                           limit=None if export else dqa.VALUE_LIMIT)
        if export and attributes is not None:
            return _csv_response(
                'attribute_values.csv', ['attribute', 'value', 'hosts'],
                [(attr['name'], value['display'], value['hosts'])
                 for attr in attributes for value in attr['values']])
        idx = _host_filter_indices()
        filter_idx = idx.get('Label Key:Value' if field == 'labels'
                             else 'Inventory Key:Value')
        return self.render(
            'admin/data_quality_attributes.html',
            fields=dqa.FIELDS, modes=dqa.MODES, field=field, mode=mode,
            name=name, overview=overview, attributes=attributes,
            live=dqa.live_host_count(), value_limit=dqa.VALUE_LIMIT,
            host_list_url=url_for('host.index_view'), filter_idx=filter_idx,
            cmdb_mode=app.config.get('CMDB_MODE'),
            docu_link=docu_links['attribute_values'],
        )

    @expose('/filtered', methods=['GET', 'POST'])
    def filtered(self):
        """
        The hosts the Filter rules of a module leave out of its export.
        The POST moves the ticked ones to the Archive.
        """
        if request.method == 'POST':
            return self._archive_filtered()
        modules = list(_filter_modules())
        module = request.args.get('module', '')
        result = None
        if module:
            if module not in modules:
                abort(404)
            hosts, total, checked = _filtered_hosts(module)
            result = {'hosts': hosts, 'total': total, 'checked': checked}
        return self.render('admin/data_quality_filtered.html', modules=modules,
                           module=module, result=result, limit=_FILTERED_LIMIT,
                           docu_link=docu_links['filtered_hosts'])

    @staticmethod
    def _archive_filtered():
        """
        Move the ticked hosts to the Archive: hosts need the Hosts right,
        objects the Objects right, like on their lists.
        """
        # pylint: disable-next=import-outside-toplevel
        from application.views.host import _scope_hosts_to_user, archive_hosts
        module = request.form.get('module', '')
        target = url_for('.filtered', module=module or None)
        allowed = [kind for kind, right in ((False, 'host'), (True, 'objects'))
                   if current_user.has_right(right)]
        hosts = list(_scope_hosts_to_user(Host.objects(
            hostname__in=request.form.getlist('hostname'),
            object_type__ne='template', deleted_at__exists=False)))
        if not hosts:
            flash('Tick the hosts to delete.', 'error')
            return redirect(target)
        chosen = [host for host in hosts if bool(host.is_object) in allowed]
        archived = archive_hosts(
            chosen, f'Deleted on Data Quality, Filtered Hosts of {module} '
                    f'(by {current_user.email})')
        flash(f'Moved {archived} host(s) to the Archive', 'success')
        if len(chosen) < len(hosts):
            flash(f'{len(hosts) - len(chosen)} host(s) kept: you need the Hosts or '
                  'Objects right for them.', 'error')
        return redirect(target)

    @expose('/cleanup', methods=['GET', 'POST'])
    def cleanup(self):
        """
        Clean the host data: lowercase hostnames, remove empty labels, labels
        a template provides anyway, or an attribute. GET with ``op`` shows the
        affected hosts, the confirmed POST writes. Writing needs the Hosts right.
        """
        op = request.values.get('op', '')
        params = {
            'field': request.values.get('field', 'labels'),
            'name': request.values.get('name', '').strip(),
            'mode': request.values.get('mode', 'exact'),
            'account': request.values.get('account', ''),
        }
        if op and op not in _CLEANUPS:
            abort(404)
        if op == 'template_labels' and not app.config.get('CMDB_MODE'):
            abort(404)
        if request.method == 'POST':
            if not current_user.has_right('host'):
                flash('You need the Hosts right to clean host data.', 'error')
                return redirect(url_for('.cleanup'))
            try:
                result = _run_cleanup(op, params, apply=True)
            except ValueError as error:
                flash(str(error), 'error')
                return redirect(url_for('.cleanup'))
            flash(_cleanup_summary(op, result, applied=True),
                  'warning' if result.get('collisions') else 'success')
            return redirect(url_for('.cleanup'))
        result = None
        if op:
            try:
                result = _run_cleanup(op, params, apply=False)
            except ValueError as error:
                flash(str(error), 'error')
                op = ''
        uppercase_hosts = Host.objects(object_type__ne='template', hostname__regex=r'[A-Z]')
        try:
            archive_list_url = url_for('archive.index_view')
        except Exception:  # pylint: disable=broad-except
            archive_list_url = None
        return self.render(
            'admin/data_quality_cleanup.html',
            op=op, params=params, result=result,
            summary=_cleanup_summary(op, result, applied=False) if result else '',
            uppercase_count=uppercase_hosts.count(),
            list_limit=_CLEANUP_LIST_LIMIT,
            host_list_url=url_for('host.index_view'),
            archive_list_url=archive_list_url,
            accounts=[account.name for account in Account.objects.only('name').order_by('name')],
            cmdb_mode=app.config.get('CMDB_MODE'),
            docu_link=docu_links['data_cleanup'],
        )

    @expose('/host_templates', methods=['GET', 'POST'])
    def host_templates(self):
        """
        Give a CMDB template to the hosts of a pasted host list, or take it
        off them. The first POST shows what would happen, the confirmed one
        writes it. Hosts the user may not see count as not found.
        """
        if not app.config.get('CMDB_MODE'):
            abort(404)
        # pylint: disable=import-outside-toplevel
        from application.views.host import _template_field_queryset
        templates = list(_template_field_queryset().only('hostname'))
        form = {key: request.form.get(key, '')
                for key in ('hostnames', 'mode', 'template_column', 'template_map')}
        form['template_ids'] = request.form.getlist('template_id')
        form['template_split'] = request.form.get('template_split') == '1'
        if form['mode'] not in _TEMPLATE_MODES:
            form['mode'] = 'assign'
        result = None
        if request.method == 'POST' and request.form.get('untemplated'):
            return self._assign_untemplated(templates)
        if request.method == 'POST':
            names, plan = _templates_per_host(form, templates)
            if names and not any(plan.values()) and pasted_table(form['hostnames']):
                # Pasted CSV without a template yet: the page offers its columns
                return self._render_host_templates(templates, form, None)
            if not names or not any(plan.values()):
                flash('Paste hostnames and pick a template', 'error')
                return redirect(url_for('.host_templates'))
            apply = bool(request.form.get('apply'))
            if apply and not current_user.has_right('host'):
                flash('You need the Hosts right to change templates.', 'error')
                return redirect(url_for('.host_templates'))
            result = _change_template_plan(form['mode'], names, plan, apply)
            if apply:
                verb = 'Assigned' if form['mode'] == 'assign' else 'Removed'
                flash(f"{verb} templates: {len(result['changed'])} host(s)", 'success')
                return redirect(url_for('.host_templates'))
        return self._render_host_templates(templates, form, result)

    def _render_host_templates(self, templates, form, result):
        """The Templates page of Data Quality."""
        hidden_accounts = request.args.getlist('hide_account')
        untemplated, untemplated_total, untemplated_accounts = (
            _untemplated_hosts(hidden_accounts) if request.args.get('untemplated')
            else (None, 0, []))
        # Pasted CSV offers templates by column value, as the host import
        table = pasted_table(form['hostnames'])
        columns = [col for col in table[0] if col != table[2]] if table else []
        all_values = {col: sorted({row[col] for row in table[1] if row[col]})
                      for col in columns}
        return self.render('admin/data_quality_host_templates.html',
                           templates=templates, form=form, result=result,
                           columns=columns, all_values=all_values,
                           untemplated=untemplated, untemplated_total=untemplated_total,
                           untemplated_accounts=untemplated_accounts,
                           hidden_accounts=hidden_accounts,
                           untemplated_limit=_UNTEMPLATED_LIMIT)

    @staticmethod
    def _assign_untemplated(templates):
        """Give the ticked templates to the ticked hosts without templates."""
        target = url_for('.host_templates', untemplated=1,
                         hide_account=request.form.getlist('hide_account'))
        if not current_user.has_right('host'):
            flash('You need the Hosts right to change templates.', 'error')
            return redirect(target)
        names = request.form.getlist('hostname')
        chosen = [tpl for tpl in templates
                  if str(tpl.id) in set(request.form.getlist('template_id'))]
        if not names or not chosen:
            flash('Tick hosts and at least one template.', 'error')
            return redirect(target)
        changed = set()
        for template in chosen:
            changed.update(_change_templates('assign', template, names, True)['changed'])
        flash(f"Assigned {', '.join(tpl.hostname for tpl in chosen)} to "
              f"{len(changed)} host(s)", 'success')
        return redirect(target)

    @staticmethod
    def _export(section, data):
        """Stream one of the dashboard tables as CSV."""
        exporters = {
            'duplicates': lambda d: _csv_response(
                'duplicates.csv', ['count', 'hostnames'],
                [(len(c), ', '.join(
                    m['name'] + (f" [{m['account']}]" if m['account'] else '')
                    + (' (archived)' if m['archived'] else '')
                    for m in c)) for c in d['duplicates']]),
            'empty_fields': lambda d: _csv_response(
                'empty_fields.csv', ['hostname', 'object_type', 'missing'],
                [(r['hostname'], r['object_type'], ', '.join(r['missing']))
                 for r in d['empty_fields']]),
            'missing_fields': lambda d: _csv_response(
                'missing_fields.csv', ['field', 'hosts_missing'],
                d['missing_top']),
            'silent_sources': lambda d: _csv_response(
                'silent_sources.csv', ['account', 'type'],
                [(r['name'], r['type']) for r in d['silent_sources']]),
            'sources': lambda d: _csv_response(
                'sources.csv',
                ['source', 'total', 'stale', 'archived',
                 'last_seen', 'freshness'],
                [(r['name'], r['total'], r['stale'], r['archived'],
                  r['last_seen'].isoformat() if r['last_seen'] else '',
                  r['freshness']) for r in d['sources']]),
            'types': lambda d: _csv_response(
                'object_types.csv',
                ['object_type', 'total', 'stale', 'with_missing_fields'],
                [(r['name'], r['total'], r['stale'], r['with_missing_fields'])
                 for r in d['types']]),
        }
        handler = exporters.get(section)
        if handler is None:
            return Response('unknown section', status=400)
        return handler(data)
