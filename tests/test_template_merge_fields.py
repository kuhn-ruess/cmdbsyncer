"""
Merged attributes across CMDB templates.

By default a template only fills gaps: the host's own data wins and the
first template that provides a key wins over later ones. An attribute
listed as merged in the System Config breaks that rule — it is then
collected from every template the host carries, comma separated, so
several templates can contribute to one value (contact groups, tags,
service lists). The list is configured centrally, so editing a template
can never change how another template behaves.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
import unittest
from unittest.mock import Mock, patch

from application.models.host_templates import merge_attribute_values

from tests.plugin_helpers import plain_plugin


def _template(hostname, labels, priority=0):
    tmpl = Mock()
    tmpl.hostname = hostname
    tmpl.deleted_at = None
    tmpl.labels = labels
    tmpl.template_priority = priority
    return tmpl


def _host(labels, templates):
    host = Mock()
    host.hostname = 'web01'
    host.cache = {}
    host.labels = labels
    host.inventory = {}
    host.cmdb_templates = templates
    return host


class TestMergeAttributeValues(unittest.TestCase):

    def test_values_are_comma_joined(self):
        self.assertEqual(merge_attribute_values('ops', 'dba'), 'ops,dba')

    def test_existing_lists_are_kept_in_order(self):
        self.assertEqual(merge_attribute_values('ops,dba', 'net'),
                         'ops,dba,net')

    def test_duplicates_are_dropped(self):
        self.assertEqual(merge_attribute_values('ops,dba', 'dba, net'),
                         'ops,dba,net')

    def test_empty_parts_disappear(self):
        self.assertEqual(merge_attribute_values('', 'ops'), 'ops')
        self.assertEqual(merge_attribute_values(None, 'ops'), 'ops')
        self.assertEqual(merge_attribute_values('ops', ' , '), 'ops')

    def test_non_string_values_are_stringified(self):
        self.assertEqual(merge_attribute_values(1, 2), '1,2')


class TestMergedTemplateAttributes(unittest.TestCase):

    mock_app_config = {
        'REPLACERS': [],
        'LOWERCASE_ATTRIBUTE_KEYS': False,
        'REPLACE_ATTRIBUTE_KEYS': False,
        'LABELS_ITERATE_FIRST_LEVEL': False,
    }

    def _attributes(self, host, merged=()):
        with patch('application.modules.plugin.app') as mock_app:
            mock_app.config = self.mock_app_config
            plugin = plain_plugin(merged_attributes=merged)
            return plugin.get_attributes(host, False)['all']

    def test_spaces_around_key_and_value_are_dropped(self):
        host = _host({}, [_template('a', {' ops ': ' a '}),
                          _template('b', {'ops': 'b'}),
                          _template('c', {'env ': ' prod'})])
        result = self._attributes(host, merged=('ops',))

        self.assertEqual((result['ops'], result['env'], ' ops ' in result),
                         ('a,b', 'prod', False))

    def test_merged_attribute_collects_every_template(self):
        host = _host({}, [_template('a', {'ops': 'a'}),
                               _template('b', {'ops': 'b'}),
                               _template('c', {'ops': 'c'})])

        result = self._attributes(host, merged=('ops',))

        self.assertEqual(result['ops'], 'a,b,c')

    def test_merged_attribute_appends_to_the_host_value(self):
        host = _host({'contact_groups': 'ops'},
                          [_template('db', {'contact_groups': 'dba'})])

        result = self._attributes(host, merged=('contact_groups',))

        # The host stays in front — merging adds, it never reorders.
        self.assertEqual(result['contact_groups'], 'ops,dba')

    def test_unlisted_attribute_still_collides(self):
        host = _host({}, [_template('base', {'os': 'linux'}),
                               _template('other', {'os': 'windows'})])

        result = self._attributes(host, merged=('contact_groups',))

        self.assertEqual(result['os'], 'linux')

    def test_higher_priority_template_wins(self):
        host = _host({}, [_template('windows', {'group': 'windows'}),
                          _template('db', {'group': 'DB'}, priority=10)])

        result = self._attributes(host)

        self.assertEqual(result['group'], 'DB')

    def test_template_names_are_an_attribute(self):
        with_templates = _host({}, [_template('windows', {}),
                                    _template('db', {}, priority=10)])

        self.assertEqual(self._attributes(with_templates)['CMDB_TEMPLATES'], 'db,windows')
        self.assertNotIn('CMDB_TEMPLATES', self._attributes(_host({}, [])))

    def test_merged_attribute_alone_behaves_like_a_normal_value(self):
        host = _host({}, [_template('base', {'ops': 'a'})])

        result = self._attributes(host, merged=('ops',))

        self.assertEqual(result['ops'], 'a')


class TestSingleTemplateAttributes(unittest.TestCase):
    """get_attributes(template=...): the set a per template rule sees"""

    def _attributes(self, host, template, merged=()):
        with patch('application.modules.plugin.app') as mock_app:
            mock_app.config = TestMergedTemplateAttributes.mock_app_config
            plugin = plain_plugin(merged_attributes=merged)
            result = plugin.get_attributes(host, 'checkmk', template=template)
        return plugin, result['all']

    def test_only_the_given_template_counts(self):
        base = _template('base', {'groups': 'ops', 'services': 'web'})
        tenant = _template('tenant', {'groups': 'dba', 'services': 'db'})
        host = _host({}, [base, tenant])

        _plugin, result = self._attributes(host, tenant, merged=('groups',))

        self.assertEqual(result['groups'], 'dba')
        self.assertEqual(result['services'], 'db')

    def test_the_host_value_still_wins(self):
        tenant = _template('tenant', {'groups': 'dba'})
        host = _host({'groups': 'own'}, [tenant])

        _plugin, result = self._attributes(host, tenant)

        self.assertEqual(result['groups'], 'own')

    def test_no_cache_is_read_or_written(self):
        # The cached sets hold the attributes with every template.
        tenant = _template('tenant', {'groups': 'dba'})
        host = _host({}, [tenant])

        plugin, _result = self._attributes(host, tenant)

        self.assertEqual(host.cache, {})
        self.assertFalse(
            plugin.custom_attributes.get_outcomes.call_args.kwargs['use_cache'])


if __name__ == '__main__':
    unittest.main()
