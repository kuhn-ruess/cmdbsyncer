"""
Smoke test: the Flow of a host names the source name a hostname rewrite
replaced at import, and lists only the rules that change something.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from application.helpers.import_hostnames import get_import_hosts
from application.models.host import Host
from application.modules.rule.models import (
    AttributeRewriteAction, FilterAction, FullCondition)
from application.plugins.checkmk.models import (
    CheckmkFilterRule, CheckmkRewriteAttributeRule, CheckmkRule, CheckmkRuleOutcome,
    CheckmkFilterRule as _Filter)

# The import keeps the source name only when the rewrite renamed the host
renamed = {'rewrite_hostname': '{{HOSTNAME}}.example.com'}
for config, source in ((renamed, 'srv01'), ({}, 'srv02')):
    for _name, host in get_import_hosts(source, config, {}):
        host.update_host({'os': 'Windows', 'site': 'site7'})
        host.save()
eq((Host.objects.get(hostname='srv01.example.com').import_name,
    Host.objects.get(hostname='srv02').import_name),
   ('srv01', None), 'source name kept only for a rename')

def rewrite(name, attribute, value, sort):
    CheckmkRewriteAttributeRule(
        name=name, condition_typ='anyway', enabled=True, sort_field=sort,
        outcomes=[AttributeRewriteAction(old_attribute_name=attribute, overwrite_name='',
                                         overwrite_value='string', new_value=value)]).save()

rewrite('os to linux', 'os', 'linux', 1)
rewrite('site unchanged', 'site', 'site7', 2)
CheckmkFilterRule(name='drop srv02', condition_typ='all', enabled=True, sort_field=0,
    conditions=[FullCondition(match_type='host', hostname_match='equal',
                              hostname_match_negate=False, hostname='srv02')],
    outcomes=[FilterAction(action='ignore_hosts')]).save()

CheckmkRule(name='folder and alias', enabled=True, condition_typ='anyway',
            outcomes=[CheckmkRuleOutcome(action='move_folder', action_param='linux'),
                      CheckmkRuleOutcome(action='custom_attribute',
                                         action_param='alias:web')]).save()
_Filter(name='os as label', condition_typ='anyway', enabled=True, sort_field=1,
        outcomes=[FilterAction(action='whitelist_attribute', attribute_name='os')]).save()

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})

def flow(hostname):
    host = Host.objects.get(hostname=hostname)
    return check(f'/admin/host/flow?obj_id={host.id}&mode=checkmk_host', 200
                 ).get_data(as_text=True)

page = flow('srv01.example.com')
eq(('The source delivers <code>srv01</code>' in page, 'os to linux' in page,
    'Windows \\u2192 linux' in page, 'site unchanged' in page, 'not exported' in page),
   (True, True, True, False, False), 'renamed host: the rewrite that changes the os only')
# The way ends where the export puts the host: folder, labels, attributes
ends = {key: page.split(f'data-detail="end-{key}"')[1].split('</div>')[0]
        for key in ('folder', 'labels', 'attributes')}
eq(('<td class="value">/linux</td>' in ends['folder'],
    '<td class="key">os</td><td class="value">linux</td>' in ends['labels'],
    '<td class="key">alias</td><td class="value">web</td>' in ends['attributes']),
   (True, True, True), 'ends: folder, the whitelisted label after the rewrite, the attribute')
template = Host(hostname='tpl-base', object_type='template',
                labels={'team': 'ops', 'os': 'Solaris'})
template.save()
host = Host.objects.get(hostname='srv02')
host.cmdb_templates = [template]
host.source_account_name = 'cmdb'
host.save()
page = flow('srv02')
eq(('<td class="key">team</td><td class="value">ops</td>' in page,
    'not used, the host has its own value' in page, 'account no longer exists' in page),
   (True, True, False), 'template adds team, os stays the own one; native source')
eq(('The source delivers' in page, 'drop srv02' in page, 'not exported' in page),
   (False, True, True), 'filtered host: the filter rule and the end of the way')
print('HOST_FLOW_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class HostFlowTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_flow_shows_origin_and_effective_rules(self):
        """Import rename and the rules that change something."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('HOST_FLOW_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
