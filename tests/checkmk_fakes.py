"""
Checkmk objects shared by the Checkmk plugin tests
"""
from unittest.mock import patch


def rule_response(rule_id, value, conditions, properties, folder='/'):
    """A rule as the Checkmk REST API returns it."""
    return {
        'id': rule_id,
        'extensions': {
            'folder': folder,
            'value_raw': value,
            'conditions': conditions,
            'properties': properties,
        },
    }


def bare_checkmk_rule():
    """A CheckmkRule without the rule engine behind it."""
    # pylint: disable=import-outside-toplevel
    from application.plugins.checkmk.rules import CheckmkRule
    with patch('application.plugins.checkmk.rules.Rule.__init__', return_value=None):
        rule = CheckmkRule()
    rule.debug = False
    rule.attributes = {}
    return rule
