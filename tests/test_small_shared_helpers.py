"""
The small helpers several modules share
"""
import unittest
from unittest.mock import MagicMock

from application.modules.plugin import Plugin


class TestRecordExportError(unittest.TestCase):
    """Plugin.record_export_error"""

    @staticmethod
    def _plugin(debug):
        plugin = Plugin.__new__(Plugin)
        plugin.debug = debug
        plugin.log_details = []
        plugin.console = MagicMock()
        return plugin

    def test_noted_and_printed(self):
        """Without debug the loop goes on, the error is in the log entry."""
        plugin = self._plugin(False)
        plugin.record_export_error('srv01', ValueError('boom'))
        self.assertEqual(plugin.log_details, [('export_error srv01', 'boom')])
        plugin.console.assert_called_once_with(' Error in process: boom')

    def test_debug_raises(self):
        """With debug the same exception comes through."""
        plugin = self._plugin(True)
        error = ValueError('boom')
        with self.assertRaises(ValueError) as caught:
            plugin.record_export_error('srv01', error)
        self.assertIs(caught.exception, error)
        self.assertEqual(plugin.log_details, [])
