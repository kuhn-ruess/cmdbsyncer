"""
A group running longer than its maximum runtime is aborted and counts as
failed, and the groups after it still run in the same pass.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = '''
import time
from application import app, cron_register
from application.models.cron import CronGroup, CronStats, GroupEntry
from application.plugins import cron
from application.plugins.cron import jobs

cron.SECONDS_PER_MINUTE = 0.5
ran = []

def hanging_job():
    try:
        time.sleep(3600)
    except Exception:  # a broad except in a job must not swallow the abort
        pass
    ran.append('after the hang')

cron_register['t: hangs'] = hanging_job
cron_register['t: follows'] = lambda: ran.append('follows')

for sort, (name, command) in enumerate((('hangs', 't: hangs'), ('follows', 't: follows'))):
    CronGroup(name=name, interval='10min', enabled=True, run_once_next=True,
              sort_field=sort, max_runtime_minutes=1 if name == 'hangs' else None,
              jobs=[GroupEntry(name=command, command=command)]).save()

started = time.time()
app.test_cli_runner().invoke(jobs)
if time.time() - started > 30:
    fail('the hanging group was not aborted')

stats = CronStats.objects.get(group='hangs')
eq(stats.failure, True, 'failure of the aborted group')
eq(stats.is_running, False, 'the aborted group is not running')
eq('maximum runtime of 1 minutes' in stats.last_message, True, stats.last_message)
eq(ran, ['follows'], 'the next group ran, the hanging job did not go on')
eq(CronStats.objects.get(group='follows').failure, False, 'the next group is fine')
print('CRON_MAX_RUNTIME_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class CronMaxRuntimeTests(unittest.TestCase):
    """Runs SNIPPET against the booted app."""

    def test_hanging_group_is_aborted(self):
        """The hanging group fails after its maximum runtime, the next one runs."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-1500:]}\n{result.stderr[-1500:]}")
        self.assertIn('CRON_MAX_RUNTIME_OK', result.stdout)
