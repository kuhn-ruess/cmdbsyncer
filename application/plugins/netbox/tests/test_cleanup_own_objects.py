"""
The cleanup of the Netbox export only decommissions objects of its account.
"""
# pylint: disable=missing-function-docstring
import unittest
from types import SimpleNamespace

from application.plugins.netbox.netbox import SyncNetbox


class TestCleanupOwnObjects(unittest.TestCase):
    """Netbox ignores a filter on a missing custom field and returns everything."""

    def setUp(self):
        self.syncer = SyncNetbox.__new__(SyncNetbox)
        self.syncer.account_id = 'abc'

    def test_own_object(self):
        obj = SimpleNamespace(custom_fields={'cmdbsyncer_id': 'abc'})
        self.assertTrue(self.syncer.created_by_this_account(obj))

    def test_foreign_or_unmarked_object(self):
        for custom_fields in ({'cmdbsyncer_id': 'other'}, {'cmdbsyncer_id': None}, {}, None):
            obj = SimpleNamespace(custom_fields=custom_fields)
            self.assertFalse(self.syncer.created_by_this_account(obj))


if __name__ == '__main__':
    unittest.main()
