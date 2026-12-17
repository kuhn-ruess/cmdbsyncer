"""
Checkmk Data Quality checks.

Take a list of hostnames (typically uploaded as a CSV in the GUI) and check
them against a Checkmk account's monitoring data to answer three questions
operators regularly ask about their inventory:

* Is the host actually there (present in the monitoring)?
* Does its agent work (state of the ``Check_MK`` service)?
* Who is allowed to see it (the host's contact groups)?

The CSV parsing here is deliberately dependency-free and side-effect-free so it
can be unit tested without a Checkmk connection. The Checkmk request stack is
only pulled in by ``run_data_quality_check`` at call time.
"""
import csv
import io
import json
import re
import threading
from collections import Counter
from datetime import datetime

from application.helpers.pasted_hostnames import split_pasted_hostnames

# Livestatus state code -> human label. Host and service states share the
# 0/1/2/3 encoding but mean different things, so keep two maps.
HOST_STATE_LABELS = {0: 'UP', 1: 'DOWN', 2: 'UNREACHABLE'}
SERVICE_STATE_LABELS = {0: 'OK', 1: 'WARN', 2: 'CRIT', 3: 'UNKNOWN'}

# Column headers that mark the hostname column when the CSV carries a header
# row. Matched case-insensitively against the trimmed header cells.
_HOSTNAME_HEADERS = ('hostname', 'host_name', 'host', 'name')

def parse_hostnames_from_text(text):
    """
    The hostnames of free text pasted into a textarea, see
    split_pasted_hostnames.
    """
    return split_pasted_hostnames(text)


def _short_name(hostname):
    """Lowercased part before the first dot — the domain-agnostic key."""
    return hostname.split('.', 1)[0].lower()


def _short_name_index(names):
    """Index the given names by their short name for the domain-agnostic join."""
    index = {}
    for name in names:
        index.setdefault(_short_name(name), []).append(name)
    return index


def _resolve_name(hostname, names, short_index):
    """
    Find ``hostname`` in ``names``: an exact hit first, otherwise every name
    sharing its short part (the same host under a different domain).

    Returns ``(best_match, all_matches)``, both empty when nothing matches.
    """
    if hostname in names:
        return hostname, [hostname]
    matches = short_index.get(_short_name(hostname), [])
    if matches:
        return matches[0], matches
    return None, []


def parse_hostnames_from_csv(text):
    """
    Extract a de-duplicated, order-preserving list of hostnames from CSV text.

    The hostname column is picked as follows:

    * If the first row contains a cell like ``hostname`` / ``host`` / ``name``
      (case-insensitive), that column is used and the header row is skipped.
    * Otherwise the first column is used and no row is treated as a header.

    Empty cells and blank lines are ignored; surrounding whitespace is stripped.
    """
    if not text:
        return []

    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if any((cell or '').strip() for cell in row)]
    if not rows:
        return []

    column = 0
    start = 0
    header = [(cell or '').strip().lower() for cell in rows[0]]
    for candidate in _HOSTNAME_HEADERS:
        if candidate in header:
            column = header.index(candidate)
            start = 1
            break

    hostnames = []
    seen = set()
    for row in rows[start:]:
        if column >= len(row):
            continue
        name = (row[column] or '').strip()
        if not name or name in seen:
            continue
        seen.add(name)
        hostnames.append(name)
    return hostnames


def _fetch_monitored_hosts(cmk, labels=False):
    """
    Map every monitored host to its state and contact groups (one API call),
    with ``labels`` also to its effective host labels.
    """
    url = "domain-types/host/collections/all"
    columns = ['name', 'state', 'contact_groups']
    if labels:
        columns.append('labels')
    params = {"columns": columns}
    data, _headers = cmk.request(url, method="GET", params=params)
    result = {}
    for row in data.get('value', []) or []:
        ext = row.get('extensions', {}) or {}
        name = ext.get('name') or row.get('id')
        if not name:
            continue
        result[name] = {
            'state': ext.get('state'),
            'contact_groups': ext.get('contact_groups') or [],
        }
        if labels:
            result[name]['labels'] = ext.get('labels') or {}
    return result


def _fetch_checkmk_services(cmk):
    """Map every host to its ``Check_MK`` service state/output (one API call)."""
    url = "domain-types/service/collections/all"
    query = {"op": "=", "left": "description", "right": "Check_MK"}
    params = {
        "query": json.dumps(query),
        "columns": ['host_name', 'state', 'plugin_output'],
    }
    data, _headers = cmk.request(url, method="GET", params=params)
    result = {}
    for row in data.get('value', []) or []:
        ext = row.get('extensions', {}) or {}
        host_name = ext.get('host_name')
        if not host_name:
            continue
        result[host_name] = {
            'state': ext.get('state'),
            'output': ext.get('plugin_output') or '',
        }
    return result


def build_report(hostnames, monitored_hosts, checkmk_services):
    """
    Join the uploaded hostnames against the fetched monitoring data.

    Each host gets one of three states:

    * ``found`` — an exact name match exists in the monitoring.
    * ``domain_mismatch`` — no exact match, but a host with the same short name
      (part before the first dot) exists under a different name. This catches
      the "created with a different domain" / "given without a domain but
      monitored with one" cases the operator cares about; ``matched_names``
      lists the actual Checkmk name(s).
    * ``missing`` — neither an exact nor a short-name match exists.

    Pure function (no I/O) so the join logic is unit-testable. Returns a dict
    with a per-host ``results`` list and an aggregate ``summary``.
    """
    # Index the monitored hosts by short name so a domain mismatch is a cheap
    # dict lookup instead of an O(hosts) scan per uploaded host.
    short_index = _short_name_index(monitored_hosts)

    results = []
    summary = {
        'total': len(hostnames),
        'found': 0,
        'domain_mismatch': 0,
        'missing': 0,
        'agent_ok': 0,
        'agent_problem': 0,
        'no_agent': 0,
    }
    for hostname in hostnames:
        entry = {
            'hostname': hostname,
            'status': 'missing',
            'exists': False,
            'cmk_name': None,
            'matched_names': [],
            'host_state': None,
            'contact_groups': [],
            'agent_state': None,
            'agent_output': '',
        }
        match, matches = _resolve_name(hostname, monitored_hosts, short_index)
        if match == hostname:
            entry['status'] = 'found'
            entry['cmk_name'] = hostname
            summary['found'] += 1
        elif match:
            entry['status'] = 'domain_mismatch'
            entry['cmk_name'] = match
            entry['matched_names'] = matches
            summary['domain_mismatch'] += 1
        else:
            summary['missing'] += 1

        cmk_name = entry['cmk_name']
        if cmk_name is not None:
            entry['exists'] = True
            host = monitored_hosts[cmk_name]
            entry['host_state'] = HOST_STATE_LABELS.get(host['state'], host['state'])
            entry['contact_groups'] = host['contact_groups']
            service = checkmk_services.get(cmk_name)
            if service is None:
                summary['no_agent'] += 1
            else:
                state = service['state']
                entry['agent_state'] = SERVICE_STATE_LABELS.get(state, state)
                entry['agent_output'] = service['output']
                if state == 0:
                    summary['agent_ok'] += 1
                else:
                    summary['agent_problem'] += 1
        results.append(entry)
    return {'results': results, 'summary': summary}


def cmdb_candidates(report):
    """
    Pure: every name a report row could be stored under in the syncer's CMDB —
    the name that was given plus the name(s) the host carries in Checkmk.
    """
    names = set()
    for entry in report['results']:
        names.add(entry['hostname'])
        names.update(entry.get('matched_names') or [])
    return names


def attach_cmdb_info(report, cmdb_hosts):
    """
    Enrich every report row with the syncer's own CMDB state: under which name
    the host is known there (``cmdb_name``, ``None`` when it is not) and which
    CMDB templates it carries (``cmdb_templates``).

    ``cmdb_hosts`` maps a hostname to its list of template names. A row is
    matched by the name that was given first and by the Checkmk name(s) second,
    because the CMDB may know the host under either one.

    Pure function; mutates and returns the given report so the summary gains
    the ``in_cmdb`` / ``with_template`` / ``without_template`` counts.
    """
    summary = report['summary']
    summary.update({'in_cmdb': 0, 'with_template': 0, 'without_template': 0})
    for entry in report['results']:
        entry['cmdb_name'] = None
        entry['cmdb_templates'] = []
        candidates = [entry['hostname']] + list(entry.get('matched_names') or [])
        for candidate in candidates:
            if candidate not in cmdb_hosts:
                continue
            entry['cmdb_name'] = candidate
            entry['cmdb_templates'] = cmdb_hosts[candidate]
            summary['in_cmdb'] += 1
            if entry['cmdb_templates']:
                summary['with_template'] += 1
            else:
                summary['without_template'] += 1
            break
    return report


def visible_cmdb_hosts(names, template_scope=None):
    """
    Queryset of the syncer hosts named ``names`` a template-restricted
    operator may work with: the hosts carrying one of their templates plus
    the hosts no template has claimed yet — those are the ones the Data
    Quality page lets them take over. Hosts carrying somebody else's
    template stay invisible. ``template_scope`` None = every host.
    """
    # pylint: disable=import-outside-toplevel
    from mongoengine import Q
    from application.models.host import Host
    from application.models.host_templates import template_ids_for_names

    query = Host.objects(hostname__in=list(names), object_type__ne='template',
                         deleted_at__exists=False)
    if template_scope is None:
        return query
    own = list(template_ids_for_names(template_scope))
    # `cmdb_templates.0` misses for every empty shape — field absent, null
    # and empty list — the same test the host list's template filter uses.
    return query.filter(
        Q(cmdb_templates__in=own)
        | Q(__raw__={'cmdb_templates.0': {'$exists': False}}))


def _fetch_cmdb_hosts(names_wanted, template_scope=None):
    """
    Map every given name that exists as a syncer host to its CMDB template
    names. Archived templates are left out — they no longer contribute to an
    export — and the template names are resolved from one lookup table instead
    of dereferencing each host's references one by one.

    ``template_scope`` is the caller's CMDB-template allowlist (None for
    unrestricted); everything it hides counts as "not in the CMDB" for the
    report (see :func:`visible_cmdb_hosts`).
    """
    names = _template_name_map()
    hosts = visible_cmdb_hosts(names_wanted, template_scope) \
        .only('hostname', 'cmdb_templates').no_dereference()
    return {host.hostname: _template_names(host, names) for host in hosts}


def run_data_quality_check(account_name, hostnames, template_scope=None):
    """
    Run the full data quality check for ``hostnames`` against ``account_name``.

    Instantiates the Checkmk client, fetches the monitoring data in two bulk
    calls, joins it against the uploaded hostnames and adds what the syncer's
    own CMDB knows about them. The Checkmk import is local so this module stays
    importable without the request stack.

    ``template_scope`` limits the CMDB side of the report to hosts carrying
    one of those templates (see :func:`_fetch_cmdb_hosts`).
    """
    # pylint: disable=import-outside-toplevel
    from .cmk2 import CMK2
    cmk = CMK2(account_name)
    monitored_hosts = _fetch_monitored_hosts(cmk)
    checkmk_services = _fetch_checkmk_services(cmk)
    report = build_report(hostnames, monitored_hosts, checkmk_services)
    return attach_cmdb_info(
        report, _fetch_cmdb_hosts(cmdb_candidates(report), template_scope))


def filter_uppercase_hostnames(names):
    """
    Pure: from an iterable of hostnames return the ones that carry uppercase
    letters, each as ``{'name': <original>, 'suggested': <lowercased>}``,
    sorted case-insensitively by name. Checkmk treats hostnames
    case-sensitively, so a mixed-case name is a common data-quality problem.
    """
    hosts = [{'name': name, 'suggested': name.lower()}
             for name in names if name != name.lower()]
    hosts.sort(key=lambda host: host['name'].lower())
    return hosts


def filter_non_fqdn_hostnames(names):
    """
    Pure: from an iterable of hostnames return the ones that are not a
    fully-qualified domain name — i.e. carry no dot — each as ``{'name': ...}``,
    sorted case-insensitively by name.
    """
    hosts = [{'name': name} for name in names if '.' not in name]
    hosts.sort(key=lambda host: host['name'].lower())
    return hosts


def filter_hosts_not_in_syncer(cmk_hosts, syncer_names, lowercase=False,
                               account_label=None, archived_names=()):
    """
    Pure: the Checkmk hosts the Syncer has no host for, each as
    ``{'name': <Checkmk name>, 'syncer_names': [...], 'labels': {...}}``,
    sorted case-insensitively. ``cmk_hosts`` maps each Checkmk name to its
    data as fetched by :func:`_fetch_monitored_hosts`. ``syncer_names``
    lists the Syncer hosts with the same short name under another domain:
    those are likely the same host, so taking them over would create a
    duplicate. ``lowercase`` follows
    LOWERCASE_HOSTNAMES, the Syncer then stores every name lowercased.
    With ``account_label`` only hosts whose ``cmdb_syncer`` label has that
    value count: the Syncer exported them from this account, yet has no
    host for them any more. A host in ``archived_names`` is in the Archive
    of the Syncer: listed with ``archived`` set to that name, to restore it
    instead of taking it over.
    """
    known = set(syncer_names)
    archived = set(archived_names)
    short_index = _short_name_index(known)
    hosts = []
    for name, data in cmk_hosts.items():
        stored = name.lower() if lowercase else name
        if stored in known:
            continue
        if account_label and \
                (data.get('labels') or {}).get('cmdb_syncer') != account_label:
            continue
        hosts.append({'name': name,
                      'archived': stored if stored in archived else None,
                      'syncer_names': short_index.get(_short_name(name), []),
                      'labels': data.get('labels') or {}})
    hosts.sort(key=lambda host: host['name'].lower())
    return hosts


def find_hosts_not_in_syncer(account_name, only_syncer_label=False):
    """
    Fetch every monitored host of ``account_name`` and return those the
    Syncer has no host for (see :func:`filter_hosts_not_in_syncer`), with
    their Checkmk labels and ``label_keys``, the sorted keys of those labels.
    Hosts in the Archive are listed too, marked, to be restored instead.
    Templates never count, objects do: an export can send them. With
    ``only_syncer_label`` only the hosts the Syncer exported from this
    account, by their ``cmdb_syncer`` label.
    """
    # pylint: disable=import-outside-toplevel
    from application import app
    from application.models.account import Account
    from application.models.host import Host
    not_template = Host.objects(object_type__ne='template')
    syncer_names = list(not_template.filter(deleted_at__exists=False).scalar('hostname'))
    archived_names = list(not_template.filter(deleted_at__exists=True).scalar('hostname'))
    lowercase = app.config['LOWERCASE_HOSTNAMES']
    account_label = None
    if only_syncer_label:
        account_label = str(Account.objects.get(name=account_name).id)
    result = _scan_account(
        account_name,
        lambda hosts: filter_hosts_not_in_syncer(hosts, syncer_names, lowercase,
                                                 account_label, archived_names),
        labels=True)
    result['label_keys'] = sorted({key for host in result['hosts']
                                   for key in host['labels']})
    return result


# Inventory key of the attributes the Data Quality pages write; an
# import replaces the labels of its hosts, the inventory stays
DQ_ATTRIBUTE_KEY = 'cmk_dq'


def hostname_pattern(hostname):
    """
    Pure: the short name of a host with every run of digits as ``#``, the
    tokens split at ``-``, ``_`` and ``.``. ``srv-ber-web01`` gives
    ``['srv', 'ber', 'web#']``.
    """
    short = _short_name(hostname)
    return [token for token in re.split(r'[-_.]', re.sub(r'\d+', '#', short))
            if token]


def _pattern_prefixes(tokens):
    """
    Pure: the keys a host is grouped under, longest first: the whole
    pattern, then shorter prefixes down to two tokens. A name of one
    token is its own key when it has three characters besides digits.
    """
    if len(tokens) == 1:
        if len(tokens[0].replace('#', '')) >= 3:
            yield True, tokens[0]
        return
    for length in range(len(tokens), 1, -1):
        yield length == len(tokens), '-'.join(tokens[:length])


def template_index(templated_hosts):
    """
    Pure: from (hostname, template names) pairs the count of every template
    per hostname pattern and prefix of it, and the number of hosts there.
    """
    index = {}
    for hostname, templates in templated_hosts:
        for _full, key in _pattern_prefixes(hostname_pattern(hostname)):
            entry = index.setdefault(key, {'hosts': 0, 'templates': Counter()})
            entry['hosts'] += 1
            entry['templates'].update(set(templates))
    return index


def suggest_template(hostname, index, allowed=None, own=()):
    """
    Pure: the template most other hosts with a name like ``hostname``
    carry, as ``{'template', 'basis', 'hosts', 'of'}``, or None. The
    longest matching prefix of the hostname pattern wins; ``allowed``
    limits the templates that may be suggested. ``own`` are the templates
    of the host itself when it is counted in ``index``: it does not
    suggest to itself.
    """
    own = set(own)
    for full, key in _pattern_prefixes(hostname_pattern(hostname)):
        entry = index.get(key)
        if not entry or entry['hosts'] - bool(own) == 0:
            continue
        counts = [(count - (name in own), name)
                  for name, count in entry['templates'].items()
                  if allowed is None or name in allowed]
        counts = [pair for pair in counts if pair[0]]
        if not counts:
            continue
        # Most hosts first, the name decides a tie
        count, name = min(counts, key=lambda pair: (-pair[0], pair[1]))
        return {'template': name, 'basis': key if full else f'{key}*',
                'hosts': count, 'of': entry['hosts'] - bool(own)}
    return None


def match_filtered_to_checkmk(filtered, cmk_hosts):
    """
    Pure: the filtered Syncer hosts that have a host of the same name in
    Checkmk, case ignored. ``filtered`` holds (hostname, template names)
    pairs, ``cmk_hosts`` maps each Checkmk name to its folder and labels.
    """
    by_lower = {name.lower(): name for name in cmk_hosts}
    rows = []
    for hostname, templates in filtered:
        cmk_name = by_lower.get(hostname.lower())
        if cmk_name is None:
            continue
        data = cmk_hosts[cmk_name]
        rows.append({'name': hostname, 'cmk_name': cmk_name,
                     'folder': data.get('folder') or '/',
                     'labels': data.get('labels') or {},
                     'templates': templates})
    return rows


def _fetch_checkmk_setup_hosts(cmk):
    """Map every host in the setup of Checkmk to its folder and labels."""
    data, _headers = cmk.request("domain-types/host_config/collections/all",
                                 method="GET")
    result = {}
    for row in data.get('value', []) or []:
        ext = row.get('extensions', {}) or {}
        if name := row.get('id'):
            result[name] = {
                'folder': ext.get('folder') or '/',
                'labels': (ext.get('attributes') or {}).get('labels') or {},
            }
    return result


def _template_name_map():
    """Template id -> name of every live template."""
    # pylint: disable-next=import-outside-toplevel
    from application.models.host import Host
    return {template.id: template.hostname
            for template in Host.objects(object_type='template',
                                         deleted_at__exists=False).only('hostname')}


def _template_names(host, names):
    """The names of the live templates of ``host``, references not loaded."""
    return [names[ref_id] for ref_id in
            (getattr(reference, 'id', reference)
             for reference in host.cmdb_templates or [])
            if ref_id in names]


def find_filtered_in_checkmk(account_name):
    """
    The Syncer hosts the Checkmk Filter rules leave out of the export that
    Checkmk still has, with their Checkmk folder and labels, their
    templates and a template suggested by similar hostnames. Only hosts
    the current user may see, only templates they may assign.
    """
    # pylint: disable=import-outside-toplevel
    from flask_login import current_user
    from application.views.data_quality import filtered_host_query, iter_filtered_hosts
    from .cmk2 import CMK2
    cmk_hosts = _fetch_checkmk_setup_hosts(CMK2(account_name))
    names = _template_name_map()
    filtered = [(host.hostname, _template_names(host, names))
                for host, _attributes in iter_filtered_hosts('Checkmk',
                                                             filtered_host_query())]
    rows = match_filtered_to_checkmk(filtered, cmk_hosts)
    _add_suggestions(rows, names, current_user.template_scope())
    return {'hosts': rows, 'total': len(cmk_hosts), 'filtered': len(filtered),
            'attribute_key': DQ_ATTRIBUTE_KEY}


def _add_suggestions(rows, names, template_scope):
    """
    Give every row the template suggested by the other hosts with a
    similar name.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.models.host import Host
    templated = Host.objects(object_type__ne='template', deleted_at__exists=False,
                             __raw__={'cmdb_templates.0': {'$exists': True}}) \
        .only('hostname', 'cmdb_templates').no_dereference()
    index = template_index((host.hostname, _template_names(host, names))
                           for host in templated)
    allowed = set(cmdb_template_names(template_scope))
    for row in rows:
        row['suggestion'] = suggest_template(row['name'], index, allowed,
                                             own=row['templates'])


# The most hosts the page Hosts not in Checkmk lists
NOT_IN_CHECKMK_LIMIT = 1000


def find_hosts_not_in_checkmk(account_name, include_filtered=False):
    """
    The Syncer hosts and objects the setup of Checkmk has no host for,
    case ignored, with their labels and templates and a template suggested
    by similar hostnames. Hosts the Checkmk Filter rules leave out only
    with ``include_filtered``, marked. Only hosts the current user may
    see, at most NOT_IN_CHECKMK_LIMIT.
    """
    # pylint: disable=import-outside-toplevel
    from flask_login import current_user
    from application.views.data_quality import filtered_host_query, iter_filtered_hosts
    from .cmk2 import CMK2
    in_checkmk = {name.lower() for name in _fetch_checkmk_setup_hosts(CMK2(account_name))}
    query = filtered_host_query()
    ignored = {host.hostname for host, _attributes in iter_filtered_hosts('Checkmk', query)}
    names = _template_name_map()
    rows = []
    for host in query.only('hostname', 'labels', 'cmdb_templates').no_dereference() \
            .order_by('hostname'):
        if host.hostname.lower() in in_checkmk:
            continue
        filtered = host.hostname in ignored
        if filtered and not include_filtered:
            continue
        rows.append({'name': host.hostname, 'labels': host.labels or {},
                     'templates': _template_names(host, names), 'filtered': filtered})
    total = len(rows)
    rows = rows[:NOT_IN_CHECKMK_LIMIT]
    _add_suggestions(rows, names, current_user.template_scope())
    return {'hosts': rows, 'missing': total, 'total': len(in_checkmk),
            'attribute_key': DQ_ATTRIBUTE_KEY}


def select_unreachable(hosts, monitored, services, include_agent=False):
    """
    Pure: the rows of the Syncer hosts that Checkmk monitors as DOWN or
    UNREACHABLE, with ``include_agent`` also those whose ``Check_MK``
    service is not OK. ``hosts`` holds (hostname, labels, template names),
    ``monitored`` and ``services`` come from _fetch_monitored_hosts and
    _fetch_checkmk_services. Names match case ignored.
    """
    by_lower = {name.lower(): name for name in monitored}
    rows = []
    for hostname, labels, templates in hosts:
        cmk_name = by_lower.get(hostname.lower())
        if cmk_name is None:
            continue
        problems = []
        state = monitored[cmk_name]['state']
        if state in (1, 2):
            problems.append(HOST_STATE_LABELS[state])
        agent = services.get(cmk_name)
        if include_agent and agent and agent['state'] not in (0, None):
            label = SERVICE_STATE_LABELS.get(agent['state'], agent['state'])
            problems.append(f"Check_MK {label}")
        if problems:
            rows.append({'name': hostname, 'cmk_name': cmk_name, 'labels': labels,
                         'templates': templates, 'problems': problems})
    return rows


def find_unreachable_hosts(account_name, include_agent=False):
    """
    The Syncer hosts the Checkmk Filter rules let through that the
    account monitors as DOWN or UNREACHABLE, with ``include_agent`` also
    those with a Check_MK service that is not OK, with their labels and
    templates and a template suggested by similar hostnames. Only hosts
    the current user may see.
    """
    # pylint: disable=import-outside-toplevel
    from flask_login import current_user
    from application.views.data_quality import filtered_host_query, iter_filtered_hosts
    from .cmk2 import CMK2
    cmk = CMK2(account_name)
    monitored = _fetch_monitored_hosts(cmk)
    services = _fetch_checkmk_services(cmk) if include_agent else {}
    query = filtered_host_query()
    ignored = {host.hostname for host, _attributes in iter_filtered_hosts('Checkmk', query)}
    names = _template_name_map()
    hosts = ((host.hostname, host.labels or {}, _template_names(host, names))
             for host in query.only('hostname', 'labels', 'cmdb_templates')
             .no_dereference().order_by('hostname')
             if host.hostname not in ignored)
    rows = select_unreachable(hosts, monitored, services, include_agent)
    _add_suggestions(rows, names, current_user.template_scope())
    return {'hosts': rows, 'total': len(monitored),
            'attribute_key': DQ_ATTRIBUTE_KEY}


def write_dq_attribute(values, name):
    """
    Write the attribute ``name`` with the value given per host in
    ``values`` (hostname -> value) to the inventory of those hosts, under
    DQ_ATTRIBUTE_KEY, where an import does not replace it. An empty
    value removes the attribute. Only hosts the current user may see.
    Returns the number of hosts changed.
    """
    # pylint: disable=import-outside-toplevel
    from application.helpers.mongo_keys import validate_mongo_key
    from application.models.host import Host
    from application.views.host import _scope_hosts_to_user
    key = f'{DQ_ATTRIBUTE_KEY}__{name}'
    validate_mongo_key(key, "inventory")
    changed = 0
    for host in _scope_hosts_to_user(Host.objects(
            hostname__in=list(values), deleted_at__exists=False)):
        value = values[host.hostname]
        if value:
            changed += host.set_inventory_attribute(key, value)
        elif key in host.inventory:
            del host.inventory[key]
            host.cache = {}
            host.save()
            changed += 1
    return changed


def find_uppercase_hosts(account_name):
    """
    Fetch every monitored host of ``account_name`` and return those whose name
    contains uppercase letters. Returns a dict with a ``hosts`` list (see
    :func:`filter_uppercase_hostnames`) and a ``total`` count of hosts scanned.
    """
    return _scan_account(account_name, filter_uppercase_hostnames)


def find_non_fqdn_hosts(account_name):
    """
    Fetch every monitored host of ``account_name`` and return those that are not
    a fully-qualified domain name (no dot). Returns a dict with a ``hosts`` list
    (see :func:`filter_non_fqdn_hostnames`) and a ``total`` count scanned.
    """
    return _scan_account(account_name, filter_non_fqdn_hostnames)


def _scan_account(account_name, name_filter, labels=False):
    """
    Fetch the account's monitored hosts and apply ``name_filter`` to their
    names, or with ``labels`` to the host data including labels.
    """
    # pylint: disable=import-outside-toplevel
    from .cmk2 import CMK2
    cmk = CMK2(account_name)
    monitored_hosts = _fetch_monitored_hosts(cmk, labels=labels)
    return {
        'hosts': name_filter(monitored_hosts if labels
                             else monitored_hosts.keys()),
        'total': len(monitored_hosts),
    }


def cmdb_template_names(template_scope=None):
    """
    Sorted names of the CMDB templates that can be applied to new hosts,
    limited to ``template_scope`` when the operator may only use some of
    them (None = every template).
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host_templates import assignable_templates
    return [h.hostname for h in
            assignable_templates(template_scope)
                .only('hostname').order_by('hostname')]


def apply_domain(hostnames, domain):
    """
    Pure: append ``domain`` to every hostname that carries no domain part.
    Names that already contain a dot keep the domain they came with, so a
    mixed list of short names and FQDNs can be created in one go. An empty
    domain leaves the list unchanged.
    """
    suffix = (domain or '').strip().strip('.')
    if not suffix:
        return list(hostnames)
    return [name if '.' in name else f'{name}.{suffix}' for name in hostnames]


def apply_lowercase(hostnames, lowercase):
    """
    Pure: lowercase every hostname when *lowercase* is set, otherwise return
    the list unchanged. Checkmk treats hostnames case-sensitively, so a name
    the uppercase check reported is best carried into the syncer lowercased.
    """
    if not lowercase:
        return list(hostnames)
    return [name.lower() for name in hostnames]


def missing_hostnames(hostnames):
    """The given hostnames the Syncer does not know yet."""
    # pylint: disable-next=import-outside-toplevel
    from application.models.host import Host
    return [name for name in hostnames if not Host.get_host(name, create=False)]


def create_internal_cmdb_hosts(hostnames, template_names=None, domain=None,
                               template_scope=None, lowercase=False):
    """
    Create the given hostnames as internal CMDB-managed hosts (source ``cmdb``,
    not CMDB objects), optionally assigning CMDB templates so the new hosts
    inherit their labels/attributes at export time. ``domain`` is appended to
    every name that has no domain part (see :func:`apply_domain`), and
    ``lowercase`` lowercases the result including that domain.

    Mirrors the internal-CMDB stamping the Host admin view does on save. Hosts
    that already exist are left untouched and reported under ``skipped``.
    Returns a summary dict with the created and skipped hostnames.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    from application.models.account import (
        CMDB_SOURCE_ACCOUNT_ID, CMDB_SOURCE_ACCOUNT_NAME)

    hostnames = apply_lowercase(apply_domain(hostnames, domain), lowercase)
    template_names = [name.strip() for name in (template_names or [])
                      if (name or '').strip()]
    templates = [_require_template(name, template_scope)
                 for name in template_names]

    created = []
    skipped = []
    for hostname in hostnames:
        host = Host.get_host(hostname)
        if not host:
            continue
        if host.id:  # already exists — never overwrite a foreign object
            skipped.append(host.hostname)
            continue
        now = datetime.utcnow()
        host.last_import_sync = now
        host.last_import_seen = now
        # CMDB-managed *host*, not a CMDB object: keep is_object False so the
        # new entries show up in the normal host list (and get exported to
        # Checkmk) instead of landing in the Objects view.
        host.is_object = False
        host.object_type = 'host'
        host.source_account_id = CMDB_SOURCE_ACCOUNT_ID
        host.source_account_name = CMDB_SOURCE_ACCOUNT_NAME
        host.no_autodelete = True
        if templates:
            host.cmdb_templates = list(templates)
        host.set_inventory_attributes(CMDB_SOURCE_ACCOUNT_NAME)
        host.save()
        created.append(host.hostname)
    return {'created': created, 'skipped': skipped, 'templates': template_names,
            'domain': domain, 'lowercase': bool(lowercase)}


def _require_template(template_name, template_scope=None):
    """
    Look up a CMDB template by name, raising ValueError when it is gone —
    or when ``template_scope`` says the operator may not use it. Both cases
    report the same message: a restricted operator learns nothing about the
    templates other teams work with.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host_templates import get_template
    template = None
    if template_scope is None or template_name in template_scope:
        template = get_template(template_name)
    if template is None:
        raise ValueError(f"CMDB template '{template_name}' not found")
    return template


def assign_cmdb_templates(hostnames, template_name, template_scope=None):
    """
    Give the CMDB template ``template_name`` to hosts that already exist in the
    syncer, keeping the templates they carry already. Raises ValueError when
    the template does not exist or is outside ``template_scope``. Hosts the
    operator may not work with (see :func:`visible_cmdb_hosts`) are reported
    as ``missing`` instead of being touched. Returns the per-outcome hostname
    lists of
    :func:`application.models.host_templates.assign_template_by_hostname`.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host_templates import assign_template_by_hostname
    template = _require_template(template_name, template_scope)
    if template_scope is None:
        return assign_template_by_hostname(template, hostnames)
    allowed = {host.hostname for host in
               visible_cmdb_hosts(hostnames, template_scope).only('hostname')}
    result = assign_template_by_hostname(
        template, [name for name in hostnames if name in allowed])
    result['missing'] += [name for name in hostnames if name not in allowed]
    return result


def folders_with_permissions(api_folders):
    """
    Pick the folders that carry their own ``contactgroups`` attribute (the
    folder permissions) from a Checkmk folder list. Returns a list of
    ``{'path': ..., 'title': ..., 'groups': [...]}`` sorted by path.
    """
    folders = {}
    for folder in api_folders:
        ext = folder.get('extensions', {}) or {}
        contactgroups = (ext.get('attributes', {}) or {}).get('contactgroups')
        if not contactgroups:
            continue
        path = ext.get('path') or '/'
        groups = contactgroups.get('groups', []) \
            if isinstance(contactgroups, dict) else []
        folders[path] = {'path': path, 'title': folder.get('title', ''),
                         'groups': list(groups or [])}
    return [folders[path] for path in sorted(folders)]


# How many folders one bulk update changes. Checkmk writes every folder
# within the one request, so a block must stay short enough to answer
# before the request timeout of the account.
FOLDER_BULK_SIZE = 50


def _folder_list(cmk):
    """Every folder of a Checkmk site, the main folder included."""
    data, _ = cmk.request("domain-types/folder_config/collections/all"
                          "?parent=/&recursive=true&show_hosts=false")
    api_folders = list((data or {}).get('value', []) or [])
    root, _ = cmk.request("objects/folder_config/~")
    if root:
        api_folders.append(root)
    return api_folders


def find_folder_permissions(account_name):
    """
    List the folders of ``account_name`` with explicitly set permissions
    (contact groups), the main folder included.
    """
    # pylint: disable=import-outside-toplevel
    from .cmk2 import CMK2
    api_folders = _folder_list(CMK2(account_name))
    paths = {(f.get('extensions', {}) or {}).get('path') or '/'
             for f in api_folders}
    return {'folders': folders_with_permissions(api_folders),
            'total': len(paths)}


def remove_folder_permissions(account_name, paths):
    """
    Remove the ``contactgroups`` attribute from each folder in ``paths``, so
    the folder inherits its permissions again and the next Checkmk export
    sets the ones its rules ask for.

    One folder list says which of them still carry permissions, then bulk
    updates change them in blocks: one request per folder, and a GET for
    its ETag before, took long enough for a site with many folders to run
    into the gateway timeout. A folder that has none any more is skipped,
    Checkmk refuses a whole block that removes a missing attribute.
    Returns ``{'removed': [...], 'skipped': [...], 'failed': [(path,
    error), ...]}``.
    """
    # pylint: disable=import-outside-toplevel
    from .cmk2 import CMK2, CmkException
    cmk = CMK2(account_name)
    current = {x['path'] for x in folders_with_permissions(_folder_list(cmk))}
    result = {'removed': [], 'skipped': [], 'failed': []}
    todo = []
    for path in paths:
        (todo if path in current else result['skipped']).append(path)
    for start in range(0, len(todo), FOLDER_BULK_SIZE):
        block = todo[start:start + FOLDER_BULK_SIZE]
        try:
            cmk.request("domain-types/folder_config/actions/bulk-update/invoke",
                        method='PUT',
                        data={'entries': [{'folder': path,
                                           'remove_attributes': ['contactgroups']}
                                          for path in block]})
        except CmkException as error:
            result['failed'] += [(path, str(error)) for path in block]
            continue
        result['removed'] += block
    return result


def _run_folder_permissions_cleanup(account_name, paths):
    """Remove the permissions and write the outcome into the Log."""
    # pylint: disable=import-outside-toplevel
    from application import app, log
    with app.app_context():
        details = [('account', account_name)]
        try:
            result = remove_folder_permissions(account_name, paths)
        except Exception as error:  # pylint: disable=broad-exception-caught
            # A thread dying silently would leave nothing on any page
            log.log(f"Checkmk Cleanup: folder permissions of {account_name} not removed",
                    source="Checkmk Cleanup", details=details + [('error', str(error))])
            return
        details += [('removed', path) for path in result['removed']]
        details += [('skipped', f"{path}: has no permissions any more")
                    for path in result['skipped']]
        details += [('error', f"{path}: {error}") for path, error in result['failed']]
        log.log(f"Checkmk Cleanup: removed the permissions of "
                f"{len(result['removed'])} folder(s) in {account_name}",
                source="Checkmk Cleanup", details=details)


def start_folder_permissions_cleanup(account_name, paths):
    """
    Remove the permissions in a thread, the web request returns at once.
    The result goes into the Log.
    """
    threading.Thread(target=_run_folder_permissions_cleanup,
                     args=(account_name, list(paths)), daemon=True,
                     name=f'cmk-folder-cleanup-{account_name}').start()
