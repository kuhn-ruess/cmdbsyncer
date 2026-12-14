"""
Where does a rule match: the hosts whose attributes meet the conditions
of one Filter or Rewrite rule, checked the way an export checks them.

A Filter rule sees the attributes after the rewrites of its module, a
Rewrite rule those before any rewrite. Only the conditions are checked:
the rule counts as matching even when it is disabled or a rule with Last
Match before it would stop the run.
"""
from bson import ObjectId
from flask import abort, request
from flask_admin.base import expose
from flask_admin.model.template import EndpointLinkRowAction

from application.models.host import Host

# More hosts than this are counted, not listed
MATCH_LIMIT = 1000

# Filter rule model -> its module in data_quality.filter_modules
_FILTER_MODULES = {
    'CheckmkFilterRule': 'Checkmk',
    'JiraCloudFilterRule': 'Jira Cloud',
}


def _filter_module(rule):
    """
    The module label of a Filter rule and the loader of its rules, None
    for both when the module is not known.
    """
    # pylint: disable=import-outside-toplevel
    from application.views.data_quality import filter_modules
    label = _FILTER_MODULES.get(type(rule).__name__)
    if type(rule).__name__ == 'AnsibleFilterRule':
        from application.plugins.ansible.models import DEFAULT_PROJECT_NAME
        project = getattr(rule, 'project', None)
        label = f"Ansible: {project.name if project else DEFAULT_PROJECT_NAME}"
    loader = filter_modules().get(label)
    return (label, loader) if loader else (None, None)


def rule_matches(rule, stage):
    """
    The live hosts and objects the user may see whose attributes match
    the conditions of ``rule``. ``stage`` is 'filter' or 'rewrite', the
    family of the rule. Returns a dict: 'hosts' (at most MATCH_LIMIT, each
    as (host, attribute pairs the rule saw)), 'total', 'checked',
    'module' (the module whose rewrites ran first, or None) and 'error'
    (set when the rule cannot match a host at all).
    """
    # pylint: disable=import-outside-toplevel
    from application.helpers.get_account import mask_account_secrets
    from application.modules.plugin import Plugin
    from application.modules.rule.filter import Filter
    from application.views.data_quality import attribute_pairs
    from application.views.host import _scope_hosts_to_user

    engine = Filter()
    engine.rules = type(rule).objects(pk=rule.pk)
    # pylint: disable-next=protected-access
    prepared = engine._iter_rule_docs()[1][0]
    result = {'hosts': [], 'total': 0, 'checked': 0, 'module': None, 'error': None}
    if prepared['list']:
        result['error'] = 'The rule renders its list, it never applies to a host.'
        return result

    plugin = Plugin()
    if stage == 'filter':
        result['module'], loader = _filter_module(rule)
        if loader:
            plugin.rewrite = loader()['rewrite']

    query = _scope_hosts_to_user(Host.objects(
        object_type__ne='template', deleted_at__exists=False)).exclude('cache')
    with mask_account_secrets():
        for host in query.order_by('hostname'):
            result['checked'] += 1
            attributes = plugin.get_attributes(host, False)['all']
            engine.attributes = attributes
            engine.hostname = host.hostname
            engine.db_host = host
            if engine.rule_hit(prepared, host.hostname)[0]:
                result['total'] += 1
                if len(result['hosts']) < MATCH_LIMIT:
                    result['hosts'].append((host, attribute_pairs(attributes)))
    return result


class RuleMatchesMixin:
    """
    A row icon on a rule list that opens the hosts the rule matches.
    The view sets ``match_stage`` to 'filter' or 'rewrite'.
    """
    # pylint: disable=too-few-public-methods
    match_stage = 'filter'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.column_extra_row_actions = [
            *(self.column_extra_row_actions or []),
            EndpointLinkRowAction('fa fa-crosshairs', '.matches',
                                  title='Where does this rule match?', id_arg='rule_id'),
        ]

    @expose('/matches')
    def matches(self):
        """The hosts the rule matches"""
        rule_id = request.args.get('rule_id', '').strip()
        rule = self.model.objects(pk=rule_id).first() if ObjectId.is_valid(rule_id) else None
        if not rule:
            abort(404)
        return self.render('admin/rule_matches.html', rule=rule,
                           result=rule_matches(rule, self.match_stage),
                           stage=self.match_stage, limit=MATCH_LIMIT,
                           list_url=self.get_url('.index_view'),
                           edit_url=self.get_url('.edit_view', id=str(rule.pk)))
