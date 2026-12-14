"""
Smoke test: Checkmk Data Quality, Hosts not in the Syncer. A host in the
Archive is listed to be restored, a template does not count as known, and
Restore brings the archived host back.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from datetime import datetime
from application.models.account import Account
from application.models.host import Host
from application.plugins.checkmk import data_quality

Account(name='cmk', type='cmkv2', enabled=True, address='https://cmk.example.com').save()
Host(hostname='srv01').save()
gone = Host(hostname='srv02')
gone.deleted_at = datetime.utcnow()
gone.save()
Host(hostname='srv03', object_type='template', is_object=True).save()

# Checkmk itself is the only thing faked: it monitors these hosts
monitored = {name: {'labels': {}} for name in ('srv01', 'srv02', 'srv03', 'srv04')}
data_quality._scan_account = lambda _account, name_filter, labels=False: {
    'hosts': name_filter(monitored), 'total': len(monitored)}

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
base = '/admin/checkmk_dq_not_in_syncer/'
page = check(base + 'scan', 200, method='post',
             data={'account': 'cmk', 'csrf_token': csrf(base)}).get_data(as_text=True)
rows = {name: page.split(f'data-name="{name}"')[1].split('</div>')[0]
        for name in ('srv02', 'srv03', 'srv04') if f'data-name="{name}"' in page}
eq(('data-name="srv01"' in page, sorted(rows)), (False, ['srv02', 'srv03', 'srv04']),
   'listed: the archived host and the template name, not the live host')
eq([name for name, row in rows.items() if 'data-state="archived"' in row], ['srv02'],
   'the archived host is marked')

check(base + 'restore_archived', 302, method='post',
      data={'archived_hosts': ['srv02'], 'csrf_token': csrf(base)})
eq(Host.objects.get(hostname='srv02').deleted_at, None, 'srv02 restored')
print('NOT_IN_SYNCER_ARCHIVE_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class NotInSyncerArchiveTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_archived_hosts_listed_and_restored(self):
        """Archived hosts are listed and can be restored"""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('NOT_IN_SYNCER_ARCHIVE_OK', result.stdout)
