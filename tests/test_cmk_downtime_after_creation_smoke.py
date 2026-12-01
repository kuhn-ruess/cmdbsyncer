"""
A downtime after the creation in Checkmk: the host export writes the time
it created a host into the inventory, a downtime rule with an age
condition on it and Every "Only Once" sets one downtime and not again.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import datetime
from unittest.mock import patch
from application.models.account import Account
from application.models.host import Host
from application.modules.rule.models import FullCondition
from application.plugins.checkmk.cmk2 import CMK2
from application.plugins.checkmk.inits import export_downtimes
from application.plugins.checkmk.models import CheckmkDowntimeRule, DowtimeRuleOutcome
from application.plugins.checkmk.syncer import SyncCMK2

account = Account(name='cmk', type='cmkv2', address='https://cmk.example.com',
                  username='automation', enabled=True)
account.set_password('secret')
account.save()

for name in ('srv01', 'srv02', 'srv03'):
    Host.get_host(name).save()

CheckmkDowntimeRule(name='new hosts', condition_typ='all', enabled=True, conditions=[
    FullCondition(match_type='tag', tag_match='equal', tag='checkmk__created',
                  value_match='newer_than', value='1d', tag_match_negate=False,
                  value_match_negate=False)], outcomes=[
    DowtimeRuleOutcome(start_day='today', every='once', start_time_h='0', start_time_m='0',
                       end_time_h='23', end_time_m='59', downtime_comment='New host',
                       start_day_template='', every_template='', offset_days='',
                       offset_days_template='', duration_h='')]).save()

posted = []

def fake_request(_self, url, method='GET', data=None, **_kwargs):
    """Checkmk without downtimes (an earlier one has ended), accepting every write"""
    if method == 'POST':
        posted.append((url, data))
    return {}, {}

def run_downtimes():
    posted.clear()
    export_downtimes('cmk')
    return [(data['host_name'], data['comment']) for url, data in posted if 'downtime' in url]

def create_in_checkmk(names, existing=()):
    syncer = SyncCMK2('cmk')
    syncer.console = print
    syncer.checkmk_hosts = {name: {} for name in existing}
    for name in names:
        syncer.create_or_update_host(name, '/', {}, [], {}, [], False, True, False)
    syncer.send_bulk_create_host(syncer.bulk_creates)

def created(name):
    return Host.objects.get(hostname=name).inventory.get('checkmk__created')

with patch.object(CMK2, '_probe_checkmk_version', return_value='2.4.0p1'), \\
        patch.object(CMK2, 'request', fake_request):
    # srv02 is already in Checkmk, the export only updates it
    create_in_checkmk(['srv01', 'srv02', 'srv03'], existing=['srv02'])
    eq(created('srv02'), None, 'creation time of a host already in Checkmk')
    two_days_ago = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) \\
            - datetime.timedelta(days=2)
    Host.objects(hostname='srv03').update(
        __raw__={'$set': {'inventory.checkmk__created': two_days_ago}})

    eq(run_downtimes(), [('srv01', 'New host')], 'first downtime run')
    eq(run_downtimes(), [], 'second downtime run')

    # Deleted in Checkmk and created again: the first creation time stays
    first = created('srv01')
    create_in_checkmk(['srv01'])
    eq(created('srv01'), first, 'creation time after srv01 was created again')
print('AFTER_CREATION_OK')
'''

INSTANT_SNIPPET = '''
import datetime
from unittest.mock import patch
from application.models.account import Account
from application.models.host import Host
from application.plugins.checkmk.cmk2 import CMK2
from application.plugins.checkmk.inits import export_downtimes
from application.plugins.checkmk.models import CheckmkDowntimeRule, DowtimeRuleOutcome

account = Account(name='cmk', type='cmkv2', address='https://cmk.example.com',
                  username='automation', enabled=True)
account.set_password('secret')
account.save()
Host.get_host('srv01').save()

CheckmkDowntimeRule(name='instant', condition_typ='anyway', enabled=True, outcomes=[
    DowtimeRuleOutcome(downtime_type='instant', instant_days='1', instant_hours='{{ 2 }}',
                       downtime_comment='New host', start_day_template='',
                       every_template='', offset_days='', offset_days_template='',
                       duration_h='', start_time_h='0', start_time_m='0', end_time_h='0',
                       end_time_m='0')]).save()

posted = []

def fake_request(_self, url, method='GET', data=None, **_kwargs):
    """Checkmk without downtimes (the first one has ended), accepting every write"""
    if method == 'POST':
        posted.append(data)
    return {}, {}

with patch.object(CMK2, '_probe_checkmk_version', return_value='2.4.0p1'), \\
        patch.object(CMK2, 'request', fake_request):
    before = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    export_downtimes('cmk')
    eq(len(posted), 1, 'downtimes of the first run')
    start = datetime.datetime.fromisoformat(posted[0]['start_time'])
    end = datetime.datetime.fromisoformat(posted[0]['end_time'])
    eq(before <= start <= before + datetime.timedelta(minutes=1), True, 'start is now')
    eq(end - start, datetime.timedelta(days=1, hours=2), 'length')
    export_downtimes('cmk')
    eq(len(posted), 1, 'downtimes after the second run')
print('INSTANT_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class DowntimeAfterCreationTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_new_host_gets_one_downtime(self):
        """New host one downtime, not again; existing host and old creation none"""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        self.assertIn('AFTER_CREATION_OK', result.stdout)

    def test_instant_downtime_once(self):
        """Instant downtime starts at the export with its length, not again"""
        result = run_against_app(INSTANT_SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        self.assertIn('INSTANT_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
