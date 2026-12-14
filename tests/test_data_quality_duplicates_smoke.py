"""
Smoke test: the duplicate hostnames of the Data Quality dashboard show
their source account, and the ticked ones are archived.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from application.models.host import Host

for name, account in (('srv01', 'import_a'), ('SRV01.example.com', 'import_b'),
                      ('srv02', 'import_a')):
    Host(hostname=name, source_account_name=account).save()
twin = Host.objects.get(hostname='SRV01.example.com')

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})
page = check('/admin/data_quality/', 200).get_data(as_text=True)
if 'import_b' not in page or f'value="{twin.id}"' not in page:
    fail('duplicate without account or checkbox')
# More groups than the dashboard shows: the first 50, all on request
for i in range(50):
    for name in (f'dup{i:02}', f'DUP{i:02}.example.com'):
        Host(hostname=name, source_account_name='import_a', labels={'row': str(i)}).save()
page = check('/admin/data_quality/', 200).get_data(as_text=True)
all_page = check('/admin/data_quality/?duplicates=all', 200).get_data(as_text=True)
eq((page.count('class="dup-group"'), all_page.count('class="dup-group"'),
    'first 50 of 51' in page),
   (50, 51, True), 'the first 50 groups, all of them on request')
eq('[&#34;row&#34;, &#34;7&#34;]' in all_page, True, 'members carry their labels')
url = '/admin/data_quality/duplicates/archive'
check(url, 302, method='post', data={'csrf_token': csrf('/admin/data_quality/'),
                                     'host_id': [str(twin.id)]})
eq(sorted((host.hostname, bool(host.deleted_at)) for host in
           Host.objects(hostname__in=['srv01', 'SRV01.example.com', 'srv02'])),
   [('SRV01.example.com', True), ('srv01', False), ('srv02', False)], 'ticked host archived')
print('DUPLICATES_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class DataQualityDuplicatesTests(unittest.TestCase):
    """Runs the snippet against the booted app in CMDB mode."""

    def test_archive_duplicates(self):
        """Archive a ticked duplicate, the others stay."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('DUPLICATES_OK', result.stdout)
