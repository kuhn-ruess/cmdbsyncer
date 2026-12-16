"""
Event Driven Ansible against the real web application

Creates an event rule through its form, gives two hosts the Checkmk agent
output the rule matches on and lets the sender run with the request to
the event stream replaced: one host must send its event exactly once,
the other none, and the history must show it. The streak of that event
must show up as repeating in the REST API the Checkmk check reads, and
resolve once the host no longer matches.
"""
import unittest

from tests.test_web_requests_smoke import LOGIN
from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


EDA_FLOW = LOGIN + r'''
import base64
from unittest.mock import Mock
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda.models import EdaEventLog, EdaEventRule
from application.plugins.eda.sender import EdaSender

check('/admin/edaeventrule/', 200)
check('/admin/edaeventlog/', 200)
check('/admin/module_overview_event_driven_ansible/', 200)
body = check('/admin/account/new/?type=eda', 200).get_data(as_text=True)
if 'auth_prefix' not in body:
    fail('the EDA account form does not offer auth_prefix')
form = '/admin/edaeventrule/new/'
check(form, 200)
check(form, 302, method='post', data={
    'csrf_token': csrf(form),
    'name': 'Register TLS',
    'condition_typ': 'all',
    'sort_field': '0',
    'enabled': 'y',
    'conditions-0-match_type': 'tag',
    'conditions-0-tag_match': 'equal',
    'conditions-0-tag': 'cmk_svc__check_mk_agent_output',
    'conditions-0-value_match': 'in',
    'conditions-0-value': 'TLS is not activated',
    'outcomes-0-event': 'register_agent_tls',
    'outcomes-0-extra_vars': 'os: "{{ os }}"\nport: 8000',
    'outcomes-0-resend_after_hours': '24',
})
eq(EdaEventRule.objects(name='Register TLS').count(), 1, 'saved rules')
check('/admin/edaeventrule/', 200)

account = Account(name='eda', type='eda', enabled=True,
                  address='https://eda.example.com/hook')
account.set_password('tok')
account.save()

for name, output in (('srv01', 'TLS is not activated on monitored host'),
                     ('srv02', 'Version: 2.3.0')):
    host = Host.get_host(name)
    host.update_host({'os': 'linux'})
    host.update_inventory('cmk_svc', {'check_mk_agent_output': output})
    host.save()

from requests import Response
answer = Response()
answer.status_code, answer.reason, answer._content = 200, 'OK', b'{"queued": true}'
answer.headers['X-Request-Id'] = 'req-1'
sender = EdaSender('eda')
sender.inner_request = Mock(return_value=answer)
eq(sender.send_events()['sent'], 1, 'events sent')
kwargs = sender.inner_request.call_args.kwargs
eq(kwargs['json']['hostname'], 'srv01', 'host of the event')
entry = EdaEventLog.objects.get(hostname='srv01')
eq((entry.url, entry.response), ('https://eda.example.com/hook',
   'HTTP 200 OK\nX-Request-Id: req-1\n\n{"queued": true}'), 'url and answer in the history')
eq(kwargs['json']['vars'], {'os': 'linux', 'port': 8000}, 'vars of the event')
eq(kwargs['headers']['Authorization'], 'Bearer tok', 'token header')

again = EdaSender('eda')
again.inner_request = Mock()
eq(again.send_events()['skipped'], 1, 'events skipped on the second run')
eq(again.inner_request.called, False, 'request on the second run')

eq(EdaEventLog.objects(status='success').count(), 1, 'history entries')
check('/admin/edaeventlog/', 200)

from application.plugins.eda.models import EdaEventState
streak = EdaEventState.objects.get(hostname='srv01')
eq((streak.sends, streak.state, streak.resolved_at), (1, 'pending', None), 'open streak')
check('/admin/edaeventstate/', 200)
check(f'/admin/edaeventstate/details/?id={streak.id}', 200)

monitor = User(email='monitor@example.com', name='monitor', api_roles=['syncer'])
monitor.set_password('monitor-password')
monitor.save()
api_auth = {'Authorization': 'Basic '
            + base64.b64encode(b'monitor:monitor-password').decode()}
summary = check('/api/v1/syncer/eda?min_sends=1', 200, headers=api_auth).json['result']
eq((summary['repeating'], summary['repeating_hosts'], summary['events_24h']), (1, 1, 1),
   'API counters')
eq(summary['offenders'][0]['hostname'], 'srv01', 'offender')
eq(summary['accounts'][0]['account'], 'eda', 'account of the counters')
eq(check('/api/v1/syncer/eda', 200, headers=api_auth).json['result']['repeating'], 0,
   'repeating below the default threshold')

host = Host.objects.get(hostname='srv01')
host.update_inventory('cmk_svc', {'check_mk_agent_output': 'Version: 2.3.0'})
host.save()
fixed = EdaSender('eda')
fixed.inner_request = Mock()
fixed.send_events()
streak.reload()
eq((streak.state, streak.resolved_at is not None), ('resolved', True), 'resolved streak')
eq(check('/api/v1/syncer/eda?min_sends=1', 200, headers=api_auth).json['result']['repeating'],
   0, 'repeating after the fix')
print('EDA_FLOW_OK')
'''


TEST_EVENT = LOGIN + r'''
import json
from unittest.mock import Mock, patch
from requests import Response
from application.models.account import Account
from application.plugins.eda.models import EdaEventLog
from application.plugins.eda.sender import EdaSender

account = Account(name='eda', type='eda', enabled=True,
                  address='https://eda.example.com/hook')
account.set_password('secret-tok')
account.save()

page = '/admin/eda_test_event/'
payload = json.dumps({'event': 'test', 'url': '{{ACCOUNT:eda:address}}',
                      'token': '{{ACCOUNT:eda:password}}', 'loop': '{{ item }}'})
check(page, 200, method='post', data={
    'csrf_token': csrf(page), 'account': 'eda', 'payload': payload, 'action': 'save'})
body = check(page + '?account=eda', 200).get_data(as_text=True)
if 'ACCOUNT:eda:password' not in body:
    fail('the saved payload is not filled in again')

answer = Response()
answer.status_code, answer.reason, answer._content = 200, 'OK', b'ok'
post = Mock(return_value=answer)
with patch.object(EdaSender, 'inner_request', post):
    body = check(page, 200, method='post', data={
        'csrf_token': csrf(page), 'account': 'eda', 'payload': payload,
        'action': 'send'}).get_data(as_text=True)
eq(post.call_args.kwargs['json'], {'event': 'test', 'url': 'https://eda.example.com/hook',
                                    'token': 'secret-tok', 'loop': '{{ item }}'},
   'sent payload')
logged = EdaEventLog.objects.get(rule_name='Test Event').payload
if 'secret-tok' in logged or 'secret-tok' in body:
    fail('the account password shows in the history or on the page')
print('TEST_EVENT_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaTestEvent(unittest.TestCase):
    """Send Test Event page"""

    def test_saved_payload_and_account_references(self):
        """Saved payload comes back, references resolve, the secret stays hidden."""
        result = run_against_app(TEST_EVENT, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('TEST_EVENT_OK', result.stdout)


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaFlow(unittest.TestCase):
    """Rule form, matching and sending work together."""

    def test_event_is_sent_once(self):
        """One matching host, one event, not repeated on the next run."""
        result = run_against_app(EDA_FLOW, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('EDA_FLOW_OK', result.stdout)


RULE_SECRET = LOGIN + r'''
import json
from unittest.mock import Mock
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda.models import EdaEventAction, EdaEventLog, EdaEventRule
from application.plugins.eda.sender import EdaSender

for name, secret in (('eda', 'tok'), ('cmk', 'cmk-secret')):
    account = Account(name=name, type='eda', enabled=True,
                      address='https://' + name + '.example.com/hook')
    account.set_password(secret)
    account.save()
EdaEventRule(name='Deploy', condition_typ='anyway', enabled=True, outcomes=[
    EdaEventAction(event='deploy',
                   extra_vars='secret: "{{ACCOUNT:cmk:password}}"\nhost: "{{ HOSTNAME }}"'),
]).save()
Host.get_host('srv01').save()

sender = EdaSender('eda')
sender.inner_request = Mock(return_value=Mock(status_code=200, text='ok'))
eq(sender.send_events()['sent'], 1, 'events sent')
eq(sender.inner_request.call_args.kwargs['json']['vars'],
   {'secret': 'cmk-secret', 'host': 'srv01'}, 'sent vars')
logged = json.loads(EdaEventLog.objects.get(hostname='srv01').payload)
eq(logged['vars'], {'secret': '********', 'host': 'srv01'}, 'vars in the history')
print('RULE_SECRET_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaRuleSecret(unittest.TestCase):
    """Account secrets in a rule reach the event, not the history"""

    def test_history_masks_account_secret(self):
        """The event carries the password, the history the placeholder."""
        result = run_against_app(RULE_SECRET, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('RULE_SECRET_OK', result.stdout)


OWN_PAYLOAD = LOGIN + r"""
import json
from unittest.mock import Mock
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda.models import EdaEventLog
from application.plugins.eda.sender import EdaSender

for name, secret in (('eda', 'tok'), ('cmk', 'cmk-secret')):
    account = Account(name=name, type='eda', enabled=True, username='automation',
                      address='https://' + name + '.example.com')
    account.set_password(secret)
    account.save()

form = '/admin/edaeventrule/new/'
check(form, 302, method='post', data={
    'csrf_token': csrf(form),
    'name': 'Deploy',
    'condition_typ': 'anyway',
    'sort_field': '0',
    'enabled': 'y',
    'outcomes-0-event': 'deploy',
    'outcomes-0-payload': (
        'action: deploy\n'
        'checkmk_automation_secret: "{{ACCOUNT:cmk:password}}"\n'
        'checkmk_server_url: "{{ACCOUNT:cmk:address}}"\n'
        'cmk_register_hostname: "{{ HOSTNAME }}"\n'
        'cmk_register_tls_server: "{{ cmk_site_address(cmk__site) }}"\n'
        "cmk_register_tls: {{ 'TLS is not' in cmk_svc__check_mk_agent_output }}\n"
        "cmk_register_bakery: {{ 'updater is not' in cmk_svc__check_mk_agent_output }}\n"),
    'outcomes-0-resend_after_hours': '24',
})
from application.plugins.checkmk.models import CheckmkSettings, CheckmkSite
settings = CheckmkSettings(name='default').save()
for site_name, server, enabled in (('remote1', 'mon01.example.com', True),
                                   ('remote1', 'mon-old.example.com', False)):
    CheckmkSite(name=site_name, server_address=server, settings_master=settings,
                enabled=enabled).save()
host = Host.get_host('srv01')
host.update_inventory('cmk_svc', {'check_mk_agent_output': 'TLS is not activated'})
host.update_inventory('cmk', {'site': 'remote1'})
host.save()

sender = EdaSender('eda')
sender.inner_request = Mock(return_value=Mock(status_code=200, text='ok'))
eq(sender.send_events()['sent'], 1, 'events sent')
eq(sender.inner_request.call_args.kwargs['json'], {
    'action': 'deploy', 'checkmk_automation_secret': 'cmk-secret',
    'checkmk_server_url': 'https://cmk.example.com', 'cmk_register_hostname': 'srv01',
    'cmk_register_tls_server': 'mon01.example.com',
    'cmk_register_tls': True, 'cmk_register_bakery': False}, 'sent payload')
logged = json.loads(EdaEventLog.objects.get(hostname='srv01').payload)
eq(logged['checkmk_automation_secret'], '********', 'secret in the history')
check('/admin/edaeventrule/', 200)
print('OWN_PAYLOAD_OK')
"""


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaOwnPayload(unittest.TestCase):
    """An outcome with its own payload sends it as the whole body"""

    def test_own_payload_sent_as_is(self):
        """Top level keys, Jinja flags and account references as written."""
        result = run_against_app(OWN_PAYLOAD, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('OWN_PAYLOAD_OK', result.stdout)


BROKEN_JINJA = LOGIN + r"""
from unittest.mock import Mock
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda.models import EdaEventAction, EdaEventLog, EdaEventRule
from application.plugins.eda.sender import EdaSender

account = Account(name='eda', type='eda', enabled=True, address='https://eda.example.com')
account.set_password('tok')
account.save()
EdaEventRule(name='Deploy', condition_typ='anyway', enabled=True, outcomes=[
    EdaEventAction(event='deploy', payload='action: deploy\ngroup: "{{ tenant }"'),
]).save()
Host.get_host('srv01').save()

sender = EdaSender('eda')
sender.inner_request = Mock(return_value=Mock(status_code=200, text='ok'))
eq(sender.send_events()['failed'], 1, 'failed events')
eq(sender.inner_request.called, False, 'request with the broken payload')
eq('syntax' in EdaEventLog.objects.get(hostname='srv01').response, True,
   'reason in the history')
print('BROKEN_JINJA_OK')
"""


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaBrokenJinja(unittest.TestCase):
    """A payload whose Jinja does not compile is not sent empty"""

    def test_syntax_error_fails_the_event(self):
        """The event fails with the reason instead of going out as {}."""
        result = run_against_app(BROKEN_JINJA, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('BROKEN_JINJA_OK', result.stdout)


FORCE = LOGIN + r"""
from unittest.mock import Mock, patch
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda import send_events
from application.plugins.eda.models import EdaEventAction, EdaEventLog, EdaEventRule
from application.plugins.eda.sender import EdaSender

account = Account(name='eda', type='eda', enabled=True, address='https://eda.example.com')
account.set_password('tok')
account.save()
EdaEventRule(name='Deploy', condition_typ='anyway', enabled=True, outcomes=[
    EdaEventAction(event='deploy', payload='action: deploy'),
]).save()
Host.get_host('srv01').save()

post = Mock(return_value=Mock(status_code=200, text='ok'))
with patch.object(EdaSender, 'inner_request', post), patch('builtins.print'):
    send_events('eda')
    send_events('eda')
    eq(post.call_count, 1, 'sends without force')
    send_events('eda', force=True)
eq(post.call_count, 2, 'sends with force')
eq(EdaEventLog.objects(hostname='srv01').count(), 2, 'history entries')
print('FORCE_OK')
"""


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaForce(unittest.TestCase):
    """--force sends what the resend time holds back"""

    def test_force_sends_again(self):
        """A second run skips the event, a forced one sends it."""
        result = run_against_app(FORCE, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('FORCE_OK', result.stdout)


ONE_HOST = LOGIN + r"""
from unittest.mock import Mock, patch
from application.models.account import Account
from application.models.host import Host
from application.plugins.eda import send_events
from application.plugins.eda.models import EdaEventAction, EdaEventRule, EdaEventState
from application.plugins.eda.sender import EdaSender

account = Account(name='eda', type='eda', enabled=True, address='https://eda.example.com')
account.set_password('tok')
account.save()
EdaEventRule(name='Deploy', condition_typ='anyway', enabled=True, outcomes=[
    EdaEventAction(event='deploy', payload='host: "{{ HOSTNAME }}"'),
]).save()
for name in ('srv01', 'srv02'):
    Host.get_host(name).save()

post = Mock(return_value=Mock(status_code=200, text='ok'))
with patch.object(EdaSender, 'inner_request', post), patch('builtins.print'):
    send_events('eda')
    eq(post.call_count, 2, 'sends of the full run')
    send_events('eda', force=True, hostname='srv02')
eq(post.call_count, 3, 'sends with the host run')
eq(post.call_args.kwargs['json'], {'host': 'srv02'}, 'event of the host run')
eq(EdaEventState.objects(hostname='srv01').first().state, 'pending',
   'streak of the other host')
print('ONE_HOST_OK')
"""


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestEdaOneHost(unittest.TestCase):
    """--host sends the events of one host and leaves the others alone"""

    def test_one_host(self):
        """Only that host sends, the streak of another one stays open."""
        result = run_against_app(ONE_HOST, 'False')
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('ONE_HOST_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
