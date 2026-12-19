"""
Unit tests for the ServiceNow Table API request
"""
# pylint: disable=missing-function-docstring
import unittest
from unittest.mock import Mock, patch

import jinja2

import application.plugins.servicenow.syncer as snow
from application.plugins.servicenow.syncer import (ServiceNowError, SyncServiceNow,
                                                  parse_inventorize_tables, record_relations)
from tests.fakes import FakeProgress


def setUpModule():  # pylint: disable=invalid-name
    """Read every table without a spinner"""
    patcher = patch.object(snow, 'read_progress', FakeProgress())
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def syncer(hosts=None, **config):
    """A syncer with a config but without a connection behind it."""
    instance = SyncServiceNow.__new__(SyncServiceNow)
    instance.config = {'address': 'https://instance.service-now.com'} | config
    # The host lookup would go to the database otherwise
    instance._host_index = hosts if hosts is not None else {}  # pylint: disable=protected-access
    instance._host_sys_ids = set()  # pylint: disable=protected-access
    # So would the check which of the named CIs are hosts; the tests
    # that care about it call the real one
    instance.drop_unknown_hosts = lambda grouped, table: grouped
    return instance


class FakeResponse:
    """The bits of a requests Response the Table API reads."""

    url = 'https://instance.service-now.com/api/now/table/cmdb_ci_server'

    def __init__(self, status_code=200, payload=None, text='', headers=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = text
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        """A body that is no JSON raises, the same way requests does."""
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def __repr__(self):
        return f"<FakeResponse {self.status_code}>"


class TestTableUrl(unittest.TestCase):
    """Tests for SyncServiceNow.table_url"""

    def test_account_without_the_field_asks_a_plain_instance(self):
        # Accounts created before the field existed have no api_path
        self.assertEqual(
            syncer().table_url('cmdb_ci_server'),
            'https://instance.service-now.com/api/now/table/cmdb_ci_server')

    def test_trailing_slash_of_the_address_is_dropped(self):
        self.assertEqual(
            syncer(address='https://instance.service-now.com/').table_url('cmdb_ci_server'),
            'https://instance.service-now.com/api/now/table/cmdb_ci_server')

    def test_gateway_context_path_is_used(self):
        self.assertEqual(
            syncer(address='https://gateway.example.com',
                   api_path='/servicenow/v1').table_url('cmdb_ci_unix_server'),
            'https://gateway.example.com/servicenow/v1/table/cmdb_ci_unix_server')

    def test_empty_path_puts_the_table_behind_the_address(self):
        # get_account turns an empty custom field into False
        self.assertEqual(
            syncer(address='https://gateway.example.com',
                   api_path=False).table_url('cmdb_ci_unix_server'),
            'https://gateway.example.com/table/cmdb_ci_unix_server')


class TestFlattenRecord(unittest.TestCase):
    """Tests for SyncServiceNow.flatten_record"""

    RECORD = {'name': 'srv01', 'fqdn': '', 'os': None,
              'assigned_to': {'display_value': 'Jane', 'value': 'abc'}}

    def test_the_import_drops_the_empty_fields(self):
        self.assertEqual(SyncServiceNow.flatten_record(self.RECORD),
                         {'name': 'srv01', 'assigned_to': 'Jane'})

    def test_a_query_keeps_them_so_the_field_is_visible(self):
        # Hiding them made a record look like it has no fqdn field at
        # all, instead of an empty one
        self.assertEqual(SyncServiceNow.flatten_record(self.RECORD, keep_empty=True),
                         {'name': 'srv01', 'fqdn': '', 'os': '',
                          'assigned_to': 'Jane'})


class TestRecordHostnames(unittest.TestCase):
    """Tests for SyncServiceNow.record_hostnames"""

    def test_default_field_is_name(self):
        self.assertEqual(syncer().record_hostnames({'name': 'srv01'}), ['srv01'])

    def test_empty_hostname_field_falls_back_to_name(self):
        # get_account turns an empty custom field into False
        self.assertEqual(syncer(hostname_field=False).record_hostnames({'name': 'srv01'}),
                         ['srv01'])

    def test_record_without_the_field_has_no_hostname(self):
        self.assertEqual(syncer(hostname_field='fqdn').record_hostnames({'name': 'srv01'}), [])

    def test_rewrite_is_applied(self):
        labels = {'name': 'srv01'}
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value='srv01.example.com') as rewrite:
            self.assertEqual(
                syncer(rewrite_hostname='{{name}}.example.com').record_hostnames(labels),
                ['srv01.example.com'])
        rewrite.assert_called_once_with('srv01', '{{name}}.example.com', labels)

    def test_a_rewrite_rendering_a_list_names_several_hosts(self):
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value="['s1-srv01', 's1-rtr01']"):
            self.assertEqual(
                syncer(rewrite_hostname='{{ [HOSTNAME, ...] }}').record_hostnames(
                    {'name': 's1-srv01'}),
                ['s1-srv01', 's1-rtr01'])

    def test_a_rewrite_rendering_nothing_skips_the_record(self):
        with patch.object(snow.Host, 'rewrite_hostname', create=True, return_value=''):
            self.assertEqual(
                syncer(rewrite_hostname='{% if 0 %}x{% endif %}').record_hostnames(
                    {'name': 'srv01'}),
                [])


class TestImportOneRecordAsSeveralHosts(unittest.TestCase):
    """SyncServiceNow.import_hosts with a rewrite that renders a list"""

    def test_every_name_becomes_a_host_of_the_account(self):
        hosts = {}

        def get_host(name, create=True):  # pylint: disable=unused-argument
            return hosts.setdefault(name, Mock(name=name, **{'set_account.return_value': True}))

        instance = syncer(tables='cmdb_ci_server', id='acc1', name='SNOW',
                          rewrite_hostname='{{ [HOSTNAME, HOSTNAME + "-rtr"] }}')
        instance.log_details = []
        instance.get_table = lambda table, query=None, fields=None, **_: iter(
            [{'name': 's1', 'ip_address': '10.0.0.10'}])
        instance.flatten_record = dict
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value="['s1', 's1-rtr']"), \
             patch.object(snow.Host, 'get_host', create=True, side_effect=get_host):
            instance.import_hosts()

        self.assertEqual(sorted(hosts), ['s1', 's1-rtr'])
        for host in hosts.values():
            host.update_host.assert_called_once_with({'name': 's1', 'ip_address': '10.0.0.10'})
            host.set_account.assert_called_once_with(account_dict=instance.config)
            host.save.assert_called_once_with()


class TestReadPage(unittest.TestCase):
    """Tests for SyncServiceNow.read_page"""

    def _read(self, response):
        instance = syncer(username='u', password='p')
        instance.inner_request = lambda *args, **kwargs: response
        return instance.read_page('cmdb_ci_server', {})

    def test_records_are_returned(self):
        self.assertEqual(self._read(FakeResponse(payload={'result': [{'name': 'srv01'}]})),
                         [{'name': 'srv01'}])

    def test_the_remaining_quota_is_kept_for_the_query_view(self):
        instance = syncer(username='u', password='p')
        response = FakeResponse(payload={'result': []},
                                headers={'X-RateLimit-Remaining': '4711'})
        instance.inner_request = lambda *args, **kwargs: response
        instance.read_page('cmdb_ci_server', {})
        self.assertEqual(instance.last_rate_limit, {'X-RateLimit-Remaining': '4711'})

    def test_answer_without_json_names_the_url_and_the_answer(self):
        # A gateway with another context path answers with plain text
        with self.assertRaises(ServiceNowError) as caught:
            self._read(FakeResponse(status_code=404,
                                    text='No context-path matches the request URI'))
        self.assertIn('404', str(caught.exception))
        self.assertIn('/api/now/table/cmdb_ci_server', str(caught.exception))
        self.assertIn('No context-path matches', str(caught.exception))

    def test_invalid_login_is_named_and_keeps_the_answer(self):
        # The body is what tells a wrong password from a locked user
        with self.assertRaises(ServiceNowError) as caught:
            self._read(FakeResponse(status_code=401, text='User Not Authenticated'))
        self.assertIn('invalid login', str(caught.exception))
        self.assertIn('User Not Authenticated', str(caught.exception))

    def test_rate_limit_is_not_reported_as_invalid_login(self):
        with self.assertRaises(ServiceNowError) as caught:
            self._read(FakeResponse(status_code=429, text='Maximum request limit exceeded',
                                    headers={'X-RateLimit-Remaining': '0',
                                             'Retry-After': '60'}))
        message = str(caught.exception)
        self.assertIn('rate limiting', message)
        self.assertNotIn('invalid login', message)
        self.assertIn('Retry-After: 60', message)

    def test_a_throttling_gateway_answering_401_shows_its_headers(self):
        # Some gateways throttle with a 401 instead of a 429 — then the
        # headers are the only thing that says what really happened
        with self.assertRaises(ServiceNowError) as caught:
            self._read(FakeResponse(status_code=401, text='rate limit exceeded',
                                    headers={'X-RateLimit-Remaining': '0'}))
        self.assertIn('X-RateLimit-Remaining: 0', str(caught.exception))

    def test_error_of_the_instance_is_shown(self):
        with self.assertRaises(ServiceNowError) as caught:
            self._read(FakeResponse(status_code=400, payload={
                'error': {'message': 'Invalid table name', 'detail': 'no such table'}}))
        self.assertIn('Invalid table name', str(caught.exception))
        self.assertIn('no such table', str(caught.exception))


class TestFailedRequestDetails(unittest.TestCase):
    """Tests for the request shown along with a failed read in debug mode"""

    def _error(self, debug=True, environ=None, **config):
        instance = syncer(username='u', password='p', **config)
        instance.debug = debug
        instance.verify = True
        instance.inner_request = lambda *args, **kwargs: FakeResponse(
            status_code=403, text='Access denied')
        # Header and proxy values are rendered, which the bootstrap stubs
        with patch.dict('os.environ', environ or {}, clear=True), \
                patch('application.modules.plugin.render_jinja',
                      side_effect=lambda value: value), \
                self.assertRaises(ServiceNowError) as caught:
            instance.read_page('cmdb_ci_server', {'sysparm_limit': 5})
        return str(caught.exception)

    def test_without_debug_only_the_error_is_shown(self):
        self.assertNotIn('Request:', self._error(debug=False))

    def test_url_with_parameters_and_headers_are_shown(self):
        message = self._error(custom_headers='X-Tenant: muc | X-API-Key: abc123')
        self.assertIn('Request: GET https://instance.service-now.com/api/now/table/'
                      'cmdb_ci_server?sysparm_limit=5', message)
        self.assertIn('Header: X-Tenant: muc', message)
        self.assertIn('Header: Accept: application/json', message)

    def test_secret_headers_are_masked(self):
        message = self._error(custom_headers='X-Client-Secret: s3cr3t')
        self.assertIn('Header: X-Client-Secret: ***REDACTED*** (6 chars)', message)
        self.assertNotIn('s3cr3t', message)

    def test_proxy_of_the_account_is_shown_without_its_password(self):
        message = self._error(http_proxy='http://user:pw@proxy.example.com:3128')
        self.assertIn("Proxy: http://proxy.example.com:3128 (user 'user', password set) "
                      "from the account", message)
        self.assertNotIn(':pw@', message)

    def test_proxy_of_the_environment_is_named_as_such(self):
        message = self._error(environ={'HTTPS_PROXY': 'http://env-proxy:8080'})
        self.assertIn('Proxy: http://env-proxy:8080 (no credentials) from the environment',
                      message)
        self.assertIn('Environment: HTTPS_PROXY=http://env-proxy:8080', message)

    def test_direct_account_skips_the_proxy_of_the_environment(self):
        message = self._error(http_proxy='direct',
                              environ={'HTTPS_PROXY': 'http://env-proxy:8080'})
        self.assertIn("Proxy: none, the account sets 'direct'", message)


class TestImportHosts(unittest.TestCase):
    """Tests for SyncServiceNow.import_hosts"""

    def test_account_without_a_table_says_so(self):
        # An empty custom field arrives as False and used to raise an
        # AttributeError deep inside the import instead
        instance = syncer(tables=False)
        instance.log_details = []
        with self.assertRaises(ServiceNowError) as caught:
            instance.import_hosts()
        self.assertIn("no table", str(caught.exception))

    def test_every_table_of_the_account_is_read(self):
        instance = syncer(tables='cmdb_ci_unix_server, cmdb_ci_db_instance')
        instance.log_details = []
        read = []
        instance.get_table = lambda table, query=None, fields=None, **_: read.append(table) or []
        instance.import_hosts()
        self.assertEqual(read, ['cmdb_ci_unix_server', 'cmdb_ci_db_instance'])

    @staticmethod
    def _import_record(record, **config):
        """
        The labels import_hosts stores per hostname, read from an
        instance that answers with the asked fields only, empty when
        the record has no value
        """
        instance = syncer(tables='cmdb_ci', name='SNOW', **config)
        instance.log_details = []
        instance.read_page = lambda table, params: [
            {key: record.get(key, '') for key in snow.split_tables(params['sysparm_fields'])}
        ] if params.get('sysparm_offset', 0) == 0 else []
        stored = {}

        def get_host(name, create=True):  # pylint: disable=unused-argument
            host = Mock(name=name, **{'set_account.return_value': True})
            host.update_host.side_effect = lambda labels: stored.__setitem__(name, labels)
            return host

        def rewrite(old_name, template, attributes):
            return jinja2.Template(template).render(HOSTNAME=old_name, **attributes)

        with patch.object(snow.Host, 'get_host', create=True, side_effect=get_host), \
             patch.object(snow.Host, 'rewrite_hostname', create=True, side_effect=rewrite):
            instance.import_hosts()
        return stored

    def test_fields_naming_the_host_are_read_without_being_listed(self):
        # Without the hostname field, or a field the rewrite reads, every
        # record came back nameless and the import skipped them all
        record = {'name': 'srv01', 'fqdn': 'srv01.example.com', 'location': 'R1'}
        self.assertEqual(
            self._import_record(record, hostname_field='fqdn', sysparm_fields='name, location'),
            {'srv01.example.com': {'name': 'srv01', 'location': 'R1'}})
        self.assertEqual(
            self._import_record(record, hostname_field='fqdn', sysparm_fields='fqdn,location',
                                rewrite_hostname='{{ name }}.example.org'),
            {'srv01.example.org': {'fqdn': 'srv01.example.com', 'location': 'R1'}})


class TestQueryTable(unittest.TestCase):
    """Query Table reads one table or several"""

    def test_the_records_of_every_table_come_together(self):
        instance = syncer()
        asked = []

        def read_page(table, params):
            asked.append((table, params['sysparm_limit']))
            return [{'name': f'{table}-srv'}]
        instance.read_page = read_page
        result = instance.query_table('cmdb_ci_linux_server, cmdb_ci_win_server', limit=5)
        self.assertEqual(asked, [('cmdb_ci_linux_server', 5), ('cmdb_ci_win_server', 5)])
        self.assertEqual([(x['table'], x['hostname']) for x in result['records']],
                         [('cmdb_ci_linux_server', 'cmdb_ci_linux_server-srv'),
                          ('cmdb_ci_win_server', 'cmdb_ci_win_server-srv')])
        self.assertEqual(result['urls'], [
            'https://instance.service-now.com/api/now/table/cmdb_ci_linux_server',
            'https://instance.service-now.com/api/now/table/cmdb_ci_win_server'])

    def test_the_sys_id_comes_along_outside_the_field_list(self):
        # The relations of a record are read by its sys_id
        instance = syncer(username='u', password='p', sysparm_fields='name')

        def answer(*_args, params=None, **_kwargs):
            fields = params['sysparm_fields'].split(',')
            return FakeResponse(payload={'result': [
                {key: value for key, value in {'name': 'srv01', 'sys_id': 'a1'}.items()
                 if key in fields}]})
        instance.inner_request = answer
        record = instance.query_table('cmdb_ci_linux_server')['records'][0]
        self.assertEqual(record['sys_id'], 'a1')
        self.assertEqual(record['labels'], {'name': 'srv01'})


class TestPaging(unittest.TestCase):
    """sysparm_limit pages a table, an empty one reads it in one request"""

    def _pages(self, pages, **config):
        instance = syncer(**config)
        sent = []

        def read_page(_table, params):
            sent.append(dict(params))
            return pages[len(sent) - 1]
        instance.read_page = read_page
        return list(instance.get_table('cmdb_ci_server')), sent

    def test_a_limit_pages_through_the_table(self):
        records, sent = self._pages([[{}, {}], [{}]], sysparm_limit='2')
        self.assertEqual(len(records), 3)
        self.assertEqual([(x['sysparm_limit'], x['sysparm_offset']) for x in sent],
                         [(2, 0), (2, 2)])

    def test_an_empty_limit_is_not_sent(self):
        for empty in ('', False, '0'):
            records, sent = self._pages([[{}, {}, {}]], sysparm_limit=empty)
            self.assertEqual(len(records), 3)
            self.assertEqual(len(sent), 1)
            self.assertNotIn('sysparm_limit', sent[0])
            self.assertNotIn('sysparm_offset', sent[0])

    def test_an_account_without_the_field_keeps_1000(self):
        self.assertEqual(syncer().page_size(), 1000)


class TestCompareHosts(unittest.TestCase):
    """Tests for SyncServiceNow.compare_hosts"""

    def _compare(self, records, hostnames, **config):
        instance = syncer(**config)
        asked = []

        def get_table(_table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            asked.append(fields)
            return records
        instance.get_table = get_table
        return instance.compare_hosts('cmdb_ci', hostnames), asked

    def test_several_tables_are_compared_together(self):
        instance = syncer()
        read = {'cmdb_ci_linux_server': [{'name': 'srv01', 'sys_class_name': 'linux'}],
                'cmdb_ci_win_server': [{'name': 'srv02', 'sys_class_name': 'win'}]}
        instance.get_table = lambda table, query=None, fields=None, **_: read[table]
        result = instance.compare_hosts('cmdb_ci_linux_server, cmdb_ci_win_server',
                                        ['srv01', 'srv02'])
        self.assertEqual(result['records'], 2)
        self.assertEqual(self._names(result['matched']), ['srv01', 'srv02'])
        self.assertEqual(len(result['urls']), 2)

    @staticmethod
    def _names(entries):
        return [x['name'] for x in entries]

    def test_names_are_compared_without_case(self):
        result, _ = self._compare([{'name': 'SRV01'}, {'name': 'srv02'}, {'name': ''}],
                                   ['srv01', 'srv03'])
        self.assertEqual(result['records'], 3)
        self.assertEqual(result['unnamed'], 1)
        self.assertEqual(self._names(result['matched']), ['srv01'])
        self.assertEqual(self._names(result['missing_in_snow']), ['srv03'])
        self.assertEqual(self._names(result['missing_in_syncer']), ['srv02'])

    def test_only_the_hostname_field_the_class_and_the_sys_id_are_read(self):
        _, asked = self._compare([], [], hostname_field='fqdn')
        self.assertEqual(asked, ['fqdn,sys_class_name,sys_id'])

    def test_a_rewrite_keeps_the_fields_of_the_account(self):
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value='srv01.example.com'):
            result, asked = self._compare([{'name': 'srv01'}], ['srv01.example.com'],
                                          rewrite_hostname='{{ HOSTNAME }}.example.com')
        self.assertEqual(asked, [None])
        self.assertEqual(self._names(result['matched']), ['srv01.example.com'])

    def test_a_rewrite_adds_the_class_to_the_fields_of_the_account(self):
        with patch.object(snow.Host, 'rewrite_hostname', create=True, return_value='srv01'):
            _, asked = self._compare([], [], rewrite_hostname='{{ HOSTNAME }}',
                                     sysparm_fields='name, fqdn')
            self.assertEqual(asked, ['name, fqdn,sys_class_name,sys_id'])
            _, asked = self._compare([], [], rewrite_hostname='{{ HOSTNAME }}',
                                     sysparm_fields='name,sys_class_name,sys_id')
            self.assertEqual(asked, ['name,sys_class_name,sys_id'])

    def test_names_carry_their_class(self):
        result, _ = self._compare(
            [{'name': 'srv01', 'sys_class_name': 'Linux Server'},
             {'name': 'srv02', 'sys_class_name': 'Linux Server'},
             {'name': 'SRV02', 'sys_class_name': 'Server'},
             {'name': 'pc01', 'sys_class_name': 'Computer'},
             {'name': 'x01'}],
            ['srv01', 'srv03'])
        def names(entries):
            return [(x['name'], x['class']) for x in entries]
        self.assertEqual(names(result['matched']), [('srv01', 'Linux Server')])
        self.assertEqual(names(result['missing_in_snow']), [('srv03', '')])
        # Grouped by class, a name of several classes names them all
        self.assertEqual(names(result['missing_in_syncer']),
                         [('x01', ''), ('pc01', 'Computer'),
                          ('srv02', 'Linux Server, Server')])

    def test_classes_count_names_with_and_without_host(self):
        result, _ = self._compare(
            [{'name': 'srv01', 'sys_class_name': 'Linux Server'},
             {'name': 'srv02', 'sys_class_name': 'Linux Server'},
             {'name': 'srv03', 'sys_class_name': 'Linux Server'},
             {'name': 'pc01', 'sys_class_name': 'Computer'},
             {'name': 'win01', 'sys_class_name': 'Windows Server'}],
            ['srv01', 'win01'])
        self.assertEqual([(x['class'], x['matched'], x['extra'], x['total'])
                          for x in result['by_class']], [
            ('Linux Server', 1, 2, 3),
            ('Computer', 0, 1, 1),
            ('Windows Server', 1, 0, 1),
        ])
        # The names of a class, the ones with a Syncer host first
        self.assertEqual(result['by_class'][0]['names'], [
            {'name': 'srv01', 'host': True},
            {'name': 'srv02', 'host': False},
            {'name': 'srv03', 'host': False}])

    def test_the_classes_come_with_id_and_name(self):
        def both(value, display):
            return {'value': value, 'display_value': display}
        records = [
            {'name': both('srv01', 'srv01'),
             'sys_class_name': both('cmdb_ci_linux_server', 'Linux Server')},
            {'name': both('srv02', 'srv02'),
             'sys_class_name': both('cmdb_ci_linux_server', 'Linux Server')},
            {'name': both('srv03', 'srv03'),
             'sys_class_name': both('cmdb_ci_win_server', 'Windows Server')}]
        instance = syncer()
        asked = []

        def get_table(_table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            asked.append(display)
            return records
        instance.get_table = get_table
        result = instance.compare_hosts('cmdb_ci', ['srv01'])
        self.assertEqual(asked, ['all'])
        self.assertEqual(result['params']['sysparm_display_value'], 'all')
        self.assertEqual([(x['class'], x['label'], x['total']) for x in result['by_class']],
                         [('cmdb_ci_linux_server', 'Linux Server', 2),
                          ('cmdb_ci_win_server', 'Windows Server', 1)])
        self.assertEqual([(x['name'], x['class']) for x in result['matched']],
                         [('srv01', 'Linux Server')])

    def test_raw_values_name_the_host_when_the_account_reads_them(self):
        instance = syncer(sysparm_display_value='false', hostname_field='cmdb_ci')
        instance.get_table = lambda table, query=None, fields=None, **_: [
            {'cmdb_ci': {'value': 'abc123', 'display_value': 'srv01'}}]
        result = instance.compare_hosts('cmdb_ci', [])
        self.assertEqual([x['name'] for x in result['missing_in_syncer']], ['abc123'])

    def test_names_keep_table_and_sys_id_of_their_records(self):
        result, _ = self._compare([{'name': 'srv01', 'sys_id': 'a1'},
                                   {'name': 'SRV01', 'sys_id': 'a2'}], ['srv01'])
        self.assertEqual(result['matched'][0]['records'],
                         [{'table': 'cmdb_ci', 'sys_id': 'a1'},
                          {'table': 'cmdb_ci', 'sys_id': 'a2'}])

    def test_another_domain_is_noted_on_both_sides(self):
        result, _ = self._compare([{'name': 'srv01.example.org', 'sys_id': 'a1'}],
                                  ['srv01.example.com'])
        missing = result['missing_in_snow'][0]
        self.assertEqual(missing['note'], 'Other domain in ServiceNow: srv01.example.org')
        self.assertEqual(missing['records'], [{'table': 'cmdb_ci', 'sys_id': 'a1'}])
        self.assertEqual(result['missing_in_syncer'][0]['note'],
                         'Other domain in the Syncer: srv01.example.com')

    def test_the_comparison_reads_nothing_outside_the_query(self):
        result, asked = self._compare([], ['srv01'], sysparm_query='monitor=true')
        self.assertEqual(len(asked), 1)
        self.assertEqual(result['missing_in_snow'][0]['note'], '')


class TestNoteOutsideQuery(unittest.TestCase):
    """Tests for note_outside_query"""

    def test_hosts_outside_the_query_are_noted_with_its_fields(self):
        instance = syncer(sysparm_query='monitor=true^ORDERBYname')
        asked = []

        def get_table(_table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            asked.append((query, fields))
            return [{'name': 'srv02', 'monitor': 'false', 'sys_id': 'b2'},
                    {'name': 'srv03.example.org', 'monitor': '', 'sys_id': 'b3'}]
        instance.get_table = get_table
        missing = [{'name': x, 'note': '', 'records': []} for x in ('srv02', 'srv03', 'srv04')]
        missing.append({'name': 'srv05', 'note': 'Other domain', 'records': []})
        snow.note_outside_query(instance, 'cmdb_ci', missing)
        self.assertEqual(asked, [('nameSTARTSWITHsrv02^ORnameSTARTSWITHsrv03'
                                  '^ORnameSTARTSWITHsrv04',
                                  'name,sys_class_name,sys_id,monitor')])
        notes = {x['name']: (x['note'], x['records']) for x in missing}
        self.assertEqual(notes, {
            'srv02': ('Outside the query: monitor=false',
                      [{'table': 'cmdb_ci', 'sys_id': 'b2'}]),
            'srv03': ('Outside the query as srv03.example.org: monitor=',
                      [{'table': 'cmdb_ci', 'sys_id': 'b3'}]),
            'srv04': ('', []),
            'srv05': ('Other domain', [])})


class TestQueryFields(unittest.TestCase):
    """Tests for query_fields"""

    def test_the_tested_fields_of_a_query(self):
        self.assertEqual(snow.query_fields(
            'monitor=true^ORlocation.name=X^NQoperational_status!=2^monitor=1'
            '^ORDERBYDESCname'),
            ['monitor', 'location.name', 'operational_status'])
        self.assertEqual(snow.query_fields(''), [])


class TestGetRecord(unittest.TestCase):
    """Tests for get_record"""

    def test_every_field_of_one_record(self):
        instance = syncer()
        sent = []

        def read_page(table, params):
            sent.append((table, params))
            return [{'name': 'srv01', 'monitor': None}]
        instance.read_page = read_page
        self.assertEqual(snow.get_record(instance, 'cmdb_ci', 'a1'),
                         {'name': 'srv01', 'monitor': ''})
        self.assertEqual(sent[0][1]['sysparm_query'], 'sys_id=a1')
        self.assertNotIn('sysparm_fields', sent[0][1])


class TestInventorizeTables(unittest.TestCase):
    """Tests for parse_inventorize_tables"""

    def test_pairs_are_read(self):
        self.assertEqual(
            parse_inventorize_tables(
                'cmdb_ci_network_adapter:cmdb_ci, cmdb_ci_db_instance:used_for'),
            [('cmdb_ci_network_adapter', 'cmdb_ci'),
             ('cmdb_ci_db_instance', 'used_for')])

    def test_nothing_configured(self):
        self.assertEqual(parse_inventorize_tables(''), [])
        # An empty custom field arrives as False
        self.assertEqual(parse_inventorize_tables(False), [])

    def test_a_typo_is_not_swallowed(self):
        # Skipping it would drop a whole table without a word
        with self.assertRaises(ServiceNowError) as caught:
            parse_inventorize_tables('cmdb_ci_network_adapter')
        self.assertIn('table:field', str(caught.exception))


class TestRecordHosts(unittest.TestCase):
    """Tests for SyncServiceNow.record_hosts"""

    def test_the_reference_field_names_the_host(self):
        self.assertEqual(
            syncer().record_hosts({'name': 'eth0', 'cmdb_ci': 'srv01'}, 'cmdb_ci'),
            ['srv01'])

    def test_a_record_without_the_reference_has_no_host(self):
        self.assertEqual(syncer().record_hosts({'name': 'eth0'}, 'cmdb_ci'), [])

    def test_the_rewrite_is_applied(self):
        labels = {'name': 'eth0', 'cmdb_ci': 'srv01'}
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value='srv01.example.com') as rewrite:
            self.assertEqual(
                syncer(inventorize_rewrite_parent='{{HOSTNAME}}.example.com')
                .record_hosts(labels, 'cmdb_ci'),
                ['srv01.example.com'])
        rewrite.assert_called_once_with('srv01', '{{HOSTNAME}}.example.com', labels)

    @staticmethod
    def _with_relations(*relations):
        instance = syncer()
        instance.get_table = lambda table, query=None, fields=None, **_: iter(
            [{'parent': parent, 'child': child, 'type': 'Contains::Contained by'}
             for parent, child in relations])
        return instance

    def test_the_relationship_table_finds_the_host(self):
        instance = self._with_relations(('LDOM-S02-ORA', 'ldom-s02'))
        self.assertEqual(instance.record_hosts({'name': 'LDOM-S02-ORA'}, 'rel'),
                         ['ldom-s02'])

    def test_a_record_related_to_two_hosts_lands_on_both(self):
        instance = self._with_relations(('cluster-db', 'srv02'), ('cluster-db', 'srv01'))
        self.assertEqual(instance.record_hosts({'name': 'cluster-db'}, 'rel'),
                         ['srv01', 'srv02'])

    def test_a_record_without_a_relation_has_no_host(self):
        instance = self._with_relations(('LDOM-S02-ORA', 'ldom-s02'))
        self.assertEqual(instance.record_hosts({'name': 'lonely'}, 'rel'), [])


class TestRecordRelations(unittest.TestCase):
    """The relations of one CI for the query view"""

    @staticmethod
    def _end(sys_id, name, cls, label):
        return ({'value': sys_id, 'display_value': name},
                {'value': cls, 'display_value': label})

    def test_the_other_ci_of_either_end_is_named(self):
        own = self._end('a1', 'srv01', 'cmdb_ci_linux_server', 'Linux Server')
        app = self._end('b2', 'db01', 'cmdb_ci_db_instance', 'Database Instance')
        rack = self._end('c3', 'rack01', 'cmdb_ci_rack', 'Rack')
        result = [
            {'type': {'value': 't1', 'display_value': 'Runs on::Runs'},
             'parent': app[0], 'child': own[0],
             'parent.sys_class_name': app[1], 'child.sys_class_name': own[1]},
            {'type': {'value': 't2', 'display_value': 'Contains::Contained by'},
             'parent': own[0], 'child': rack[0],
             'parent.sys_class_name': own[1], 'child.sys_class_name': rack[1]},
        ]
        instance = syncer(username='u', password='p',
                          inventorize_relation_types='Runs on::Runs')
        instance.inner_request = lambda *args, **kwargs: FakeResponse(
            payload={'result': result})
        self.assertEqual(record_relations(instance, 'a1'), [
            {'type': 'Contains::Contained by', 'direction': 'child', 'name': 'rack01',
             'sys_id': 'c3', 'class': 'cmdb_ci_rack', 'class_label': 'Rack',
             'inventorized': False},
            {'type': 'Runs on::Runs', 'direction': 'parent', 'name': 'db01',
             'sys_id': 'b2', 'class': 'cmdb_ci_db_instance',
             'class_label': 'Database Instance', 'inventorized': True},
        ])


class TestRelationIndex(unittest.TestCase):
    """Tests for the relationship table read"""

    RELATIONS = [
        {'parent': 'LDOM-S02-ORA', 'child': 'ldom-s02', 'type': 'Contains::Contained by'},
        {'parent': 'VISMAN', 'child': 'ldom-s14', 'type': 'Contains::Contained by'},
        {'parent': '', 'child': 'ldom-s14', 'type': 'Contains::Contained by'},
    ]

    def test_both_directions_are_indexed(self):
        # Whether the host is the parent or the child depends on the
        # relation type, so neither side may be the only one indexed
        instance = syncer()
        instance.get_table = lambda table, query=None, fields=None, **_: iter(self.RELATIONS)
        index = instance.relation_index()
        self.assertEqual(index['ldom-s02-ora'], {'ldom-s02'})
        self.assertEqual(index['ldom-s02'], {'LDOM-S02-ORA'})

    def test_a_half_empty_relation_is_ignored(self):
        instance = syncer()
        instance.get_table = lambda table, query=None, fields=None, **_: iter(self.RELATIONS)
        self.assertEqual(len(instance.relation_index()), 4)

    def test_the_table_is_read_once_per_inventorized_table(self):
        instance = syncer()
        reads = []
        instance.get_table = lambda table, query=None, fields=None, **_: \
            reads.append(table) or iter(self.RELATIONS)
        instance.relation_index('cmdb_ci_db_instance')
        instance.relation_index('cmdb_ci_db_instance')
        self.assertEqual(reads, ['cmdb_rel_ci'])

    def test_the_class_of_the_table_narrows_the_read(self):
        # Only a relation with that class on one of its ends can ever be
        # looked up, so the rest must not be read at all
        self.assertEqual(
            syncer().relation_query('cmdb_ci_db_instance'),
            'child.sys_class_nameINSTANCEOFcmdb_ci_db_instance'
            '^ORparent.sys_class_nameINSTANCEOFcmdb_ci_db_instance')

    def test_the_types_and_the_class_narrow_it_together(self):
        instance = syncer(inventorize_relation_types='Contains::Contained by')
        self.assertEqual(
            instance.relation_query('cmdb_ci_cluster'),
            'type.nameINContains::Contained by'
            '^child.sys_class_nameINSTANCEOFcmdb_ci_cluster'
            '^ORparent.sys_class_nameINSTANCEOFcmdb_ci_cluster')

    def test_an_empty_answer_falls_back_to_the_whole_table(self):
        # An instance that does not answer the narrowed query the way it
        # is meant to would leave every record without a host
        instance = syncer()
        queries = []

        def read(table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            queries.append(query)
            return iter(self.RELATIONS if len(queries) > 1 else [])

        instance.get_table = read
        index = instance.relation_index('cmdb_ci_db_instance')
        self.assertEqual(queries, ['child.sys_class_nameINSTANCEOFcmdb_ci_db_instance'
                                   '^ORparent.sys_class_nameINSTANCEOFcmdb_ci_db_instance', ''])
        self.assertEqual(index['ldom-s02'], {'LDOM-S02-ORA'})

    def test_the_fallback_read_is_shared_by_every_table(self):
        # The unnarrowed read is the expensive one, so two tables both
        # falling back to it must not page through the whole table twice
        instance = syncer()
        queries = []

        def read(table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            queries.append(query)
            return iter([] if query else self.RELATIONS)

        instance.get_table = read
        instance.relation_index('cmdb_ci_db_instance')
        instance.relation_index('cmdb_ci_appl')
        self.assertEqual(queries.count(''), 1)

    def test_without_types_the_whole_table_is_read(self):
        self.assertEqual(syncer().relation_query(), '')


class TestInventorizeData(unittest.TestCase):
    """Tests for SyncServiceNow.inventorize_data"""

    ADAPTERS = [
        {'name': 'eth0', 'ip_address': '10.0.0.1', 'cmdb_ci': 'srv01'},
        {'name': 'eth1', 'ip_address': '10.0.0.2', 'cmdb_ci': 'srv01'},
        {'name': 'eth0', 'ip_address': '10.0.0.3', 'cmdb_ci': 'srv02'},
        {'name': 'orphan', 'ip_address': '10.0.0.4'},
    ]

    def _run(self, **config):
        instance = syncer(inventorize_key='snow',
                          inventorize_tables='cmdb_ci_network_adapter:cmdb_ci',
                          **config)
        instance.log_details = []
        instance.get_table = lambda table, query=None, fields=None, **_: iter(self.ADAPTERS)
        with patch.object(snow, 'run_inventory') as run:
            instance.inventorize_data()
        return run

    def test_records_are_grouped_under_their_host(self):
        run = self._run()
        config, objects = run.call_args[0]
        self.assertEqual(run.call_args[1], {'sub_key': 'cmdb_ci_network_adapter'})
        self.assertEqual(config['inventorize_key'], 'snow')
        self.assertEqual(dict(objects), {
            'srv01': {'0_name': 'eth0', '0_ip_address': '10.0.0.1', '0_cmdb_ci': 'srv01',
                      '1_name': 'eth1', '1_ip_address': '10.0.0.2', '1_cmdb_ci': 'srv01'},
            'srv02': {'0_name': 'eth0', '0_ip_address': '10.0.0.3', '0_cmdb_ci': 'srv02'},
        })

    def test_the_relations_are_read_before_the_table(self):
        # Both reads run under a spinner, and rich allows only one live
        # display at a time — so the lazy read may not happen inside the
        # spinner of the table
        instance = syncer(inventorize_key='snow',
                          inventorize_tables='cmdb_ci_db_instance:rel')
        instance.log_details = []
        reads = []
        instance.get_table = lambda table, query=None, fields=None, **_: \
            reads.append(table) or iter([])
        with patch.object(snow, 'run_inventory'):
            instance.inventorize_data()
        self.assertEqual(reads[-1], 'cmdb_ci_db_instance')
        self.assertNotIn('cmdb_ci_db_instance', reads[:-1])

    def test_a_table_can_be_matched_through_the_relationship_table(self):
        instance = syncer(inventorize_key='snow',
                          inventorize_tables='cmdb_ci_db_instance:rel')
        instance.log_details = []
        tables = {
            'cmdb_rel_ci': [{'parent': 'LDOM-S02-ORA', 'child': 'ldom-s02',
                             'type': 'Contains::Contained by'}],
            'cmdb_ci_db_instance': [{'name': 'LDOM-S02-ORA', 'version': '19c'}],
        }
        instance.get_table = lambda table, query=None, fields=None, **_: iter(tables[table])
        with patch.object(snow, 'run_inventory') as run:
            instance.inventorize_data()
        _config, objects = run.call_args[0]
        self.assertEqual(dict(objects),
                         {'ldom-s02': {'0_name': 'LDOM-S02-ORA', '0_version': '19c'}})

    def test_records_without_a_ci_are_counted_not_logged_one_by_one(self):
        # One log entry per skipped record let the log of a run against
        # a large instance grow without an end
        instance = syncer(inventorize_key='snow',
                          inventorize_tables='cmdb_ci_network_adapter:cmdb_ci')
        instance.log_details = []
        instance.get_table = lambda table, query=None, fields=None, **_: iter(self.ADAPTERS)
        with patch.object(snow, 'run_inventory'):
            instance.inventorize_data()
        self.assertIn(('cmdb_ci_network_adapter_records_without_ci', 1),
                      instance.log_details)

    def test_the_import_hostname_rewrite_is_not_applied_a_second_time(self):
        # run_inventory would rewrite the parent name with the labels of
        # a child record, which does not carry the server's fields
        config, _objects = self._run(rewrite_hostname='{{fqdn}}').call_args[0]
        self.assertEqual(config['rewrite_hostname'], '')

    def test_an_account_without_a_key_says_so(self):
        instance = syncer(inventorize_tables='cmdb_ci_network_adapter:cmdb_ci')
        instance.log_details = []
        with self.assertRaises(ServiceNowError) as caught:
            instance.inventorize_data()
        self.assertIn('inventorize_key', str(caught.exception))

    def test_an_account_without_a_table_says_so(self):
        instance = syncer(inventorize_key='snow')
        instance.log_details = []
        with self.assertRaises(ServiceNowError) as caught:
            instance.inventorize_data()
        self.assertIn('inventorize_tables', str(caught.exception))


class TestInventorizeQuery(unittest.TestCase):
    """The query an inventorized table is read with"""

    @staticmethod
    def _syncer(sys_ids=(), **config):
        instance = syncer(**config)
        instance._host_sys_ids = set(sys_ids)  # pylint: disable=protected-access
        return instance

    def test_the_read_is_narrowed_to_the_hosts_of_the_account(self):
        # The sys_id is what the reference really holds, so this asks
        # the exact question instead of guessing at the class hierarchy
        instance = self._syncer(sys_ids=['aaa', 'bbb'])
        self.assertEqual(instance.inventorize_queries('cmdb_ci'),
                         (['cmdb_ciINaaa,bbb'], True))

    def test_the_sys_ids_go_out_in_chunks(self):
        ids = [f'{x:032x}' for x in range(snow.SYS_ID_CHUNK + 1)]
        queries, derived = self._syncer(sys_ids=ids).inventorize_queries('cmdb_ci')
        self.assertTrue(derived)
        self.assertEqual(len(queries), 2)
        self.assertEqual(sorted(','.join(x.split('IN', 1)[1] for x in queries).split(',')),
                         sorted(ids))

    def test_the_account_query_wins_and_is_not_a_guess(self):
        instance = self._syncer(sys_ids=['aaa'], inventorize_query='install_status=1')
        self.assertEqual(instance.inventorize_queries('cmdb_ci'), (['install_status=1'], False))

    def test_a_relation_is_narrowed_on_the_relationship_table(self):
        self.assertEqual(self._syncer(sys_ids=['aaa']).inventorize_queries('rel'),
                         ([''], False))

    def test_hosts_imported_without_a_sys_id_cannot_be_asked_for(self):
        self.assertEqual(self._syncer().inventorize_queries('cmdb_ci'), ([''], False))

    def test_the_import_query_and_fields_stay_out_of_the_read(self):
        # They belong to the table imported as hosts; a field list of it
        # would drop the very field the matcher needs
        instance = self._syncer(sys_ids=['aaa'], inventorize_key='snow',
                                sysparm_query='operational_status=1',
                                sysparm_fields='name,sys_id',
                                inventorize_tables='cmdb_ci_network_adapter:cmdb_ci')
        instance.log_details = []
        calls = []

        def read(table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            calls.append((query, fields))
            return iter([{'name': 'eth0', 'cmdb_ci': 'srv01'}])

        instance.get_table = read
        with patch.object(snow, 'run_inventory'):
            instance.inventorize_data()
        self.assertEqual(calls, [('cmdb_ciINaaa', '')])

    def test_a_derived_query_that_finds_nothing_gives_way(self):
        instance = self._syncer(sys_ids=['aaa'], inventorize_key='snow',
                                inventorize_tables='cmdb_ci_network_adapter:cmdb_ci')
        instance.log_details = []
        queries = []

        def read(table, query=None, fields=None, display=None):  # pylint: disable=unused-argument
            queries.append(query)
            return iter([] if len(queries) == 1 else [{'name': 'eth0', 'cmdb_ci': 'srv01'}])

        instance.get_table = read
        with patch.object(snow, 'run_inventory') as run:
            instance.inventorize_data()
        self.assertEqual(queries, ['cmdb_ciINaaa', ''])
        self.assertEqual(dict(run.call_args[0][1]),
                         {'srv01': {'0_name': 'eth0', '0_cmdb_ci': 'srv01'}})


class TestDropUnknownHosts(unittest.TestCase):
    """A named CI the Syncer has no host for is dropped before the write"""

    @staticmethod
    def _drop(instance, grouped, known):
        """The real method, with the database answering `known`"""
        instance.log_details = []
        with patch.object(snow.Host, 'objects', create=True) as objects:
            objects.return_value.distinct.return_value = known
            return SyncServiceNow.drop_unknown_hosts(instance, grouped,
                                                     'cmdb_ci_network_adapter')

    def test_only_the_hosts_the_syncer_has_are_kept(self):
        self.assertEqual(
            self._drop(syncer(), {'srv01': [{}], 'iphone-se': [{}]}, ['srv01']),
            {'srv01': [{}]})

    def test_a_lowercased_host_still_counts_as_known(self):
        self.assertEqual(self._drop(syncer(), {'SRV01': [{}]}, ['srv01']), {'SRV01': [{}]})

    def test_the_dropped_ones_are_counted(self):
        instance = syncer()
        self._drop(instance, {'srv01': [], 'iphone-se': []}, ['srv01'])
        self.assertIn(('cmdb_ci_network_adapter_ci_without_host', 1), instance.log_details)

    def test_a_domain_match_cannot_be_looked_up_exactly(self):
        grouped = {'srv01': [{}]}
        instance = syncer(inventorize_match_by_domain=True)
        with patch.object(snow.Host, 'objects', create=True) as objects:
            self.assertEqual(
                SyncServiceNow.drop_unknown_hosts(instance, grouped, 'a_table'), grouped)
            objects.assert_not_called()


class TestHostLookup(unittest.TestCase):
    """The referenced CI name is resolved to the host it became"""

    def test_the_label_lookup_finds_the_renamed_host(self):
        # The relation names the CI, the import created the host with
        # the domain appended
        instance = syncer(hosts={'ldom-s02': ['ldom-s02.munich-airport.de']})
        instance.get_table = lambda table, query=None, fields=None, **_: iter(
            [{'parent': 'LDOM-S02-ORA', 'child': 'ldom-s02',
              'type': 'Contains::Contained by'}])
        self.assertEqual(instance.record_hosts({'name': 'LDOM-S02-ORA'}, 'rel'),
                         ['ldom-s02.munich-airport.de'])

    def test_a_ci_imported_as_several_hosts_finds_all_of_them(self):
        instance = syncer(hosts={'s1': ['s1', 's1-rtr']})
        self.assertEqual(
            instance.record_hosts({'name': 'eth0', 'cmdb_ci': 's1'}, 'cmdb_ci'),
            ['s1', 's1-rtr'])

    def test_it_works_for_a_reference_field_too(self):
        instance = syncer(hosts={'srv01': ['srv01.example.com']})
        self.assertEqual(
            instance.record_hosts({'name': 'eth0', 'cmdb_ci': 'srv01'}, 'cmdb_ci'),
            ['srv01.example.com'])

    def test_an_unknown_ci_keeps_its_name(self):
        # run_inventory then reports the host as unknown
        self.assertEqual(
            syncer().record_hosts({'name': 'eth0', 'cmdb_ci': 'srv01'}, 'cmdb_ci'),
            ['srv01'])

    def test_the_rewrite_only_applies_to_an_unknown_ci(self):
        instance = syncer(hosts={'srv01': ['srv01.example.com']},
                          inventorize_rewrite_parent='{{HOSTNAME}}.wrong.example.com')
        with patch.object(snow.Host, 'rewrite_hostname', create=True,
                          return_value='srv02.wrong.example.com') as rewrite:
            self.assertEqual(
                instance.record_hosts({'name': 'eth0', 'cmdb_ci': 'srv01'}, 'cmdb_ci'),
                ['srv01.example.com'])
            rewrite.assert_not_called()
            self.assertEqual(
                instance.record_hosts({'name': 'eth1', 'cmdb_ci': 'srv02'}, 'cmdb_ci'),
                ['srv02.wrong.example.com'])
