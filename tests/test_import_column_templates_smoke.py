"""
Smoke test: the host import gives every host the templates picked for the
values of a column, comma separated values apart.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
import json
from application.models.host import Host

def make(name, object_type='server'):
    host = Host(hostname=name, object_type=object_type,
                is_object=object_type == 'template')
    host.save()
    return host

tpl_a = make('tpl_area_a', 'template')
tpl_b = make('tpl_area_b', 'template')
tpl_default = make('tpl_default', 'template')
make('srv01')

def names(hostname):
    return sorted(t.hostname for t in Host.objects.get(hostname=hostname).cmdb_templates)

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
rows = [
    {'hostname': 'srv01', 'area': 'area-a', 'contact': 'ops'},
    {'hostname': 'srv02', 'area': 'area-a, area-b', 'contact': 'ops'},
    {'hostname': 'srv03', 'area': 'other', 'contact': 'ops'},
]
check('/admin/host/csv_import_run', 302, method='post', data={
    'csrf_token': csrf('/admin/host/'), 'return_to': '/admin/host/',
    'csv_text': json.dumps(rows), 'import_format': 'json', 'has_header': '1',
    'hostname_column': 'hostname', 'account': 'cmdb', 'take_over': '1',
    'template_id': str(tpl_default.id),
    'template_column': 'area', 'template_split': '1',
    'template_map': json.dumps({'area-a': str(tpl_a.id), 'area-b': str(tpl_b.id)}),
})
eq(names('srv01'), ['tpl_area_a', 'tpl_default'], 'existing host')
eq(names('srv02'), ['tpl_area_a', 'tpl_area_b', 'tpl_default'], 'new host with two values')
eq(names('srv03'), ['tpl_default'], 'value without template')
print('COLUMN_TEMPLATES_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class ImportColumnTemplatesTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_templates_by_column_value(self):
        """Each value of the column brings its template."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('COLUMN_TEMPLATES_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
