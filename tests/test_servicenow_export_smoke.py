"""
The ServiceNow export end to end: hosts and an Export Rule in the
database, export_hosts against an in-memory ServiceNow behind
requests. A CI found by an identifier keeps a correlation_id it has,
the sys_id goes into the inventory, a second run writes nothing and a
dry run neither. A quote in an attribute adds no field, and a dry run
with OAuth does not log the client secret.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
from unittest.mock import patch

import application.modules.plugin as plugin_module

import requests

from application.models.account import Account, CustomEntry
from application.models.host import Host
from application.plugins.servicenow import export_hosts
from application.plugins.servicenow.models import ServiceNowCustomAttributes, ServiceNowOutcome

account = Account(name='snow', type='servicenow', address='https://x.service-now.com',
                  username='api', enabled=True, custom_fields=[
                      CustomEntry(name='export_default_class', value='cmdb_ci_netgear'),
                      CustomEntry(name='export_identifier_fields',
                                  value='correlation_id,serial_number')])
account.set_password('secret')
account.save()
oauth = Account(name='snow-oauth', type='servicenow', address='https://x.service-now.com',
                enabled=True, custom_fields=[
                    CustomEntry(name='auth_type', value='oauth_client_credentials'),
                    CustomEntry(name='oauth_client_id', value='cid'),
                    CustomEntry(name='export_default_class', value='cmdb_ci_netgear')])
oauth.set_password('client-secret-value')
oauth.save()
Account(name='netbox', type='netbox', address='https://nb', enabled=True).save()

MODEL = "C9300', 'install_status': '7"
for name, serial, source in (('sw1', 'SN1', 'netbox'), ('sw2', 'SN2', 'netbox'),
                             ('sw3', 'SN3', 'netbox'), ('ci1', 'SN4', 'snow')):
    Host(hostname=name, source_account_name=source, source_account_id=source,
         labels={'serial': serial, 'site': 'Berlin',
                 **({'model': MODEL} if name == 'sw1' else {})}).save()

ServiceNowCustomAttributes(name='fields', condition_typ='anyway', enabled=True, outcomes=[
    ServiceNowOutcome(action='snow_field',
                      param="{'serial_number': '{{serial}}', 'location': '{{site}}'}")]).save()
# only sw1 has a model: the others get no model_number at all
ServiceNowCustomAttributes(name='model', condition_typ='anyway', enabled=True, outcomes=[
    ServiceNowOutcome(action='snow_field', param="{'model_number': '{{model}}'}")]).save()
ServiceNowCustomAttributes(name='list', condition_typ='anyway', enabled=True,
                           rule_source='list', list_source='hostname;serial\\nrow1;SN9\\n',
                           outcomes=[ServiceNowOutcome(action='snow_class',
                                                       param='cmdb_ci_ip_switch')]).save()

# sw2 belongs to SCCM, sw3 was created by hand
table = {'cmdb_ci_netgear': [
    {'sys_id': 'a2', 'name': 'sw2', 'serial_number': 'SN2', 'correlation_id': 'sccm-7',
     'location': 'Paris'},
    {'sys_id': 'a3', 'name': 'sw3', 'serial_number': 'SN3', 'correlation_id': '',
     'location': 'Berlin'}], 'cmdb_ci_ip_switch': []}
writes = []


class Answer:
    def __init__(self, payload):
        self.status_code, self.ok, self.headers, self.text = 200, True, {}, ''
        self.url, self.payload = 'https://x.service-now.com', payload

    def json(self):
        return self.payload


def fake_request(_session, method, url, **kwargs):
    if url.endswith('/oauth_token.do'):
        return Answer({'access_token': 'tok'})
    if kwargs.get('auth') is None and kwargs['headers'].get('Authorization') != 'Bearer tok':
        fail(f'{method} {url} without credentials')
    path = url.split('/api/now/table/')[1].split('/')
    records = table.setdefault(path[0], [])
    if method == 'get':
        field, _, value = kwargs['params']['sysparm_query'].partition('=')
        return Answer({'result': [x for x in records if x.get(field) == value]})
    writes.append((method, path[0], dict(kwargs['json'])))
    if method == 'post':
        records.append({'sys_id': f'new{len(writes)}', **kwargs['json']})
        return Answer({'result': {'sys_id': records[-1]['sys_id']}})
    record = next(x for x in records if x['sys_id'] == path[1])
    record.update(kwargs['json'])
    return Answer({'result': {'sys_id': record['sys_id']}})


with patch.object(requests.Session, 'request', fake_request):
    export_hosts('snow')
    eq(sorted(writes, key=repr), sorted([
        ('post', 'cmdb_ci_netgear', {'name': 'sw1', 'correlation_id': 'cmdbsyncer:snow:sw1',
                                     'serial_number': 'SN1', 'location': 'Berlin',
                                     'model_number': MODEL}),
        ('patch', 'cmdb_ci_netgear', {'location': 'Berlin'}),
        ('patch', 'cmdb_ci_netgear', {'correlation_id': 'cmdbsyncer:snow:sw3'}),
        ('post', 'cmdb_ci_ip_switch', {'name': 'row1',
                                       'correlation_id': 'cmdbsyncer:snow:row1'}),
    ], key=repr), 'writes of the first run')
    eq(table['cmdb_ci_netgear'][0]['correlation_id'], 'sccm-7', 'correlation_id of sw2')
    eq({x.hostname: x.inventory.get('snow_servicenow_sys_id') for x in Host.objects()},
       {'sw1': table['cmdb_ci_netgear'][2]['sys_id'], 'sw2': 'a2', 'sw3': 'a3', 'ci1': None},
       'sys_ids in the inventory')

    writes.clear()
    export_hosts('snow')
    eq(writes, [], 'writes of the second run')

    moved = Host.objects.get(hostname='sw1')
    moved.update_host({'serial': 'SN1', 'site': 'Rome'})
    moved.save()
    export_hosts('snow', dry_run=True)
    eq(writes, [], 'writes of a dry run')
    export_hosts('snow')
    eq(writes, [('patch', 'cmdb_ci_netgear', {'location': 'Rome'})], 'writes after a change')

    writes.clear()
    with patch.object(plugin_module, 'logger') as logger:
        export_hosts('snow-oauth', dry_run=True)
    eq(writes, [], 'writes of an OAuth dry run')
    logged = repr(logger.mock_calls)
    eq(('oauth_token.do' in logged, 'client-secret-value' in logged), (True, False),
       'token request logged, client secret not')
print('SERVICENOW_EXPORT_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class ServiceNowExportTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_export_hosts(self):
        """Creates, updates and leaves alone the CIs of hosts and list rows."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        self.assertIn('SERVICENOW_EXPORT_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
