"""
Tests of the Checkmk service discovery: which hosts are discovered and
what is written to their inventory
"""
import os
import unittest
from unittest.mock import Mock, patch

from tests import _load_real_module
from application.plugins.checkmk.rules import CheckmkDiscoveryRuleEngine

_module = _load_real_module("application.plugins.checkmk.service_discovery",
                            os.path.join("plugins", "checkmk", "service_discovery.py"))
DiscoverHosts = _module.DiscoverHosts
discovery_result = _module.discovery_result


def _entry(phase):
    """A check table entry as Checkmk 2.5 returns it"""
    return {'id': 'x', 'extensions': {'service_phase': phase}}


class ServiceDiscoveryTest(unittest.TestCase):
    """Discovery result and host selection"""

    def test_result_from_check_table(self):
        """Phases counted from Checkmk's answer, ok only with monitored services"""
        table = {'a': _entry('monitored'), 'b': _entry('monitored'),
                 'c': _entry('undecided'), 'd': _entry('active')}
        result = discovery_result(table, job_failed=False)
        self.assertEqual((result['status'], result['monitored'], result['undecided']),
                         ('ok', 2, 1))
        self.assertEqual(discovery_result(table, job_failed=True)['status'], 'failed')
        self.assertEqual(discovery_result({}, job_failed=False)['status'], 'failed')

    @patch('application.plugins.checkmk.service_discovery.print')
    @patch('application.plugins.checkmk.service_discovery.Host')
    def test_candidates(self, mock_host, _print):
        """
        Hosts in Checkmk a rule matches and the export takes, a successful
        one only with force; the options come from all matching rules
        """
        def host(name, status=None):
            return Mock(hostname=name, source_account_name='', project=None,
                        inventory={'cmk_discovery__status': status} if status else {})
        hosts = [host('new'), host('done', 'ok'), host('retry', 'failed'),
                 host('gone'), host('filtered')]
        mock_host.objects_by_filter.return_value = hosts
        with patch.object(DiscoverHosts, '__init__', return_value=None):
            syncer = DiscoverHosts()
        syncer.force = False
        syncer.checkmk_hosts = {'new': {}, 'done': {}, 'retry': {}, 'filtered': {}}
        syncer.actions = CheckmkDiscoveryRuleEngine()
        # Rule documents as Mongo hands them to the engine
        syncer.actions.rules = [Mock(to_mongo=Mock(return_value=doc)) for doc in (
            {'_id': 'r1', 'name': 'a', 'condition_typ': 'anyway', 'last_match': False,
             'outcomes': [{'add_new_services': True, 'remove_vanished_services': False,
                           'update_host_labels': False}]},
            {'_id': 'r2', 'name': 'b', 'condition_typ': 'anyway', 'last_match': False,
             'outcomes': [{'add_new_services': False, 'remove_vanished_services': False,
                           'update_host_labels': True}]},
        )]
        options = ('monitor_undecided_services', 'update_host_labels')
        with patch.object(syncer, 'fetch_checkmk_folders'), \
             patch.object(syncer, 'fetch_checkmk_hosts'), \
             patch.object(syncer, '_export_filter', return_value=None), \
             patch.object(syncer, 'use_host', return_value=True), \
             patch.object(syncer, 'project_denied_for_account', return_value=False), \
             patch.object(syncer, 'get_attributes',
                          side_effect=lambda db_host, _c: None
                          if db_host.hostname == 'filtered' else {'all': {}}):
            self.assertEqual(syncer.candidates(), {options: ['new', 'retry']})
            syncer.force = True
            self.assertEqual(syncer.candidates(), {options: ['new', 'done', 'retry']})

if __name__ == '__main__':
    unittest.main()
