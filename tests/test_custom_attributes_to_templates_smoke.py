"""
Templates from Custom Attributes: the rules setting an attribute become
CMDB templates with the rule's conditions, the matching hosts get them
and the rules are disabled. Afterwards a host gets and loses such a
template on save, following its labels; one assigned by hand stays.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
from application.models import host_templates
from application.models.host import Host
# The host assignment runs in a thread, here right away to check its result
host_templates.start_condition_sync = host_templates.run_condition_sync
from application.modules.custom_attributes.models import CustomAttributeRule
from application.modules.rule.models import CustomAttribute, FullCondition

def site_rule(name, site, **outcomes):
    rule = CustomAttributeRule(
        name=name, enabled=True, condition_typ='all',
        conditions=[FullCondition(match_type='tag', tag_match='equal', tag='site',
                                  tag_match_negate=False, value_match='equal',
                                  value=site, value_match_negate=False)],
        outcomes=[CustomAttribute(attribute_name=key, attribute_value=value)
                  for key, value in outcomes.items()])
    rule.save()
    return rule

rule_a = site_rule('group dc1', 'dc1', group='Group A', team='ops')
rule_b = site_rule('group dc2', 'dc2', group='Group B')
rule_c = site_rule('group dc6', 'dc6', group='Group B')
rule_d = site_rule('group dc7', 'dc7', group='Group B')
# Written without the negate flags, like a rule from the API
rule_e = CustomAttributeRule(
    name='group dc9', enabled=True, condition_typ='all',
    conditions=[FullCondition(match_type='tag', tag_match='equal', tag='site',
                              value_match='equal', value='dc9')],
    outcomes=[CustomAttribute(attribute_name='group', attribute_value='Group E')])
rule_e.save()
for name, site in (('srv01', 'dc1'), ('srv02', 'dc2'), ('srv03', 'dc3'),
                   ('srv05', 'dc6'), ('srv06', 'dc7'), ('srv07', 'dc9')):
    Host(hostname=name, labels={'site': site}).save()

def templates(hostname):
    return sorted(t.hostname for t in Host.objects.get(hostname=hostname).cmdb_templates)

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
url = '/admin/customattributerule/to_templates'
page = check(url + '?attribute=group', 200).get_data(as_text=True)
if 'group dc1' not in page or 'group dc2' not in page:
    fail('rules setting the attribute not listed')

check(url, 302, method='post', data={
    'csrf_token': csrf(url + '?attribute=group'), 'attribute': 'group',
    'rule': [str(rule_a.id), str(rule_b.id), str(rule_c.id)],
    f'name_{rule_a.id}': 'tpl_group_a', f'attributes_{rule_a.id}': 'group: Group A\\nteam: ops',
    f'name_{rule_b.id}': 'tpl_group_b', f'attributes_{rule_b.id}': 'group: Group B',
    f'name_{rule_c.id}': 'tpl_group_b', f'attributes_{rule_c.id}': 'group: Group B',
})
eq(Host.objects.get(hostname='tpl_group_a').labels, {'group': 'Group A', 'team': 'ops'},
   'attributes of the template')
eq((templates('srv01'), templates('srv02'), templates('srv03')),
   (['tpl_group_a'], ['tpl_group_b'], []), 'hosts matching the conditions')
eq((templates('srv05'), templates('srv06')), (['tpl_group_b'], []),
   'rules of the same name make one template')
# A conflict comes back with the input, nothing is created; accepted,
# the rule joins the template and the template keeps its attributes
data = {'csrf_token': csrf(url + '?attribute=group'), 'attribute': 'group',
        'rule': [str(rule_e.id)],
        f'name_{rule_e.id}': 'tpl_group_b', f'attributes_{rule_e.id}': 'group: typed by hand'}
page = check(url, 200, method='post', data=data).get_data(as_text=True)
eq(('typed by hand' in page, 'exists with the attributes group: Group B' in page,
    CustomAttributeRule.objects.get(id=rule_e.id).enabled), (True, True, True),
   'conflict shown with the input')
check(url, 302, method='post', data={**data, 'accept': [str(rule_e.id)]})
eq((templates('srv07'), Host.objects.get(hostname='tpl_group_b').labels),
   (['tpl_group_b'], {'group': 'Group B'}), 'accepted conflict')
# A later run adds the conditions of the rule to the existing template
check(url, 302, method='post', data={
    'csrf_token': csrf(url + '?attribute=group'), 'attribute': 'group',
    'rule': [str(rule_d.id)],
    f'name_{rule_d.id}': 'tpl_group_b', f'attributes_{rule_d.id}': 'group: Group B'})
eq((templates('srv02'), templates('srv05'), templates('srv06')),
   (['tpl_group_b'], ['tpl_group_b'], ['tpl_group_b']), 'conditions added to the template')
eq([r.enabled for r in CustomAttributeRule.objects.order_by('name')], [False] * 5,
   'rules disabled')
host = Host.objects.get(hostname='srv05')
host.labels = {'site': 'dc8'}
host.save()
eq(templates('srv05'), [], 'host matching no block loses the template')

# The assignment follows the labels on every save
host = Host.objects.get(hostname='srv01')
host.labels = {'site': 'dc2'}
host.save()
eq(templates('srv01'), ['tpl_group_b'], 'moved host gets the other template')
# A template assigned by hand stays where its conditions do not match
host = Host.objects.get(hostname='srv03')
host.cmdb_templates = [Host.objects.get(hostname='tpl_group_a')]
host.save()
host.labels = {'site': 'dc4'}
host.save()
tpl_a = Host.objects.get(hostname='tpl_group_a')
tpl_a.save()
from application.models.host_templates import sync_condition_template
sync_condition_template(tpl_a)
eq(templates('srv03'), ['tpl_group_a'], 'hand assignment kept')
Host(hostname='srv04', labels={'site': 'dc1'}).save()
eq(templates('srv04'), ['tpl_group_a'], 'new host gets the template')

# A template created in the form with a condition goes to the hosts at once
with app.test_request_context():
    from flask import url_for
    form_url = url_for('Objects Templates.create_view')
check(form_url, 302, method='post', data={
    'csrf_token': csrf(form_url), 'hostname': 'tpl_dc3',
    'cmdb_fields-0-field_name': 'group', 'cmdb_fields-0-field_value': 'Group C',
    **{f'cmdb_condition_blocks-{index}-{name}': value
       for index, site in enumerate(('dc3', 'dc8'))
       for name, value in (('condition_typ', 'all'),
                           ('conditions-0-match_type', 'tag'),
                           ('conditions-0-tag_match', 'equal'),
                           ('conditions-0-tag', 'site'),
                           ('conditions-0-value_match', 'equal'),
                           ('conditions-0-value', site),
                           ('conditions-0-hostname_match', 'equal'))}})
eq(templates('srv05'), ['tpl_dc3'], 'template from the form assigned by its or block')
host = Host.objects.get(hostname='srv03')
host.labels = {'site': 'dc3'}
host.save()
eq(templates('srv03'), ['tpl_dc3', 'tpl_group_a'], 'template from the form assigned by its condition')

# Conditions stored on the template itself open as the first block
import re
legacy = Host(hostname='tpl_legacy', object_type='template', is_object=True,
              cmdb_condition_typ='any',
              cmdb_conditions=[FullCondition(match_type='tag', tag_match='equal', tag='site',
                                             value_match='equal', value='dc1')])
legacy.save()
with app.test_request_context():
    edit_url = url_for('Objects Templates.edit_view', id=str(legacy.id))
page = check(edit_url, 200).get_data(as_text=True)
fields = dict(re.findall(r'name="(cmdb_condition_blocks-0-[^"]+)"[^>]*value="([^"]*)"', page))
eq(fields.get('cmdb_condition_blocks-0-conditions-0-value'), 'dc1', 'old condition as first block')
eq('<option selected value="any">' in page, True, 'old condition type kept')
print('TO_TEMPLATES_OK')
'''


# The former CMDB Match Rule of a template becomes a condition
MIGRATION_SNIPPET = '''
from application.models.host import Host
from application.models.host_templates import migrate_cmdb_match
from application.modules.rule.models import FullCondition

tpl = Host(hostname='tpl_linux', object_type='template', cmdb_match='os:linux')
tpl.save()
both = Host(hostname='tpl_both', object_type='template', cmdb_match='os:linux',
            cmdb_condition_typ='all',
            cmdb_conditions=[FullCondition(match_type='tag', tag_match='equal', tag='site',
                                           value_match='equal', value='dc1')])
both.save()
for name, os_name, templates in (('srv01', 'linux', [tpl]), ('srv02', 'windows', [tpl]),
                                 ('srv03', 'linux', [])):
    Host(hostname=name, labels={'os': os_name}, cmdb_templates=templates).save()

report = migrate_cmdb_match()
eq(sorted(report), [('tpl_both', "has conditions, pattern 'os:linux' dropped"),
                    ('tpl_linux', "'os:linux' converted, given to 1 host(s)")], 'report')
tpl = Host.objects.get(hostname='tpl_linux')
eq((tpl.cmdb_match, tpl.cmdb_condition_typ,
    [(c.tag, c.value) for c in tpl.cmdb_conditions]),
   (None, 'all', [('os', 'linux')]), 'pattern turned into a condition')
eq(Host.objects.get(hostname='tpl_both').cmdb_conditions[0].tag, 'site',
   'existing conditions kept')
eq(sorted(Host.objects(cmdb_templates=tpl.id).scalar('hostname')), ['srv01', 'srv02', 'srv03'],
   'hosts carrying the converted template, srv02 by hand')
host = Host.objects.get(hostname='srv02')
host.labels = {'os': 'bsd'}
host.save()
host = Host.objects.get(hostname='srv03')
host.labels = {'os': 'bsd'}
host.save()
eq(sorted(Host.objects(cmdb_templates=tpl.id).scalar('hostname')), ['srv01', 'srv02'],
   'only the assignment of the condition comes off')
eq(migrate_cmdb_match(), [], 'second run')
print('MIGRATION_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class CustomAttributesToTemplatesTests(unittest.TestCase):
    """Runs SNIPPET against the booted app in CMDB mode."""

    def test_to_templates(self):
        """Templates from rules, host assignment and re-assignment on save."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2500:]}\n{result.stderr[-2500:]}")
        self.assertIn('TO_TEMPLATES_OK', result.stdout)

    def test_cmdb_match_migration(self):
        """A CMDB Match pattern becomes a condition, hand assignments stay."""
        result = run_against_app(MIGRATION_SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2500:]}\n{result.stderr[-2500:]}")
        self.assertIn('MIGRATION_OK', result.stdout)
