"""
The call before the update of a Checkmk site, run by Ansible: a failed
call stops the update of the server, with Continue on Failure it goes on.
"""
import os
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASKS = os.path.join(REPO_ROOT, 'ansible', 'roles', 'cmk_server_mngmt',
                     'tasks', 'pre_update_call.yml')
ANSIBLE = shutil.which('ansible-playbook')

PLAYBOOK = '''
- hosts: localhost
  gather_facts: false
  vars:
    # Nothing listens on the discard port: the call fails at once
    cmk_pre_update_url: http://127.0.0.1:9/hook
    cmk_pre_update_body: '{}'
    cmk_pre_update_timeout: 5
    cmk_pre_update_continue_on_failure: %(continue)s
  tasks:
    - ansible.builtin.include_tasks: %(tasks)s
    - ansible.builtin.debug:
        msg: UPDATE_GOES_ON
'''


@unittest.skipUnless(ANSIBLE, "ansible-playbook is not installed")
class PreUpdateCallPlaybookTests(unittest.TestCase):
    """Runs pre_update_call.yml against localhost."""

    def _run(self, continue_on_failure):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'play.yml')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(PLAYBOOK % {'continue': continue_on_failure, 'tasks': TASKS})
            return subprocess.run(
                [ANSIBLE, '-i', 'localhost,', '-c', 'local', path],
                capture_output=True, text=True, timeout=120, check=False,
                env={**os.environ, 'ANSIBLE_NOCOLOR': '1'})

    def test_continue_on_failure_goes_on(self):
        """With the option the failure is reported and the update goes on"""
        result = self._run('true')
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        self.assertIn('WARNING: http://127.0.0.1:9/hook not reachable', result.stdout)
        self.assertIn('UPDATE_GOES_ON', result.stdout)


if __name__ == '__main__':
    unittest.main()
