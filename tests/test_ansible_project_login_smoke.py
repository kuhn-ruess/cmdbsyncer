"""
An Inventory Project keeps an SSH login: secrets stored encrypted, kept on
an edit with empty fields, removed on request, saved from the start dialog
when asked to, and used by runs against the project for every field the run
does not bring itself.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import os, stat, tempfile
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from application import app
from application.plugins.ansible.models import AnsibleProject
from application.plugins.ansible.runner import run_playbook

key = ed25519.Ed25519PrivateKey.generate().private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption()).decode()

# ansible-playbook stand-in: prints the login files it is given
fake = os.path.join(tempfile.mkdtemp(), 'ansible-playbook')
with open(fake, 'w', encoding='utf-8') as handle:
    handle.write('#!/bin/sh\\necho "$ANSIBLE_SSH_COMMON_ARGS"\\nwhile [ $# -gt 0 ]; do\\n'
                 '  case "$1" in -e) case "$2" in @*) cat "${2#@}";; esac;;\\n'
                 '  --private-key) cat "$2";; esac; shift\\ndone\\n')
os.chmod(fake, stat.S_IRWXU)
app.config['ANSIBLE_PLAYBOOK_BIN'] = fake

client.post('/login', data={
    'login_email': 'smoke@example.com', 'password': 'smoke-password',
    'otp': '', 'login_submit': 'Login', 'csrf_token': csrf('/login'),
})

def save(url, **data):
    form = {'name': 'oracle', 'condition_typ': 'anyway', 'enabled': 'y',
            'sort_field': '0', 'csrf_token': csrf(url)}
    form.update(data)
    return client.post(url, data=form, follow_redirects=True)

save('/admin/ansibleproject/new/', ssh_user='deploy', ssh_password='ssh-pw-1',
     ssh_key=key)
project = AnsibleProject.objects(name='oracle').first()
if project is None:
    fail('project not created')
raw = str(project.to_mongo())
if 'ssh-pw-1' in raw or 'PRIVATE KEY' in raw:
    fail('secret stored in plain text')

def run_log(**login):
    return run_playbook('site.yml', provider='oracle', wait=True, **login).log

log = run_log()
for text in ('ansible_user: deploy', 'ansible_ssh_pass: ssh-pw-1',
             'ansible_become_password: ssh-pw-1', key.splitlines()[1]):
    if text not in log:
        fail(f'stored login: {text!r} missing in {log!r}')
log = run_log(ssh_user='other')
if 'ansible_user: other' not in log or 'ansible_ssh_pass: ssh-pw-1' not in log:
    fail('own user of the run with the stored password: ' + repr(log))

edit_url = f'/admin/ansibleproject/edit/?id={project.id}'
page = client.get(edit_url).get_data(as_text=True)
if 'ssh-pw-1' in page or key.splitlines()[1] in page:
    fail('edit form shows a secret')
save(edit_url, ssh_user='deploy', become_password='sudo-pw')
project.reload()
eq((project.get_secret('ssh_password'), project.get_secret('become_password'),
    project.get_secret('ssh_key')), ('ssh-pw-1', 'sudo-pw', key), 'after an edit')
save(edit_url, ssh_user='deploy', jump_host='-oProxyCommand=touch /tmp/x')
project.reload()
eq(project.jump_host, None, 'option as jump host')
save(edit_url, ssh_user='deploy', jump_host=' admin@jump01:2222 ')
project.reload()
eq(project.jump_host, 'admin@jump01:2222', 'jump host')
log = run_log()
if '-p 2222 -l admin -i ' not in log or 'jump01' not in log:
    fail('stored jump host not used by the run: ' + repr(log))
save(edit_url, ssh_user='deploy', remove_login_secrets='y')
project.reload()
eq((project.ssh_password_crypted, project.become_password_crypted,
    project.ssh_key_crypted), (None, None, None), 'after remove')

# The start dialog keeps its login on the project only when asked to
def start(**data):
    form = {'playbook': 'cmk_agent_mngmt.yml', 'provider': 'oracle', 'mode': 'check',
            'csrf_token': csrf('/admin/ansibleplaybookrun/')}
    form.update(data)
    client.post('/admin/ansibleplaybookrun/run', data=form)
    project.reload()

start(ssh_user='nosave', ssh_password='nosave-pw')
eq((project.ssh_user, project.ssh_password_crypted), ('deploy', None), 'run without saving')
start(save_login='1', ssh_user='dialog', ssh_password='dialog-pw', ssh_private_key=key)
eq((project.ssh_user, project.get_secret('ssh_password'), project.get_secret('ssh_key'),
    project.become_password_crypted), ('dialog', 'dialog-pw', key, None), 'run with saving')
print('PROJECT_LOGIN_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class AnsibleProjectLoginTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_stored_login(self):
        """Encrypted, kept, removed, used by the runs."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('PROJECT_LOGIN_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
