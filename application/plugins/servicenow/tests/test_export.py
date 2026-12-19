"""
Unit tests for the requests and the export of hosts into the ServiceNow CMDB
"""
# pylint: disable=missing-function-docstring,protected-access
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import application.plugins.servicenow.export as snow_export
import application.plugins.servicenow.syncer as snow
from application.plugins.servicenow.export import ServiceNowExport
from application.plugins.servicenow.syncer import AuthError, ServiceNowError


class Response:  # pylint: disable=too-few-public-methods
    """The bits of a requests Response the plugin reads"""

    url = 'https://x.service-now.com/api/now/table/t'

    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.headers = headers or {}
        self.text = ''
        self._payload = {} if payload is None else payload

    def json(self):
        return self._payload


class FakeInstance:
    """
    inner_request of a ServiceNow instance with an in-memory CI table.
    `answers` are status codes handed out first, one per request.
    """

    def __init__(self, records=(), answers=()):
        self.records = [dict(x) for x in records]
        self.answers = list(answers)
        self.calls = []

    def writes(self):
        return [(m, kw.get('json')) for m, kw in self.calls if m in ('POST', 'PATCH')
                and not kw['url'].endswith('/oauth_token.do')]

    def __call__(self, method, **kwargs):
        self.calls.append((method, kwargs))
        if self.answers:
            return Response(self.answers.pop(0))
        url = kwargs['url']
        if url.endswith('/oauth_token.do'):
            return Response(payload={'access_token': f"token{len(self.calls)}"})
        if method == 'GET':
            field, _, value = kwargs['params']['sysparm_query'].partition('=')
            table = url.rsplit('/', 1)[-1]
            return Response(payload={'result': [
                x for x in self.records if x.get(field) == value
                and table in ('cmdb_ci', x.get('sys_class_name', table))]})
        if method == 'POST':
            self.records.append({**kwargs['json'], 'sys_id': f"new{len(self.records)}"})
            return Response(payload={'result': {'sys_id': self.records[-1]['sys_id']}})
        record = next(x for x in self.records if url.endswith(x['sys_id']))
        record.update(kwargs['json'])
        return Response(payload={'result': {'sys_id': record['sys_id']}})


SERIAL_FIRST = 'serial_number,correlation_id'


def exporter(instance, **config):
    """An export against a fake instance"""
    syncer = ServiceNowExport.__new__(ServiceNowExport)
    syncer.config = {'name': 'snow', 'address': 'https://x.service-now.com',
                     'username': 'user', 'password': 'pw',
                     'export_default_class': 'cmdb_ci_netgear',
                     'export_identifier_fields': 'correlation_id,serial_number',
                     'settings': {}} | config
    syncer.log_details = []
    syncer.debug = False
    syncer.dry_run = False
    syncer.console = lambda *_a, **_k: None
    syncer.stats = dict.fromkeys(snow_export.STAT_KEYS, 0)
    syncer._account_types = {}
    syncer._written = {}
    syncer.inner_request = instance
    return syncer


def db_host(hostname, account='netbox'):
    return SimpleNamespace(hostname=hostname, inventory={}, source_account_name=account,
                           set_inventory_attribute=MagicMock())


@patch.object(snow.time, 'sleep', lambda _s: None)
@patch('builtins.print', lambda *_a, **_k: None)
class TestApiRequest(unittest.TestCase):
    """Retries and refused logins of api_request"""

    def test_503_is_retried_for_reads_only(self):
        instance = FakeInstance(answers=[503])
        exporter(instance).api_request('GET', 'https://x/t', params={'sysparm_query': 'a=b'})
        self.assertEqual(len(instance.calls), 2)

        instance = FakeInstance(answers=[503])
        with self.assertRaises(ServiceNowError):
            exporter(instance).api_request('POST', 'https://x/t', json={'name': 'a'})
        self.assertEqual(len(instance.calls), 1)

    def test_429_is_retried_for_writes_too(self):
        instance = FakeInstance(answers=[429])
        exporter(instance).api_request('POST', 'https://x/t', json={'name': 'a'})
        self.assertEqual(len(instance.calls), 2)

    def test_basic_auth_401_raises_auth_error_at_once(self):
        instance = FakeInstance(answers=[401])
        with self.assertRaises(AuthError):
            exporter(instance).api_request('GET', 'https://x/t')
        self.assertEqual(len(instance.calls), 1)

    def test_oauth_token_is_renewed_once_on_401(self):
        for refusals, fails in (([401], False), ([401, 401], True)):
            tokens = iter(['stale', 'renewed'])
            sent = []

            def inner_request(_method, _refusals=refusals, _tokens=tokens, _sent=sent,  # pylint: disable=dangerous-default-value
                              **kwargs):
                if kwargs['url'].endswith('/oauth_token.do'):
                    return Response(payload={'access_token': next(_tokens)})
                _sent.append(kwargs['headers']['Authorization'])
                return Response(_refusals.pop(0) if _refusals else 200)
            syncer = exporter(inner_request, auth_type='oauth_client_credentials',
                              oauth_client_id='cid')
            if fails:
                with self.assertRaises(AuthError):
                    syncer.api_request('GET', 'https://x/t')
            else:
                syncer.api_request('GET', 'https://x/t')
            self.assertEqual(sent, ['Bearer stale', 'Bearer renewed'])

    def test_oauth_client_credentials_grant(self):
        instance = FakeInstance()
        syncer = exporter(instance, auth_type='oauth_client_credentials',
                          oauth_client_id='cid', password='secret')
        syncer.api_request('GET', 'https://x/t', params={'sysparm_query': 'a=b'})
        token_call, table_call = instance.calls[0], instance.calls[1]
        self.assertEqual(token_call[1]['data'], {'grant_type': 'client_credentials',
                                                 'client_id': 'cid',
                                                 'client_secret': 'secret'})
        self.assertTrue(token_call[1]['read_only'])
        self.assertEqual(table_call[1]['headers']['Authorization'], 'Bearer token1')
        self.assertNotIn('auth', table_call[1])


class TestCorrelationId(unittest.TestCase):
    """The export never takes over the correlation_id of a CI found by another field"""

    def _export(self, records):
        instance = FakeInstance(records)
        syncer = exporter(instance)
        syncer.export_table('sw1', syncer.build_payload('sw1', {
            'snow_fields': {'serial_number': 'SN1', 'location': 'loc1'}}))
        return instance

    def test_created_ci_gets_the_correlation_id(self):
        instance = self._export([])
        self.assertEqual(instance.writes(), [('POST', {
            'name': 'sw1', 'correlation_id': 'cmdbsyncer:snow:sw1',
            'serial_number': 'SN1', 'location': 'loc1'})])

    def test_foreign_correlation_id_stays(self):
        instance = self._export([{'sys_id': 'a1', 'name': 'sw1', 'serial_number': 'SN1',
                                  'correlation_id': 'sccm-42', 'location': ''}])
        self.assertEqual(instance.writes(), [('PATCH', {'location': 'loc1'})])

    def test_empty_correlation_id_is_set(self):
        instance = self._export([{'sys_id': 'a1', 'name': 'sw1', 'serial_number': 'SN1',
                                  'correlation_id': '', 'location': 'loc1'}])
        self.assertEqual(instance.writes(),
                         [('PATCH', {'correlation_id': 'cmdbsyncer:snow:sw1'})])

    def test_reference_set_by_name_is_unchanged(self):
        # As read with sysparm_display_value=all: the sys_id and its name
        location = {'value': 'f00', 'display_value': 'loc1'}
        instance = self._export([{'sys_id': 'a1', 'name': 'sw1', 'serial_number': 'SN1',
                                  'correlation_id': 'x', 'location': location}])
        self.assertEqual(instance.writes(), [])
        location['display_value'] = 'loc2'
        instance = self._export([{'sys_id': 'a1', 'name': 'sw1', 'serial_number': 'SN1',
                                  'correlation_id': 'x', 'location': location}])
        self.assertEqual(instance.writes(), [('PATCH', {'location': 'loc1'})])



class TestSerialMatch(unittest.TestCase):
    """Identifiers serial_number,correlation_id find a CI by its serial first"""

    def _payload(self, syncer, hostname, serial='SN1'):
        return syncer.build_payload(hostname, {'snow_fields': {'serial_number': serial}})

    def test_default_does_not_write_a_foreign_ci_with_the_serial(self):
        instance = FakeInstance([{'sys_id': 'a1', 'name': 'other', 'serial_number': 'SN1',
                                  'correlation_id': 'sccm-1'}])
        syncer = exporter(instance, export_identifier_fields='')
        syncer.export_table('sw1', self._payload(syncer, 'sw1'))
        self.assertEqual([m for m, _ in instance.writes()], ['POST'])
        self.assertEqual(instance.records[0]['name'], 'other')

    def test_renamed_host_keeps_its_ci(self):
        instance = FakeInstance([{'sys_id': 'a1', 'name': 'old', 'serial_number': 'SN1',
                                  'correlation_id': 'cmdbsyncer:snow:old'}])
        syncer = exporter(instance, export_identifier_fields=SERIAL_FIRST)
        syncer.export_table('sw1', self._payload(syncer, 'sw1'))
        self.assertEqual(instance.writes(), [('PATCH', {
            'name': 'sw1', 'correlation_id': 'cmdbsyncer:snow:sw1'})])

    def test_serial_in_another_class_is_no_new_ci(self):
        instance = FakeInstance([{'sys_id': 'a1', 'serial_number': 'SN1',
                                  'sys_class_name': 'cmdb_ci_linux_server'}])
        syncer = exporter(instance, export_identifier_fields=SERIAL_FIRST)
        with self.assertRaisesRegex(ServiceNowError, 'cmdb_ci_linux_server'):
            syncer.export_table('sw1', self._payload(syncer, 'sw1'))
        self.assertEqual(instance.writes(), [])

    def test_two_hosts_do_not_share_a_ci_in_one_run(self):
        instance = FakeInstance()
        syncer = exporter(instance, export_identifier_fields=SERIAL_FIRST)
        syncer.export_table('sw1', self._payload(syncer, 'sw1'))
        with self.assertRaisesRegex(ServiceNowError, 'already written for sw1'):
            syncer.export_table('sw2', self._payload(syncer, 'sw2'))
        self.assertEqual([m for m, _ in instance.writes()], ['POST'])


@patch('builtins.print', lambda *_a, **_k: None)
class TestExportHosts(unittest.TestCase):
    """Errors of the run over hosts and list rows"""

    def _run(self, instance, hosts, rows):
        query = MagicMock()
        query.count.return_value = len(hosts)
        query.__iter__.return_value = iter(hosts)
        syncer = exporter(instance)
        syncer.get_attributes = lambda host, _mode: {'all': {}}
        syncer.get_host_data = lambda host, _attrs: {'snow_class': host.hostname}
        syncer.list_rows = lambda named: iter(
            SimpleNamespace(name=x, outcomes={'snow_class': x}) for x in rows)
        with patch.object(snow_export.Host, 'objects_by_filter', return_value=query), \
                patch.object(snow_export, 'Account', MagicMock()), \
                patch.object(snow_export, 'Progress', MagicMock()):
            syncer.export_hosts()
        return syncer

    def test_errors_of_hosts_and_rows_are_counted(self):
        def instance(method, **kwargs):
            if '/broken' in kwargs['url']:
                return Response(500, {'error': {'message': 'boom'}})
            return FakeInstance()(method, **kwargs)
        syncer = self._run(instance, [db_host('broken'), db_host('sw1')], ['broken', 'row1'])
        self.assertEqual(syncer.stats, {'created': 2, 'updated': 0, 'unchanged': 0,
                                        'errors': 2})

    def test_refused_login_in_a_list_row_aborts(self):
        instance = MagicMock(return_value=Response(401))
        with self.assertRaises(AuthError):
            self._run(instance, [], ['row1', 'row2'])
        self.assertEqual(instance.call_count, 1)


class TestImportOwnRecords(unittest.TestCase):
    """The import leaves out the CIs the ServiceNow accounts exported, no others"""

    def test_import_skips_own_records(self):
        syncer = snow.SyncServiceNow.__new__(snow.SyncServiceNow)
        syncer.config = {'tables': 'cmdb_ci_server', 'sysparm_fields': 'name',
                         'export_correlation_prefix': 'nb-'}
        syncer.log_details = []
        syncer.get_table = MagicMock(return_value=[
            {'name': 'mine', 'correlation_id': 'nb-snow:mine'},
            {'name': 'marked', 'correlation_id': 'nb-other:marked'},
            {'name': 'theirs', 'correlation_id': 'sccm-1'}])
        accounts = MagicMock()
        accounts.objects.return_value.scalar.return_value = ['snow', 'snow-import']
        with patch.object(snow, 'update_import_host', return_value=True) as update, \
                patch.object(snow, 'Host', SimpleNamespace(get_host=lambda name: name)), \
                patch.object(snow, 'Account', accounts), \
                patch('builtins.print', lambda *_a, **_k: None):
            syncer.import_hosts()
        self.assertEqual(syncer.get_table.call_args.kwargs['fields'], 'name,correlation_id')
        self.assertEqual([(c.args[0], c.args[1]) for c in update.call_args_list],
                         [('marked', {'name': 'marked'}), ('theirs', {'name': 'theirs'})])


if __name__ == '__main__':
    unittest.main()
