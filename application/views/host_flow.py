"""
Flow of a host: where it comes from and the way it takes through a module

The origin is read from the host and the account that imported it. The
way through a module is the debug run of that module, cut down to the
rules that change something, each with what it changes, in the order the
export runs them.
"""
import json

from application.models.account import (Account, CMDB_SOURCE_ACCOUNT_ID,
                                        CMDB_SOURCE_ACCOUNT_NAME)
from application.models.host import Host

# Modules a host goes through, as the debug page names them
FLOW_MODES = (
    ('checkmk_host', 'Checkmk'),
    ('netbox_device', 'Netbox Device'),
    ('ansible_host', 'Ansible'),
    ('idoit_host', 'i-doit'),
    ('servicenow_host', 'ServiceNow'),
    ('vmware_host', 'VMware'),
    ('jira_cloud_host', 'Jira Cloud'),
)

# The rule groups every module has, in the order an export runs them;
# the groups of a single module follow after them
_STEPS = (
    ('CustomAttributes', 'Custom Attributes'),
    ('rewrite', 'Rewrite Attributes'),
    ('filter', 'Filter'),
    ('actions', 'Export Rules'),
)


# Rule groups that run before the filter decides about the host
_BEFORE_FILTER = ('CustomAttributes', 'rewrite', 'filter')


def _text(value):
    """A value as one line of text"""
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _account_field(account, name):
    """A custom field of the account, None when it has none"""
    for entry in account.custom_fields or []:
        if entry.name == name:
            return entry.value or None
    return None


def _native(host):
    """Whether the host is managed in the Syncer itself (CMDB mode), not imported"""
    return host.source_account_id == CMDB_SOURCE_ACCOUNT_ID or \
        (host.source_account_name == CMDB_SOURCE_ACCOUNT_NAME and not host.source_account_id)


def template_contributions(host):
    """
    What every template of the host adds, merged the way the export does:
    per template its labels, each with the value it gives the host or
    the reason it gives nothing.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host_templates import template_labels
    from application.modules.plugin import Plugin
    plugin = Plugin()
    # pylint: disable=protected-access
    attributes = plugin._seed_attributes(host)
    own = set(attributes)
    result = []
    for template in plugin.host_templates(host):
        before = dict(attributes)
        plugin._apply_template_attributes(host, attributes, [template])
        rows = []
        for key, value in sorted(template_labels(template).items()):
            if key not in before:
                rows.append((key, _text(attributes.get(key, value)), 'adds'))
            elif attributes.get(key) != before[key]:
                rows.append((key, f"{_text(before[key])} \u2192 {_text(attributes[key])}",
                             'merges'))
            else:
                rows.append((key, _text(value), 'own' if key in own else 'earlier'))
        result.append({'name': template.hostname, 'id': str(template.id), 'rows': rows})
    return result


def host_origin(host):
    """
    Where the host comes from: the importing account, the name the source
    delivered when the hostname rewrite of the account renamed it, the
    templates the account gives every host it imports and the import times.
    """
    native = _native(host)
    contributions = template_contributions(host)
    account = Account.objects(name=host.source_account_name).first() \
        if host.source_account_name and not native else None
    rewrite = _account_field(account, 'rewrite_hostname') if account else None
    template_names = [tpl.hostname for tpl in host.cmdb_templates or []
                      if isinstance(tpl, Host)]
    auto_templates = []
    if account:
        auto_templates = [tpl.hostname for tpl in account.auto_apply_templates or []
                          if isinstance(tpl, Host) and tpl.hostname in template_names]
    return {
        'account': None if native else host.source_account_name,
        'native': native,
        'account_type': account.type if account else None,
        'account_missing': bool(host.source_account_name and not account),
        'import_name': host.import_name,
        'rewrite': rewrite,
        'templates': template_names,
        'contributions': contributions,
        'template_adds': sum(1 for tpl in contributions for row in tpl['rows']
                             if row[2] in ('adds', 'merges')),
        'auto_templates': auto_templates,
        'shadow_account': host.shadow_account_name,
        'create_time': host.create_time,
        'last_seen': host.last_import_seen,
        'last_sync': host.last_import_sync,
        'lifecycle': host.lifecycle_state,
    }


def _attributes_before_rewrite(db_host):
    """
    The attributes the rewrites of a module start from: those of the host
    and its templates and the custom attributes. Account secrets in custom
    attribute outcomes come out as a placeholder.
    """
    # pylint: disable=import-outside-toplevel
    from application.helpers.get_account import mask_account_secrets
    from application.modules.plugin import Plugin
    with mask_account_secrets():
        return Plugin().get_attributes(db_host, False)['all']


def _changes(group, outcome, before):
    """
    What one rule changes, as (what, value) rows: a rewrite sets or
    removes attributes, a filter drops the host or keeps attributes, any
    other rule sets its outcomes. A rewrite to the value an attribute
    already has in ``before`` changes nothing and is left out.
    """
    if not isinstance(outcome, dict):
        items = outcome if isinstance(outcome, list) else [outcome]
        return [('', _text(item)) for item in items]
    rows = []
    for key, value in outcome.items():
        name = key[4:]
        if group == 'rewrite' and key.startswith('del_'):
            if f'add_{name}' not in outcome or outcome[f'add_{name}'] != before.get(name):
                rows.append((name, 'removed'))
        elif group == 'rewrite' and key.startswith('add_'):
            old = before.get(name)
            if old is None:
                rows.append((name, _text(value)))
            elif old != value:
                rows.append((name, f"{_text(old)} \u2192 {_text(value)}"))
        elif group == 'filter' and key == 'ignore_host':
            rows.append(('', 'Host is not exported'))
        elif group == 'filter':
            rows.append((key, f"kept: {_text(value)}"))
        else:
            rows.append((key, _text(value)))
    return rows


def _effective_rules(group, rules, attributes):
    """
    The rules of one group that hit and change something, each with its
    edit link and its changes. The changes of a rewrite are applied to
    ``attributes``, so the next rewrite is compared with them.
    """
    effective = []
    for rule in rules:
        if not (rule.get('hit') and rule.get('outcome')):
            continue
        changes = _changes(group, rule['outcome'], attributes)
        if group == 'rewrite' and isinstance(rule['outcome'], dict):
            for key, value in rule['outcome'].items():
                if key.startswith('del_'):
                    attributes.pop(key[4:], None)
            for key, value in rule['outcome'].items():
                if key.startswith('add_'):
                    attributes[key[4:]] = value
        if changes:
            effective.append({'name': rule['name'], 'url': rule['rule_url'],
                              'changes': changes})
    return effective


def _ordered_groups(rule_groups):
    """The rule groups of a debug run in the order the export runs them"""
    known = [key for key, _ in _STEPS if key in rule_groups]
    labels = dict(_STEPS)
    return [(key, labels.get(key, key), rule_groups[key])
            for key in known + [key for key in rule_groups if key not in labels]]


# Checkmk outcomes by the end they belong to; the others go to Settings
_CMK_FOLDER = ('move_folder', 'create_folder', 'extra_folder_options',
               'create_folder_extra_folder_options', 'dont_move')
_CMK_LABELS = ('label_prefix', 'only_update_prefixed_labels', 'dont_update_prefixed_labels')
_CMK_ATTRIBUTES = ('custom_attributes', 'attributes', 'parents', 'remove_attributes',
                   'remove_if_attributes')


# What the groups of a module after the export rules produce
_GROUP_RESULTS = {
    'Setup Rules': 'Checkmk Rules',
    'Setup Rules per Template': 'Checkmk Rules per Template',
    'Downtime Rules': 'Downtimes',
    'Service Label Rules': 'Service Labels',
}


def _rows(data, source=None):
    """A dict as sorted (key, text, rule) rows, the rule from ``source``"""
    source = source or {}
    return [(key, _text(value), source.get(key, '')) for key, value in sorted((data or {}).items())]


def _outcome_sources(steps):
    """Which export rule set an outcome: outcome key -> rule name, the last one wins"""
    source = {}
    for step in steps:
        if step['group'] == 'actions':
            for rule in step['rules']:
                for what, _value in rule['changes']:
                    source[what] = rule['name']
    return source


def _checkmk_ends(actions, attributes, source):
    """
    Where the Checkmk export puts the host: its folder, its labels and
    attributes, built like the export builds them, and the other outcomes.
    Every outcome of an export rule shows up in one of them.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.plugins.checkmk.syncer import SyncCMK2, export_labels
    folder = actions.get('move_folder') or '/'
    folder_rows = [('folder', folder, source.get('move_folder', ''))] + _rows(
        {key: actions[key] for key in _CMK_FOLDER[1:] if key in actions}, source)
    folder_rows += [(key, _text(value), '') for key, value in actions.items() if 'Pool' in key]
    labels = export_labels(actions.get('label_prefix') or '', attributes)
    labels['cmdb_syncer'] = 'the export account'
    label_rows = _rows({key: actions[key] for key in _CMK_LABELS if key in actions}, source) \
        + _rows(labels)
    added, removed = SyncCMK2.handle_attributes(actions, attributes)
    custom = actions.get('custom_attributes') or {}
    attribute_source = {
        name: source.get('custom_attributes' if name in custom else 'attributes', '')
        for name in added}
    attribute_rows = _rows(added, attribute_source) + [
        (name, 'removed', source.get('remove_attributes', '')) for name in removed]
    other = {key: value for key, value in actions.items()
             if key not in _CMK_FOLDER + _CMK_LABELS + _CMK_ATTRIBUTES and 'Pool' not in key}
    return [
        {'key': 'labels', 'title': 'Labels', 'summary': f'{len(labels)} labels',
         'rows': label_rows,
         'after': ['filter', 'actions'] if any(key in actions for key in _CMK_LABELS)
                  else ['filter']},
        {'key': 'folder', 'title': 'Folder', 'summary': folder, 'rows': folder_rows},
        {'key': 'attributes', 'title': 'Attributes',
         'summary': f'{len(added)} set' + (f', {len(removed)} removed' if removed else ''),
         'rows': attribute_rows},
    ] + ([{'key': 'settings', 'title': 'Settings', 'summary': f'{len(other)} set',
           'rows': _rows(other, source)}] if other else [])


def _module_ends(mode, output, steps):
    """
    The ends of the way: what the module sends for the host, and one end
    for every group of the module after the export rules that changes
    something (Setup Rules, Downtime Rules, ...)
    """
    actions = output.get('Outcomes') or {}
    attributes = {'all': output.get('Full Attribute List') or {},
                  'filtered': output.get('Filtered') or {}}
    source = _outcome_sources(steps)
    # An end hangs below the step it comes from, the export rules by default
    if mode == 'checkmk_host':
        ends = _checkmk_ends(actions, attributes, source)
    else:
        sent = attributes['filtered'] or attributes['all']
        ends = [
            {'key': 'attributes', 'title': 'Attributes', 'summary': f'{len(sent)} attributes',
             'rows': _rows(sent), 'after': ['filter']},
            {'key': 'outcomes', 'title': 'Outcomes', 'summary': f'{len(actions)} set',
             'rows': _rows(actions, source)},
        ]
    labels = dict(_STEPS)
    for index, step in enumerate(steps):
        if step['group'] not in labels and step['rules']:
            ends.append({'key': f'group{index}', 'after': [step['group']],
                         'title': _GROUP_RESULTS.get(step['group'], step['label']),
                         'summary': f"{step['changes']} from {len(step['rules'])} rules",
                         'rows': [(what, value, rule['name']) for rule in step['rules']
                                  for what, value in rule['changes']]})
    for end in ends:
        end.setdefault('after', ['actions'])
    return ends


def module_flow(hostname, mode, ansible_project=None):
    """
    The way of the host through ``mode``: every rule group in export
    order with the rules that hit and change something, each with its edit
    link and what it changes. A group without such a rule has none.
    Rule outcomes are rendered with account secrets masked.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.views.host import get_debug, _link_rules, _rule_base_urls
    output, rule_groups = get_debug(hostname, mode, ansible_project=ansible_project)
    if 'Error' in output:
        return {'error': output['Error']}
    rule_groups = _link_rules(rule_groups, _rule_base_urls(mode))
    attributes = _attributes_before_rewrite(Host.objects.get(hostname=hostname))
    filtered = 'Info: Host disabled by Filter' in output
    steps = []
    for key, label, data in _ordered_groups(rule_groups):
        rules = _effective_rules(key, data['rules'], attributes)
        steps.append({
            'group': key, 'label': label, 'rules': rules,
            'changes': sum(len(rule['changes']) for rule in rules),
            'drops': key == 'filter' and filtered,
            # The export rules do not run for a host the filter drops
            'skipped': filtered and key not in _BEFORE_FILTER,
        })
    return {'steps': steps, 'filtered': filtered,
            'ends': [] if filtered else _module_ends(mode, output, steps)}
