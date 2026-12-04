"""
Data Quality, Cleanup tab: the preview changes nothing, applying removes
exactly the planned labels and attributes, templates stay untouched.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
from application.models.host import Host

template = Host(hostname='tpl-linux', is_object=True, object_type='template',
                labels={'os': 'linux', 'empty': ''})
template.save()
Host(hostname='srv01', labels={'os': 'linux', 'site': 'a', 'empty': '', 'old_tag': 'x'},
     inventory={'old__cpu': 4, 'old__ram': 8, 'keep': 1},
     cmdb_templates=[template]).save()
Host(hostname='srv02', labels={'os': 'windows', 'empty': None}).save()

def labels(name):
    return Host.objects.get(hostname=name).labels

client.post('/login', data={'login_email': 'smoke@example.com', 'password': 'smoke-password',
                            'otp': '', 'login_submit': 'Login', 'csrf_token': csrf('/login')})
url = '/admin/data_quality/cleanup'

body = check(f'{url}?op=empty_labels', 200).get_data(as_text=True)
if 'Would remove 2 attribute(s) on 2 host(s)' not in body:
    fail('preview of empty labels')
eq('empty' in labels('srv01'), True, 'the preview changes nothing')

def apply(**data):
    check(url, 302, method='post', data={'csrf_token': csrf('/admin/data_quality/host_templates'), **data})

apply(op='empty_labels')
eq(sorted(labels('srv01')), ['old_tag', 'os', 'site'], 'empty label removed')
eq(sorted(labels('srv02')), ['os'], 'empty label removed')
eq(labels('tpl-linux').get('empty'), '', 'templates stay untouched')

apply(op='template_labels')
eq(sorted(labels('srv01')), ['old_tag', 'site'], 'label the template provides removed')
eq(labels('srv02'), {'os': 'windows'}, 'a label without template stays')

apply(op='attribute', field='inventory', name='OLD__', mode='prefix')
eq(Host.objects.get(hostname='srv01').inventory, {'keep': 1}, 'inventory by prefix')
apply(op='attribute', field='labels', name='old_tag', mode='exact')
eq(labels('srv01'), {'site': 'a'}, 'label by exact name')
print('CLEANUP_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class DataQualityCleanupTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_cleanup(self):
        """Preview, apply and what stays."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2500:]}\\n{result.stderr[-2500:]}")
        self.assertIn('CLEANUP_OK', result.stdout)
