"""
Netbox 4.7 returns select custom fields as {'value', 'label'}: the export
compares the value, so an unchanged field is not sent again on every run.
"""
# pylint: disable=missing-function-docstring
import unittest
from types import SimpleNamespace

from application.plugins.netbox.netbox import SyncNetbox

CONFIG = {'fields': {}, 'custom_fields': {'ztp_state': {'value': 'done'}}}


class TestSelectCustomField(unittest.TestCase):
    """Plain value (Netbox < 4.7) and value/label object (Netbox 4.7+)"""

    def setUp(self):
        self.syncer = SyncNetbox.__new__(SyncNetbox)
        self.syncer.set_syncer_id = False

    def update_keys(self, current_value):
        custom_fields = {'ztp_state': current_value}
        for current_obj in (SimpleNamespace(custom_fields=custom_fields),
                            {'custom_fields': custom_fields}):
            yield self.syncer.get_update_keys(current_obj, CONFIG)

    def test_unchanged_value_is_not_updated(self):
        for current_value in ('done', {'value': 'done', 'label': 'Done'}):
            for update in self.update_keys(current_value):
                self.assertEqual(update, {}, current_value)

    def test_changed_value_is_updated(self):
        for current_value in ('pending', {'value': 'pending', 'label': 'Pending'}, None):
            for update in self.update_keys(current_value):
                self.assertEqual(update, {'custom_fields': {'ztp_state': 'done'}},
                                 current_value)


if __name__ == '__main__':
    unittest.main()
