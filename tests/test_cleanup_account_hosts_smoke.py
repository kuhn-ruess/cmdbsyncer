"""
Data Quality Cleanup, Delete all hosts of an account: archives every host
an account imported, e.g. before a new source delivers them under other
names.

Runs against the real app like ``tests/test_web_requests_smoke.py``, see
``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.test_web_requests_smoke import LOGIN
from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


ARCHIVE = LOGIN + '''
from application.models.account import Account
from application.models.host import Host

old = Account(name='old', type='csv', address='', enabled=True)
old.save()
other = Account(name='other', type='csv', address='', enabled=True)
other.save()


def host(name, account, **fields):
    Host(hostname=name, source_account_id=str(account.id),
         source_account_name=account.name, **fields).save()


host('srv01', old)
host('srv02', old, is_object=True)
host('srv03', old, no_autodelete=True)
host('srv04', other)

url = '/admin/data_quality/cleanup'
preview = f'{url}?op=account_hosts&account=old'
check(preview, 200)
eq(Host.objects(deleted_at__exists=True).count(), 0, 'the preview changes nothing')
check(url, 302, method='post', data={
    'op': 'account_hosts', 'account': 'old', 'csrf_token': csrf(preview),
})

state = {h.hostname: bool(h.deleted_at) for h in Host.objects}
eq(state, {'srv01': True, 'srv02': True, 'srv03': False, 'srv04': False},
   'hosts of the account archived, protected and other hosts stay')
print('ARCHIVE_HOSTS_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestCleanupAccountHosts(unittest.TestCase):
    """The cleanup Delete all hosts of an account."""

    def test_hosts_of_the_account_go_to_the_archive(self):
        """Only the account's unprotected hosts are archived."""
        result = run_against_app(ARCHIVE, 'False')
        self.assertIn('ARCHIVE_HOSTS_OK', result.stdout,
                      f"\n{result.stdout[-800:]}\n{result.stderr[-3000:]}")


if __name__ == '__main__':
    unittest.main()
