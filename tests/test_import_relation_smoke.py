"""
An import keeps one relation per type for its hosts: set to the host the
source names, moved when that changes, gone when the source names none.
Manual relations stay.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
from application.models.host import Host


def new_host(name, **fields):
    host = Host(hostname=name, **fields)
    host.save()
    return host


def targets(host, source):
    host.reload()
    return sorted((rel.type, rel.target_host.hostname) for rel in host.relations
                  if rel.source == source)


vm = new_host('vm01')
esx1 = new_host('esx01')
new_host('esx02')
new_host('esx03', import_name='ESX03.example.com')
vm.add_relation(esx1, 'depends_on')
vm.save()

eq(vm.set_import_relation('runs_on', 'esx01', 'vmware'), True, 'first run')
vm.save()
eq(targets(vm, 'vmware'), [('runs_on', 'esx01')], 'set')

eq(vm.set_import_relation('runs_on', 'esx01', 'vmware'), False, 'unchanged')

vm.set_import_relation('runs_on', 'esx02', 'vmware')
vm.save()
eq(targets(vm, 'vmware'), [('runs_on', 'esx02')], 'moved')

vm.set_import_relation('runs_on', 'ESX03.example.com', 'vmware')
vm.save()
eq(targets(vm, 'vmware'), [('runs_on', 'esx03')], 'renamed target')

vm.set_import_relation('runs_on', 'unknown', 'vmware')
vm.save()
eq(targets(vm, 'vmware'), [], 'unknown target')
eq(targets(vm, 'manual'), [('depends_on', 'esx01')], 'manual stays')
print('IMPORT_RELATION_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestImportRelation(unittest.TestCase):
    """Relations an import sets follow the source system."""

    def test_import_relation(self):
        """Set, move, find a renamed target, drop, keep manual ones."""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         result.stdout[-3000:] + result.stderr[-3000:])
        self.assertIn('IMPORT_RELATION_OK', result.stdout)
