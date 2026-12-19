"""
The ignore_host outcome of a device rule stops the export of the device.
"""
# pylint: disable=missing-function-docstring
import unittest

from application.plugins.netbox.rules import NetboxVariableRule


class TestDeviceIgnoreHost(unittest.TestCase):
    """ignore_host is read by the export as a key of its own, not as a field."""

    def test_ignore_host_is_no_device_field(self):
        rule = NetboxVariableRule()
        rule.attributes = {}
        outcomes = rule.add_outcomes(None, [{'action': 'ignore_host', 'param': ''}], {})
        self.assertTrue(outcomes['ignore_host'])
        self.assertNotIn('ignore_host', outcomes['fields'])


if __name__ == '__main__':
    unittest.main()
