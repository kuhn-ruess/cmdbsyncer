"""
The former CMDB Match pattern of a template, read once to convert it
into a condition, and the export attribute cache of the hosts carrying
a template that was saved.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
# pylint: disable=protected-access
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from application.models.host_templates import (
    clear_consumer_cache, parse_cmdb_match,
)


class _Query:  # pylint: disable=too-few-public-methods
    """Stand-in for a mongoengine queryset that records its updates."""

    def __init__(self, store):
        self._store = store

    def update(self, **kwargs):
        self._store['updates'].append(kwargs)


class ParseCmdbMatchTest(unittest.TestCase):
    """application.models.host_templates.parse_cmdb_match"""

    def test_plain_pattern(self):
        self.assertEqual(parse_cmdb_match('env:prod'), ('env', 'prod'))

    def test_whitespace_is_stripped(self):
        self.assertEqual(parse_cmdb_match(' env : prod '), ('env', 'prod'))

    def test_value_may_contain_a_colon(self):
        self.assertEqual(parse_cmdb_match('url:http://x'), ('url', 'http://x'))

    def test_empty_value_is_allowed(self):
        self.assertEqual(parse_cmdb_match('env:'), ('env', ''))

    def test_unusable_patterns(self):
        for pattern in (None, '', 'env', ':prod', '  :prod'):
            self.assertIsNone(parse_cmdb_match(pattern), pattern)


class ClearConsumerCacheTest(unittest.TestCase):
    """application.models.host_templates.clear_consumer_cache"""

    def _run(self, document, created=False):
        store = {'updates': []}
        host_cls = SimpleNamespace(objects=lambda **_kw: _Query(store))
        with patch('application.models.host.Host', host_cls):
            clear_consumer_cache(None, document, created=created)
        return store['updates']

    def test_saving_a_template_drops_the_consumers_cache(self):
        updates = self._run(SimpleNamespace(pk='tmpl1', object_type='template'))
        self.assertEqual(updates, [{'set__cache': {}}])

    def test_a_plain_host_save_is_ignored(self):
        updates = self._run(SimpleNamespace(pk='h1', object_type='host'))
        self.assertEqual(updates, [])

    def test_a_new_template_has_no_consumers_yet(self):
        updates = self._run(SimpleNamespace(pk='tmpl1', object_type='template'),
                            created=True)
        self.assertEqual(updates, [])
