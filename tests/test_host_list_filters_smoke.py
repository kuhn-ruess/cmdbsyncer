"""
Smoke test: host list filters Label missing, Project and No Autodelete,
and the bulk action that sets No Autodelete.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from datetime import datetime
from application.models.host import Host
from application.views.host import HostModelView

def template(name, archived=False):
    tpl = Host(hostname=name, object_type='template', is_object=True,
               labels={'site': 'site7'})
    if archived:
        tpl.deleted_at = datetime.utcnow()
    tpl.save()
    return tpl

live, gone = template('tpl-site'), template('tpl-old', archived=True)
hosts = {
    'own': {'labels': {'site': 'site1'}, 'project': 'p1'},
    'from-template': {'templates': [live]},
    'archived-template': {'templates': [gone]},
    'empty': {'labels': {'site': ''}},
    'none': {},
}
for name, data in hosts.items():
    host = Host(hostname=name, labels=data.get('labels', {}),
                project=data.get('project'))
    host.cmdb_templates = data.get('templates', [])
    host.save()

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
index = {}
for i, flt in enumerate(HostModelView.column_filters):
    index.setdefault(flt.name, i)

def listed(query):
    page = check(f'/admin/host/?{query}', 200).get_data(as_text=True)
    return sorted(name for name in hosts
                  if f'value="{Host.objects.get(hostname=name).id}"' in page)

eq(listed(f"flt0_{index['Label missing']}=site"),
   ['archived-template', 'empty', 'none'], 'label missing, a live template fills it')
eq((listed(f"flt0_{index['Project']}=p1"), len(listed(f"flt0_{index['Project']}=-"))),
   (['own'], 4), 'project and no project')

client.post('/admin/host/action/', data={
    'action': 'autodelete_protect', 'csrf_token': csrf('/admin/host/'),
    'rowid': [str(Host.objects.get(hostname=name).id) for name in ('own', 'empty')]})
eq(listed(f"flt0_{index['No Autodelete']}=yes"), ['empty', 'own'],
   'No Autodelete set by the action and filtered')
# The negated operations: the hosts the plain one leaves out
def op(name, operation):
    return [i for i, flt in enumerate(HostModelView.column_filters)
            if flt.name == name and flt.operation() == operation][0]

Host.objects(hostname='none').update(set__lifecycle_state='planned')
tpl_not = op('CMDB Template', 'not contains')
# (Key:Value uses $convert, which mongomock lacks: not testable here)
name_not = op('Hostname', 'not regex')
eq(listed(f"flt0_{tpl_not}=tpl-"), ['empty', 'none', 'own'], 'no template named tpl-')
eq(listed(f"flt0_{op('Lifecycle State', 'is not')}=active"), ['none'],
   'not active: hosts without a state count as active')
eq(listed(f"flt0_{tpl_not}=tpl-site&flt1_{name_not}=^(own|none)$"),
   ['archived-template', 'empty'], 'two negations at once')
print('HOST_LIST_FILTERS_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class HostListFilterTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_host_list_filters(self):
        """Label missing, Project, No Autodelete"""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('HOST_LIST_FILTERS_OK', result.stdout)
