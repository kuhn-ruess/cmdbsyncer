"""
Smoke test: bulk Delete in the host list archives the ticked hosts and
shows one message for all of them, not one per host.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from application.models.host import Host

hosts = [Host(hostname=f'srv0{i}', source_account_name='import_a') for i in range(3)]
for host in hosts:
    host.save()
Host(hostname='srv09', source_account_name='import_a').save()

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
page = client.post('/admin/host/action/', follow_redirects=True, data={
    'action': 'delete', 'rowid': [str(host.id) for host in hosts],
    'url': '/admin/host/', 'csrf_token': csrf('/admin/host/')}).get_data(as_text=True)
eq((sorted(host.hostname for host in Host.objects(deleted_at__exists=True)),
    page.count('archived (soft-deleted)')),
   (['srv00', 'srv01', 'srv02'], 1), 'three hosts archived, one message')
print('BULK_DELETE_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class HostBulkDeleteTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_bulk_delete_one_message(self):
        """Archive three hosts at once, one message"""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('BULK_DELETE_OK', result.stdout)
