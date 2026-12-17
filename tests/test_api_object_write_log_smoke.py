"""
A failed write to the objects API lands in the Syncer log with the API
user and the reason. A successful one only in the log of the host, which
names the API user.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import base64
from application.models.account import Account
from application.models.host import Host
from application.modules.log.models import LogEntry

Account(name='src-a', type='custom', enabled=True).save()
api_user = User(email='writer@example.com', name='writer', api_roles=['objects'])
api_user.set_password('smoke-password')
api_user.save()
auth = {'Authorization': 'Basic '
        + base64.b64encode(b'writer:smoke-password').decode()}


def api_entries():
    return [entry for entry in LogEntry.objects(source='API')]


def detail(entry, name):
    return [d.message for d in entry.details if d.level == name]


# --- success: nothing in the Syncer log, the host log names the user
check('/api/v1/objects/srv01', 200, method='post', headers=auth,
      json={'account': 'src-a', 'labels': {'os': 'linux'}})
eq(api_entries(), [], 'Syncer log after a successful write')
host_log = Host.objects.get(hostname='srv01').log
eq(any('Created' in line and '(by writer)' in line for line in host_log), True,
   f'host log names the API user: {host_log}')

# --- unknown account: 400 with the reason in the Syncer log
check('/api/v1/objects/srv02', 400, method='post', headers=auth,
      json={'account': 'missing', 'labels': {'os': 'linux'}})
entries = api_entries()
eq(len(entries), 1, 'one entry for the failed write')
eq(detail(entries[0], 'error'), ['Account not found'], 'reason')
eq(detail(entries[0], 'user'), ['writer'], 'user')
eq(detail(entries[0], 'account'), ['missing'], 'account')

# --- bulk: a host that cannot be saved is skipped, the call answers 200
r = check('/api/v1/objects/bulk', 200, method='post', headers=auth,
          json={'account': 'src-a', 'objects': [
              {'hostname': ' ', 'labels': {}}, {'hostname': 'srv03', 'labels': {}}]})
entries = api_entries()
eq(len(entries), 2, f'an entry for the unsaved bulk host: {r.get_json()}')
eq([d for e in entries for d in detail(e, 'error') if d.startswith('Not saved')],
   [f"Not saved: {', '.join(r.get_json()['not-saved'])}"], 'unsaved host named')
print('WRITE_LOG_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class ApiObjectWriteLogTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_failed_writes_are_logged(self):
        """Failures in the Syncer log, success in the host log with the user"""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-1500:]}\n{result.stderr[-1500:]}")
        self.assertIn('WRITE_LOG_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
