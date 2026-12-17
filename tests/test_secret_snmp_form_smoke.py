"""
SNMP credentials entered in the Secret Store form.

The form stores them encrypted as one value. Editing with the pass phrase
fields left empty keeps the stored pass phrases, and an invalid entry is
refused without touching what is stored.

Boots the real web application against an in-memory database (see
``tests/web_smoke_helpers.py``).
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import re

from application.models.secret import Secret

admin = User(email='admin@example.com', name='admin', global_admin=True)
admin.set_password('smoke-password')
admin.save()

web = app.test_client()
body = web.get('/login').get_data(as_text=True)
token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', body).group(1)
web.post('/login', data={'login_email': 'admin@example.com',
                         'password': 'smoke-password', 'otp': '',
                         'login_submit': 'Login', 'csrf_token': token})


def post(url, **fields):
    page = web.get(url).get_data(as_text=True)
    data = {'csrf_token': re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                                    page).group(1),
            'name': 'snmp-core', 'title': 'Core switches', 'owner': 'admin',
            'kind': 'snmp', 'enabled': 'y', 'export_to_checkmk': 'y',
            'hostname': '', 'key': '', 'password': '',
            'snmp_type': 'v3_auth_privacy', 'snmp_community': '',
            'snmp_security_name': 'monitor', 'snmp_auth_protocol': 'SHA-2-256',
            'snmp_auth_password': '', 'snmp_privacy_protocol': 'AES-128',
            'snmp_privacy_password': ''}
    data.update(fields)
    return web.post(url, data=data)


post('/admin/secret/new/', snmp_auth_password='authpass-1',
     snmp_privacy_password='privpass-1')
entry = Secret.objects.get(name='snmp-core')
eq(entry.get_snmp_credentials(),
   {'type': 'v3_auth_privacy', 'security_name': 'monitor',
    'auth_protocol': 'SHA-2-256', 'auth_password': 'authpass-1',
    'privacy_protocol': 'AES-128', 'privacy_password': 'privpass-1'},
   'stored from the form')
eq(entry.export_to_checkmk, False, 'never a Checkmk password')

edit = f'/admin/secret/edit/?id={entry.id}'
post(edit, snmp_security_name='monitor2')
entry.reload()
eq((entry.get_snmp_credentials()['security_name'],
    entry.get_snmp_credentials()['auth_password']),
   ('monitor2', 'authpass-1'), 'empty pass phrase fields keep the stored ones')

post(edit, snmp_auth_password='short')
entry.reload()
eq(entry.get_snmp_credentials()['auth_password'], 'authpass-1',
   'a too short pass phrase is refused')

print('SNMP_FORM_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestSecretSnmpForm(unittest.TestCase):
    """SNMP credentials in the Secret Store form."""

    def test_form(self):
        """Stored from the form, kept on edit, invalid input refused."""
        result = run_against_app(SNIPPET, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('SNMP_FORM_OK', result.stdout)
