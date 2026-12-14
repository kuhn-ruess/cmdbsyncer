"""
Smoke test: Data Quality, the tab Templates gives a template to the
pasted hosts or removes it from them, after a preview that changes nothing.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
import json
from datetime import datetime
from application.models.host import Host

def make(name, object_type='server', templates=(), archived=False):
    host = Host(hostname=name, object_type=object_type,
                is_object=object_type == 'template')
    host.cmdb_templates = list(templates)
    if archived:
        host.deleted_at = datetime.utcnow()
    host.save()
    return host

tpl_a = make('tpl_a', 'template')
tpl_b = make('tpl_b', 'template')
make('srv01', templates=[tpl_a, tpl_b])
make('srv02', templates=[tpl_b])
make('srv03')
make('srv04', templates=[tpl_b], archived=True)

def names(hostname):
    return [t.hostname for t in Host.objects.get(hostname=hostname).cmdb_templates]

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
if 'data_quality/host_templates' not in check('/admin/data_quality/', 200).get_data(as_text=True):
    fail('link on the dashboard missing')
url = '/admin/data_quality/host_templates'
# Copied from a chat: a zero-width space, a no-break space and a word
# joiner stick to the names
pasted = 'srv01\\u200b , srv02\\xa0\\nsrv03\\u2060 srv04 srv99'

# Remove: the preview lists the hosts and changes nothing.
form = {'hostnames': pasted, 'template_id': str(tpl_b.id), 'mode': 'remove'}
page = check(url, 200, method='post', data={**form, 'csrf_token': csrf(url)}
             ).get_data(as_text=True)
if 'Remove templates from 2 host(s)' not in page:
    fail('remove preview wrong')
eq(names('srv01'), ['tpl_a', 'tpl_b'], 'srv01 after preview')
check(url, 302, method='post', data={**form, 'apply': '1', 'csrf_token': csrf(url)})
eq(names('srv01'), ['tpl_a'], 'srv01 after remove')
eq(names('srv02'), [], 'srv02 after remove')
eq(names('srv04'), ['tpl_b'], 'archived srv04 after remove')

# Assign: only hosts without it get the template.
form = {'hostnames': pasted, 'template_id': str(tpl_a.id), 'mode': 'assign'}
page = check(url, 200, method='post', data={**form, 'csrf_token': csrf(url)}
             ).get_data(as_text=True)
if 'Assign templates to 2 host(s)' not in page:
    fail('assign preview wrong')
check(url, 302, method='post', data={**form, 'apply': '1', 'csrf_token': csrf(url)})
eq(names('srv01'), ['tpl_a'], 'srv01 after assign')
eq(names('srv02'), ['tpl_a'], 'srv02 after assign')
eq(names('srv03'), ['tpl_a'], 'srv03 after assign')
eq(names('srv04'), ['tpl_b'], 'archived srv04 after assign')

# Hosts without templates: listed, and the ticked ones get every ticked template
make('srv05')
make('srv06')
page = check(url + '?untemplated=1', 200).get_data(as_text=True)
eq(('value="srv05"' in page, 'value="srv01"' in page), (True, False),
   'only hosts without templates listed')
check(url, 302, method='post', data={
    'csrf_token': csrf(url), 'untemplated': '1', 'hostname': ['srv05'],
    'template_id': [str(tpl_a.id), str(tpl_b.id)]})
eq((names('srv05'), names('srv06')), (['tpl_a', 'tpl_b'], []), 'templates for ticked hosts')

# Hosts without templates: the hosts of hidden accounts are left out
make('srv20').update(set__source_account_name='acc_a')
make('srv21').update(set__source_account_name='acc_b', set__labels={'os': 'linux'})
page = check(url + '?untemplated=1&hide_account=acc_a&hide_account=',
             200).get_data(as_text=True)
eq(('value="srv20"' in page, 'value="srv21"' in page, 'value="srv06"' in page),
   (False, True, False), 'hosts of hidden accounts left out')
eq('[&#34;os&#34;, &#34;linux&#34;]' in page.split('data-name="srv21"')[1].split('</tr>')[0],
   True, 'the row of a host without templates carries its labels')

# Filtered Hosts: the hosts the Filter rules of a module leave out
from application.modules.rule.models import FullCondition, FilterAction
from application.plugins.checkmk.models import CheckmkFilterRule
CheckmkFilterRule(name='skip srv21', condition_typ='all', enabled=True, sort_field=0,
    conditions=[FullCondition(match_type='host', hostname_match='equal',
                              hostname_match_negate=False, hostname='srv21')],
    outcomes=[FilterAction(action='ignore_hosts')]).save()
page = check('/admin/data_quality/filtered?module=Checkmk', 200).get_data(as_text=True)
eq(('>srv21</a>' in page, '>srv20</a>' in page), (True, False),
   'only the host the Checkmk filter drops is listed')
row = page.split('data-name="srv21"')[1].split('</tr>')[0]
eq('[&#34;SOURCE_ACCOUNT&#34;, &#34;acc_b&#34;]' in row, True,
   'the row carries the attributes the filter saw')
filtered = '/admin/data_quality/filtered'
check(filtered, 302, method='post', data={
    'csrf_token': csrf(filtered + '?module=Checkmk'), 'module': 'Checkmk',
    'hostname': ['srv21']})
eq((bool(Host.objects.get(hostname='srv21').deleted_at),
    bool(Host.objects.get(hostname='srv20').deleted_at)),
   (True, False), 'the ticked filtered host goes to the Archive')

# Pasted CSV: only the hostname column counts, names lowercased like the import
app.config['LOWERCASE_HOSTNAMES'] = True
make('srv07')
make('srv08')
csv_paste = 'hostname;area;contact\\nSRV07;srv08,area-b;ops\\nSrv06;area-a;db'
check(url, 302, method='post', data={
    'hostnames': csv_paste, 'template_id': str(tpl_b.id), 'mode': 'assign',
    'apply': '1', 'csrf_token': csrf(url)})
eq((names('srv06'), names('srv07'), names('srv08')), (['tpl_b'], ['tpl_b'], []),
   'templates from pasted CSV')

# Templates by column value, as in the host import: a host gets the
# templates of its values ahead of the picked ones, several at once
tpl_c = make('tpl_c', 'template')
for name in ('srv10', 'srv11', 'srv12'):
    make(name)
csv_paste = 'hostname;area\\nsrv10;area-a,area-b\\nsrv11;area-a\\nsrv12;other'
# Pasted CSV without a template yet: the page offers its columns
page = check(url, 200, method='post', data={
    'hostnames': csv_paste, 'mode': 'assign', 'csrf_token': csrf(url)}).get_data(as_text=True)
if 'value="area"' not in page:
    fail('columns of pasted CSV not offered')
form = {'hostnames': csv_paste, 'mode': 'assign',
        'template_id': [str(tpl_a.id), str(tpl_c.id)],
        'template_column': 'area', 'template_split': '1',
        'template_map': json.dumps({'area-a': str(tpl_b.id), 'area-b': str(tpl_c.id)})}
page = check(url, 200, method='post', data={**form, 'csrf_token': csrf(url)}
             ).get_data(as_text=True)
if 'Assign templates to 3 host(s)' not in page or 'value="area"' not in page:
    fail('column preview wrong')
check(url, 302, method='post', data={**form, 'apply': '1', 'csrf_token': csrf(url)})
eq((names('srv10'), names('srv11'), names('srv12')),
   (['tpl_b', 'tpl_c', 'tpl_a'], ['tpl_b', 'tpl_a', 'tpl_c'], ['tpl_a', 'tpl_c']),
   'templates by column value ahead of the picked ones')
print('HOST_TEMPLATES_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class DataQualityHostTemplatesTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_assign_and_remove_by_host_list(self):
        """Paste hosts, preview, then assign and remove a template."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('HOST_TEMPLATES_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
