"""
Smoke test: Checkmk Data Quality, Filtered Hosts in Checkmk, Hosts not in
Checkmk and Unreachable Hosts. Lists the hosts
the Checkmk filter leaves out that Checkmk still has, suggests the template
of hosts with similar names, writes the Checkmk folder to an attribute an
import keeps and assigns the picked template.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from application.models.account import Account
from application.models.host import Host
from application.modules.rule.models import FilterAction, FullCondition
from application.plugins.checkmk import cmk2, data_quality
from application.plugins.checkmk.models import CheckmkFilterRule


def make(name, templates=(), object_type='server'):
    host = Host(hostname=name, object_type=object_type,
                is_object=object_type == 'template')
    host.cmdb_templates = list(templates)
    host.save()
    return host


Account(name='cmk', type='cmkv2', enabled=True, address='https://cmk.example.com').save()
web = make('tpl_web', object_type='template')
db = make('tpl_db', object_type='template')
make('web-ber01', [web])
make('web-ber02', [web])
make('web-ham01', [db])
make('web-ham02', [db])
make('web-ber07')
make('web-ber08')
make('db-ber01')
CheckmkFilterRule(name='skip ber', condition_typ='all', enabled=True, sort_field=0,
    conditions=[FullCondition(match_type='host', hostname_match='in',
                              hostname_match_negate=False, hostname='web-ber0')],
    outcomes=[FilterAction(action='ignore_hosts')]).save()

# Checkmk itself is the only thing faked: these hosts are in its setup
cmk2.CMK2 = lambda _account: None
data_quality._fetch_checkmk_setup_hosts = lambda _cmk: {
    'WEB-BER07': {'folder': '/linux/ber', 'labels': {'os': 'linux'}},
    'web-ber01': {'folder': '/linux', 'labels': {}},
    'db-ber01': {'folder': '/', 'labels': {}},
}

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
base = '/admin/checkmk_dq_filtered_in_cmk/'
page = check(base + 'scan', 200, method='post',
             data={'account': 'cmk', 'csrf_token': csrf(base)}).get_data(as_text=True)
table = page.split('<tbody>')[1].split('</tbody>')[0]
listed = sorted(name for name in ('web-ber01', 'web-ber02', 'web-ber07', 'web-ber08',
                                  'db-ber01')
                if f'value="{name}"' in table)
eq(listed, ['web-ber01', 'web-ber07'],
   'filtered hosts Checkmk has, case of the name ignored')
row = page.split('value="web-ber07"')[1].split('</tr>')[0]
eq('<option value="tpl_web"\\n                                        selected' in row, True,
   'suggests the template of the hosts named web-ber#')

check(base + 'write_attribute', 302, method='post', data={
    'hosts': ['web-ber07'], 'folder:web-ber07': '/linux/ber',
    'attribute_name': 'folder', 'attribute_value': '{{ folder }}',
    'csrf_token': csrf(base)})
eq(Host.objects.get(hostname='web-ber07').inventory.get('cmk_dq__folder'), '/linux/ber',
   'the Checkmk folder is in the inventory')

check(base + 'assign_templates', 302, method='post', data={
    'hosts': ['web-ber07'], 'template:web-ber07': 'tpl_web', 'template:web-ber01': 'tpl_db',
    'csrf_token': csrf(base)})
eq([t.hostname for t in Host.objects.get(hostname='web-ber07').cmdb_templates], ['tpl_web'],
   'the picked template is assigned')
eq([t.hostname for t in Host.objects.get(hostname='web-ber01').cmdb_templates], ['tpl_web'],
   'a host not ticked keeps its templates')

check(base + 'assign_templates?all=1', 302, method='post', data={
    'hosts': ['web-ber08'], 'template_all': 'tpl_db', 'template:web-ber08': 'tpl_web',
    'template:db-ber01': '', 'csrf_token': csrf(base)})
eq([[t.hostname for t in Host.objects.get(hostname=name).cmdb_templates]
    for name in ('web-ber08', 'db-ber01')], [['tpl_db'], ['tpl_db']],
   'one template for every host of the list, ticked or not')

# Hosts not in Checkmk: the filtered ones only with the option
missing = '/admin/checkmk_dq_not_in_cmk/'
for option, expected in ((False, ['web-ham01', 'web-ham02']),
                         (True, ['web-ber02', 'web-ber08', 'web-ham01', 'web-ham02'])):
    data = {'account': 'cmk', 'csrf_token': csrf(missing)}
    if option:
        data['include_filtered'] = '1'
    table = check(missing + 'scan', 200, method='post', data=data) \
        .get_data(as_text=True).split('<tbody>')[1].split('</tbody>')[0]
    eq(sorted(name for name in ('web-ber01', 'web-ber02', 'web-ber07', 'web-ber08',
                                'web-ham01', 'web-ham02', 'db-ber01')
              if f'value="{name}"' in table),
       expected, f'hosts not in Checkmk, filtered ones included: {option}')
row = table.split('value="web-ham01"')[1].split('</tr>')[0]
eq('<option value="tpl_db"\\n                                        selected' in row, True,
   'a listed host gets the template of the other listed host with a similar name')

# Unreachable Hosts: DOWN or UNREACHABLE, filtered ones never, agent with the option
data_quality._fetch_monitored_hosts = lambda _cmk: {
    'web-ber01': {'state': 1, 'contact_groups': []},
    'WEB-HAM01': {'state': 1, 'contact_groups': []},
    'web-ham02': {'state': 0, 'contact_groups': []},
    'db-ber01': {'state': 2, 'contact_groups': []},
}
data_quality._fetch_checkmk_services = lambda _cmk: {
    'web-ham02': {'state': 2, 'output': 'timeout'},
}
down = '/admin/checkmk_dq_unreachable/'
for option, expected in ((False, ['db-ber01', 'web-ham01']),
                         (True, ['db-ber01', 'web-ham01', 'web-ham02'])):
    data = {'account': 'cmk', 'csrf_token': csrf(down)}
    if option:
        data['include_agent'] = '1'
    table = check(down + 'scan', 200, method='post', data=data) \
        .get_data(as_text=True).split('<tbody>')[1].split('</tbody>')[0]
    eq(sorted(name for name in ('web-ber01', 'web-ham01', 'web-ham02', 'db-ber01')
              if f'value="{name}"' in table),
       expected, f'unreachable hosts, Check_MK service included: {option}')
print('FILTERED_IN_CMK_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class FilteredInCheckmkTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_filtered_hosts_in_checkmk(self):
        """List, suggest, write the folder, assign the template"""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        self.assertIn('FILTERED_IN_CMK_OK', result.stdout)
