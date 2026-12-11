"""
A Custom Attribute rule whose value comes out empty does not set the
attribute, so a lookup without a hit leaves no empty label behind.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
from unittest.mock import Mock

from application.modules.custom_attributes.rules import CustomAttributeRule


def rule(name, outcomes):
    doc = Mock()
    doc.to_mongo.return_value = {
        'name': name, '_id': name, 'condition_typ': 'anyway', 'conditions': [],
        'outcomes': outcomes, 'last_match': False,
    }
    return doc


engine = CustomAttributeRule()
engine.rules = [
    rule('first', [{'attribute_name': 'kept', 'attribute_value': 'switch'}]),
    rule('second', [
        {'attribute_name': 'kept', 'attribute_value': "{{ lookup('missing', 'x') }}"},
        {'attribute_name': 'device_type', 'attribute_value': '{{ unknown_var }}'},
        {'attribute_name': 'blank', 'attribute_value': '  '},
        {'attribute_name': 'set', 'attribute_value': '{{ site }}'},
    ]),
]
engine.attributes = {'site': 'ber'}
result = engine.check_rules('host-a')
eq(result.get('kept'), 'switch', 'an empty value does not overwrite')
eq('device_type' in result, False, 'empty rendered value')
eq('blank' in result, False, 'blank literal value')
eq(result.get('set'), 'ber', 'a value is still set')

print('EMPTY_VALUE_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class CustomAttributeEmptyValueTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_empty_value_sets_no_attribute(self):
        """An empty outcome value leaves the attribute unset."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-1500:]}\n{result.stderr[-1500:]}")
        self.assertIn('EMPTY_VALUE_OK', result.stdout)
