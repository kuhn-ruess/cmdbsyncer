"""
Data Quality Gate: the checks count the right hosts, a failed or broken
check makes the gate exit non-zero, and the change limit compares with
the last run the check passed.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import base64
from datetime import datetime

from application import app
from application.models.host import Host
from application.models.data_quality_check import DataQualityCheck
from application.plugins.data_quality import cli_gate
from application.helpers import data_quality_checks
from application.modules.search_parser import parse_search

def without_expr(node):
    # mongomock lacks $convert, used by the $expr branch that matches
    # non-string values; the plain regex branch stays.
    if isinstance(node, dict):
        return {key: without_expr(value) for key, value in node.items()}
    if isinstance(node, list):
        return [without_expr(item) for item in node
                if not (isinstance(item, dict) and '$expr' in item)]
    return node

data_quality_checks.parse_search = lambda text: without_expr(parse_search(text))

def host(name, **kwargs):
    entry = Host(hostname=name, **kwargs)
    entry.save()
    return entry

host('srv01', labels={'country': 'HU'},
     inventory={'snow__groups': '["Group A","Group B"]'})
host('srv02', labels={'country': 'DE'},
     inventory={'snow__groups': '["Group A"]'})
host('srv03', labels={'country': 'HU'})
host('obj01', is_object=True, object_type='application', labels={'country': 'HU'})
host('tpl01', is_object=True, object_type='template', labels={'country': 'HU'})
host('srv04', labels={'country': 'HU'}, deleted_at=datetime.utcnow())

total = DataQualityCheck(name='total', minimum=3)
total.save()
hu = DataQualityCheck(name='hu', search='l.country:HU', max_change_percent=50)
hu.save()
groups = DataQualityCheck(name='groups', search='i.snow__groups:*',
                          kind='entries', attribute='snow__groups')
groups.save()

def gate(*args):
    return app.test_cli_runner().invoke(cli_gate, list(args))

result = gate()
eq(result.exit_code, 0, f'gate with all checks inside their limits: {result.output}')
eq(DataQualityCheck.objects.get(name='total').last_value, 3,
   'hosts without objects, templates and archived hosts')
eq(DataQualityCheck.objects.get(name='hu').last_value, 2, 'hosts found by the search')
eq(DataQualityCheck.objects.get(name='groups').last_value, 3,
   'entries of the JSON lists added up')

# One HU host gone: 2 -> 1 is a change of 50%, allowed
Host.objects.get(hostname='srv03').delete()
eq(gate('--check', 'hu').exit_code, 0, 'change of exactly the limit')
# Another one gone: 1 -> 0 is a change of 100% from the last good value 1
Host.objects.get(hostname='srv01').delete()
result = gate('--check', 'hu')
eq(result.exit_code, 1, 'change above the limit fails the gate')
hu_check = DataQualityCheck.objects.get(name='hu')
eq((hu_check.last_state, hu_check.last_value, hu_check.last_good_value), ('failed', 0, 1),
   'a failed run keeps the base of the change limit')
# Still 0: compared with the last good value 1, not with the failed 0
eq(gate('--check', 'hu').exit_code, 1, 'a failed value does not become the base')

result = gate('--check', 'total')
eq(result.exit_code, 1, f'below the minimum fails the gate: {result.output}')

DataQualityCheck(name='broken', search='l.country:(').save()
result = gate('--check', 'broken')
eq(result.exit_code, 1, 'a check that cannot be computed fails the gate')
eq(DataQualityCheck.objects.get(name='broken').last_state, 'error', 'state of a broken check')

eq(gate('--check', 'missing').exit_code, 2, 'an unknown check name')

# API: the stored results, for the Checkmk special agent
auth = base64.b64encode(b'smoke@example.com:smoke-password').decode()
user = User.objects.get(email='smoke@example.com')
user.api_roles = ['all']
user.save()
response = check('/api/v1/syncer/data_quality', 200,
                 headers={'Authorization': f'Basic {auth}'})
states = {row['name']: (row['state'], row['value'])
          for row in response.get_json()['result']}
eq(states['hu'], ('failed', 0), 'API reports the stored result')
eq(states['groups'], ('ok', 3), 'API reports the entries sum')
print('DATA_QUALITY_GATE_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class DataQualityGateTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_gate(self):
        """Counts, limits, change base, broken checks and the API."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2500:]}\n{result.stderr[-2500:]}")
        self.assertIn('DATA_QUALITY_GATE_OK', result.stdout)
