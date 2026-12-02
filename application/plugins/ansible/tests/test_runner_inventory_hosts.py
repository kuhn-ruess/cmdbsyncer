"""
The host preview asks ansible-inventory and never shows a secret.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch

from test_runner_ssh_env import _load_runner  # pylint: disable=import-error


INVENTORY = {
    '_meta': {'hostvars': {
        'srv01': {'cmk_site': 'main', 'cmk_secret': 's3cret', 'ansible_ssh_pass': 'pw'},
        'srv02': {'cmk_site': 'main'},
    }},
    'all': {'children': ['ungrouped', 'linux']},
    'ungrouped': {'hosts': ['srv02']},
    'linux': {'hosts': ['srv01']},
}


class InventoryHostsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.runner = _load_runner()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.argv_file = os.path.join(self.tmp, 'argv')
        self.binary = os.path.join(self.tmp, 'ansible-inventory')
        with open(self.binary, 'w', encoding='utf-8') as handle:
            handle.write(f"#!/bin/sh\necho \"$@\" > {self.argv_file}\n"
                         f"cat <<'EOF'\n{json.dumps(INVENTORY)}\nEOF\n")
        os.chmod(self.binary, stat.S_IRWXU)
        for name, value in (('_inventory_binary', self.binary),
                            ('_cmdbsyncer_bin', 'cmdbsyncer'),
                            ('_ansible_dir', self.runner.Path(self.tmp))):
            patcher = patch.object(self.runner, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_hosts_of_all_groups_with_secrets_masked(self):
        hosts = self.runner.inventory_hosts('oracle', 'srv0*')
        self.assertEqual(hosts, [
            ('srv01', {'cmk_site': 'main', 'cmk_secret': '********',
                       'ansible_ssh_pass': '********'}),
            ('srv02', {'cmk_site': 'main'}),
        ])
        with open(self.argv_file, encoding='utf-8') as handle:
            self.assertTrue(handle.read().strip().endswith('--list --limit srv0*'))


if __name__ == '__main__':
    unittest.main()
