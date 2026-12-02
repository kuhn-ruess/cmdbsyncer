"""
Own playbooks live in a directory of their own and run from there.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_runner_ssh_env import _load_runner  # pylint: disable=import-error


class CustomDirTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.runner = _load_runner()

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.bundled = root / 'ansible'
        self.custom = root / 'ansible_custom'
        self.bundled.mkdir()
        (self.bundled / 'site.yml').write_text('- hosts: all\n', encoding='utf-8')
        (self.bundled / 'playbooks.yml').write_text(
            'playbooks:\n  - file: site.yml\n    name: "Bundled"\n', encoding='utf-8')
        # No manifest: the playbooks of the dir show up by themselves, a vars
        # file does not, an Ansible tag does not break the reading
        self.custom.mkdir()
        (self.custom / 'site.yml').write_text(
            '- name: Own site\n  hosts: all\n  vars:\n'
            '    secret: !vault |\n      $ANSIBLE_VAULT;1.1;AES256\n',
            encoding='utf-8')
        (self.custom / 'vars.yml').write_text('cmk_site: main\n', encoding='utf-8')
        for name, value in (('_ansible_dir', self.bundled),
                            ('_custom_ansible_dir', self.custom),
                            ('_ansible_binary', 'ansible-playbook')):
            patcher = patch.object(self.runner, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_same_file_name_in_both_dirs(self):
        self.assertEqual(dict(self.runner.available_playbooks()),
                         {'site.yml': 'Bundled', 'custom/site.yml': 'Own site'})
        params = {'playbook': 'custom/site.yml', 'check_mode': False,
                  'target_host': None, 'extra_vars': None}
        cmd = self.runner._build_command('inv.yml', params)
        self.assertEqual(cmd[3], str(self.custom / 'site.yml'))


if __name__ == '__main__':
    unittest.main()
