"""
Smoke test: the CSV import of the GUI writes every change of a host into
its log, a new host as created, and a second identical import nothing.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
import json
from application.models.host import Host

tpl = Host(hostname='tpl_linux', object_type='template', is_object=True)
tpl.save()
old = Host(hostname='srv01', object_type='server', labels={'os': 'linux', 'gone': 'x'},
           source_account_name='source', source_account_id='acc1')
old.save()

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
rows = [
    {'hostname': 'srv01', 'os': 'windows', 'env': 'prod',
     'lifecycle_state': 'decommissioned', 'folder': '/linux', 'inventory_rack': 'r1'},
    {'hostname': 'srv02', 'os': 'linux'},
]
form = {
    'csrf_token': csrf('/admin/host/'), 'return_to': '/admin/host/',
    'csv_text': json.dumps(rows), 'import_format': 'json', 'has_header': '1',
    'hostname_column': 'hostname', 'account': 'cmdb', 'take_over': '1',
    'template_id': str(tpl.id),
}
check('/admin/host/csv_import_run', 302, method='post', data=form)

def log_of(hostname):
    """The log lines of the host, without their time"""
    return [line.split(' ', 2)[-1] for line in Host.objects.get(hostname=hostname).log]

def has(lines, *parts):
    return any(all(part in line for part in parts) for line in lines)

srv01 = log_of('srv01')
by = '(by smoke@example.com)'
for parts in (('Label Change:', 'os to windows', 'env to prod', by),
              ('Lifecycle: active -> decommissioned', by),
              ('Folder: None -> /linux', by),
              ('Inventory Change:', 'rack to r1', by),
              ('Account: source -> ', by),
              ('Templates: +tpl_linux', by)):
    eq(has(srv01, *parts), True, f'srv01 log has {parts}: {srv01}')
eq(has(srv01, 'syncer_last_seen'), False, f'no import timestamps: {srv01}')

srv02 = log_of('srv02')
eq(has(srv02, 'Created (host, account '), True, f'srv02 created: {srv02}')
eq(has(srv02, 'Label Change:', 'os to linux'), True, f'srv02 labels: {srv02}')

form['csrf_token'] = csrf('/admin/host/')
check('/admin/host/csv_import_run', 302, method='post', data=form)
eq(log_of('srv01'), srv01, 'same import again writes nothing')
print('CHANGE_LOG_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class HostChangeLogTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_gui_import_writes_host_log(self):
        """Labels, lifecycle, folder, inventory, account and templates are logged."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        self.assertIn('CHANGE_LOG_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
