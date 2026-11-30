"""
Unit tests for checkmk bi module
"""
# pylint: disable=missing-function-docstring,protected-access,unused-argument
# pylint: disable=wrong-import-order,unused-import,no-member
import tests  # noqa: F401 — triggers MongoDB stub setup (must be first)
import unittest
from unittest.mock import Mock, patch

from application.plugins.checkmk.bi import BI
from tests import base_mock_init


class TestBI(unittest.TestCase):
    """Tests for BI class"""

    def setUp(self):
        def mock_init(self_param, account=False):
            base_mock_init(self_param)

        self.init_patcher = patch(
            'application.plugins.checkmk.bi.CMK2.__init__', mock_init)
        self.init_patcher.start()
        self.bi = BI()

    def tearDown(self):
        self.init_patcher.stop()

    @patch('application.plugins.checkmk.bi.Host')
    @patch('application.plugins.checkmk.bi.render_jinja')
    @patch('builtins.print')
    def test_export_bi_rules_creates_new(self, mock_print, mock_render, mock_host):
        mock_db_host = Mock()
        mock_db_host.hostname = 'host1'
        mock_host.active_non_template.return_value = [mock_db_host]

        with patch.object(self.bi, 'get_attributes') as mock_attrs:
            mock_attrs.return_value = {'all': {'HOSTNAME': 'host1'}}
            self.bi.actions.get_outcomes.return_value = {
                'bi_rules': [{'rule_template': "{'id': 'rule1', 'pack_id': 'pack1'}"}]
            }
            mock_render.return_value = "{'id': 'rule1', 'pack_id': 'pack1'}"

            pack_response = ({
                'members': {
                    'rules': {'value': []}
                }
            }, {})

            with patch.object(self.bi, 'request') as mock_req:
                mock_req.side_effect = [
                    pack_response,  # GET pack
                    (None, {}),     # POST create rule
                ]
                self.bi.export_bi_rules()

            # Should have created rule1
            self.assertEqual(mock_req.call_count, 2)


        # Should not crash


if __name__ == '__main__':
    unittest.main(verbosity=2)
