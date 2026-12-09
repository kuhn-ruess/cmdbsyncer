"""
CronJobs
"""
import os
import signal
from datetime import datetime, timedelta
import click
from mongoengine.errors import DoesNotExist

from application import app, cron_register, log
from application.enterprise import run_hook
from application.helpers import crontab
from application.helpers.get_account import account_overrides
from application.helpers.run_lock import (pid_alive as _pid_alive,
                                          process_start as _process_start)
from application.helpers.task_status import take_task_failure
from application.modules.debug import ColorCodes as CC
from application.models.config import Config
from application.models.cron import (CronStats, CronGroup, job_account,
                                    job_account_id)


def _missing_account_message(task):
    """A job whose Account was never imported keeps an id that matches no
    Account. Say so plainly instead of letting the raw dereference error
    reach the run log."""
    return (f"Task '{task.name}': the assigned account no longer exists "
            f"(id {job_account_id(task)}). Edit the cron group and pick a "
            f"valid account.")


def _run_task(task, config=None):
    """Run one task of a group, raises when it failed.
    `config` adds or replaces keys of the task's account for this run."""
    take_task_failure()
    account = job_account(task)
    if account:
        with account_overrides(account.name, config):
            cron_register[task.command](account=account.name)
    elif job_account_id(task):
        raise ValueError(_missing_account_message(task))
    else:
        cron_register[task.command]()
    if (failure := take_task_failure()) is not None:
        raise failure


class GroupTimeout(BaseException):
    """
    The group ran longer than its maximum runtime. A BaseException, so the
    broad ``except Exception`` of a job can't swallow it.
    """


# Seconds per minute of the maximum runtime, a module value for the tests
SECONDS_PER_MINUTE = 60


def _raise_timeout(_signum, _frame):
    raise GroupTimeout()


def _start_timer(job):
    """
    Raise GroupTimeout in the running task once the group's maximum runtime
    is over. A task blocked on a dead connection is interrupted that way,
    and the remaining groups still run.
    """
    if not job.max_runtime_minutes:
        return
    signal.signal(signal.SIGALRM, _raise_timeout)
    signal.setitimer(signal.ITIMER_REAL, job.max_runtime_minutes * SECONDS_PER_MINUTE)


def _stop_timer():
    signal.setitimer(signal.ITIMER_REAL, 0)


def _pid_reused(stats):
    """
    Whether the PID of the lock now belongs to a process that started after
    the run, as after a container restart, where PIDs count up from 1 again.
    The runner itself starts before it writes last_start.
    """
    if not stats.last_start:
        return False
    started = _process_start(stats.pid)
    return started is not None and started > stats.last_start + timedelta(seconds=2)


def _reset_stale_lock(stats):
    """
    A previous run crashed (OOM, kill -9, container restart) before it could
    release `is_running`. Reset the lock when the recorded PID no longer
    exists on this host (the runner is always local), or belongs to a
    process started after the run.
    """
    if not stats.is_running:
        return
    if _pid_alive(stats.pid) and not _pid_reused(stats):
        return
    stats.is_running = False
    stats.failure = True
    message = (f"{datetime.now()}: Stale lock cleared "
               f"(pid {stats.pid} no longer running the group)")
    stats.last_message = message
    stats.all_messages = f"{stats.all_messages or ''}{message}\n"
    stats.last_ended = datetime.now()
    stats.pid = None
    stats.save()
    log.log("Cron stale lock cleared", source="cron",
            details=[('Group', stats.group), ('Message', message)])

@app.cli.group(name='cron')
def _cli_cron():
    """Cronjob Runner"""


def _register_dynamic_tasks():
    """
    Tasks that exist once per database record, like one per backup
    configuration, are registered from the database. The web interface
    does that when it mounts its views, the CLI has none, so a cron run
    asks for them here. A no-op without such tasks.
    """
    run_hook('register_cron_tasks')

def get_stats(group):
    """
    Return Stats Object
    """
    try:
        return CronStats.objects.get(group=group)
    except DoesNotExist:
        new = CronStats()
        new.group = group
        new.next_run = None
        new.last_start = None
        return new


def _hour_in_window(t_from, t_to, hour):
    """
    Whether hour lies in the window of a group. A start after the end
    means the window runs over midnight: 22 to 4 is 22:00 until 03:59.
    """
    if t_from <= t_to:
        return t_from <= hour < t_to
    return hour >= t_from or hour < t_to


def calc_next_run(job, last_start, was_outdated=False):
    """
    Calculate next run of Job
    """
    now = datetime.now()
    current_hour = now.hour

    t_from = int(job.timerange_from)
    t_to = int(job.timerange_to)


    in_window = _hour_in_window(t_from, t_to, current_hour)

    if not last_start and in_window:
        # Job is currently and range, but was never started
        return now - timedelta(minutes=1)


    if in_window:
        # We are in Timerange, but job was running already,
        # so add minutes to the next interval
        minutes = False
        hours = False
        days = False
        if job.custom_interval_in_minutes:
            minutes = job.custom_interval_in_minutes
        else:
            interval = job.interval
            if interval == '10min':
                minutes = 10
            elif interval == 'hour':
                hours = 1
            elif interval == 'daily':
                days = 1

        if minutes:
            return last_start + timedelta(minutes=minutes)
        if days:
            return last_start + timedelta(days=days)
        if hours:
            return last_start + timedelta(hours=hours)
    else:
        # We are not in Timerange, set the next run to the next start of it.
        # A window over midnight ends in the morning and starts again today.
        next_run = now.replace(hour=t_from, minute=0)
        if not was_outdated and next_run <= now:
            next_run += timedelta(days=1)
        return next_run
    return now

def in_timerange(job):
    """
    Check if Job is in timerange to run
    """
    now = datetime.now()
    return _hour_in_window(int(job.timerange_from), int(job.timerange_to), now.hour)


@_cli_cron.command('force_run_group')
@click.argument("group_name")
def run_job(group_name):
    """
    Run Given Group directly
    Raise on errors
    """
    _register_dynamic_tasks()
    try:
        job = CronGroup.objects.get(enabled=True, name=group_name)
        for task in job.jobs:
            print(f"{CC.UNDERLINE}{CC.OKBLUE}Task: {task.name} {CC.ENDC}")
            _run_task(task)
    except DoesNotExist:
        print("Group does not exist")

@_cli_cron.command('run_jobs')
def jobs():  # pylint: disable=too-many-branches,too-many-statements
    """
    Run all configured Jobs
    """
    Config.objects().update(set__last_cron_pass=datetime.now())
    _register_dynamic_tasks()
    checked = 0
    started = []
    # Groups triggered by a webhook, the API or Run go first, so they
    # don't wait behind long scheduled groups. The order stays otherwise.
    for job in sorted(CronGroup.objects(enabled=True).order_by('sort_field'),
                      key=lambda group: not (group.run_once_next or group.run_once_configs)):
        checked += 1
        stats = get_stats(job.name)
        _reset_stale_lock(stats)
        now = datetime.now()

        force_run = False
        run_configs = [{}]
        if not stats.next_run:
            stats.next_run = calc_next_run(job, stats.last_start)
            stats.save()

        # Checked before run_once_next is taken: a run requested while the
        # group is busy has to stay set for a later pass.
        if stats.is_running:
            continue

        next_run = stats.next_run

        if job.run_once_next or job.run_once_configs:
            # Manualy trigger job just one time
            next_run = now
            force_run = True
            # Taken atomically, a trigger arriving now waits for the next pass
            taken = CronGroup.objects(id=job.id).modify(
                set__run_once_next=False, set__run_once_configs=[])
            if not taken.run_once_next:
                run_configs = taken.run_once_configs

        if next_run > now + timedelta(minutes=1):
            continue
        if not force_run and not in_timerange(job):
            stats.next_run = calc_next_run(job, stats.last_start, was_outdated=True)
            stats.save()
            continue

        started.append(job.name)
        print('-------------------------------------------------------------')
        print(f"{CC.HEADER} Running Group {job.name} {CC.ENDC}")
        stats.is_running = True
        stats.last_start = now
        was_failing = stats.failure
        stats.failure = False
        stats.pid = os.getpid()
        stats.last_message = f"{now}: Started Job: {job.name} (PID: {os.getpid()})"
        stats.all_messages = f"{now}: Started Job: {job.name} (PID: {os.getpid()})\n"
        stats.save()

        group_failure = False
        try:
            _start_timer(job)
            for run_config, task in [(config, task) for config in run_configs
                                     for task in job.jobs]:
                now = datetime.now()
                print(f"{CC.UNDERLINE}{CC.OKBLUE}Task: {task.name} {CC.ENDC}")
                stats.last_message = \
                    f"{now}: Started Task: {task.name} (PID: {os.getpid()})"
                stats.all_messages += \
                    f"{now}: Started Task: {task.name} {run_config or ''} (PID: {os.getpid()})\n"
                stats.save()
                try:
                    _run_task(task, run_config)
                except Exception as exp:  # pylint: disable=broad-except
                    group_failure = True
                    stats.failure = True
                    stats.last_message = str(exp)
                    stats.all_messages += f"{exp}\n"
                    stats.save()
                    log.log("Failed Cron Group", source="cron",
                            details=[('Group', job.name),
                                     ('Task', task.name),
                                     ('Exception', exp)])
                    if not job.continue_on_error:
                        # Preserve original behaviour: first failure stops
                        # the remaining tasks in this group.
                        break
        except GroupTimeout:
            group_failure = True
            stats.failure = True
            stats.last_message = (f"{datetime.now()}: Aborted after the maximum "
                                  f"runtime of {job.max_runtime_minutes} minutes")
            stats.all_messages += f"{stats.last_message}\n"
            print(f"{CC.FAIL}{stats.last_message}{CC.ENDC}")
        except KeyboardInterrupt as exp:
            group_failure = True
            stats.failure = True
            stats.last_message = str(exp)
            stats.all_messages += f"{exp}\n"
            log.log("Failed Cron Group", source="cron",
                    details=[('Group', job.name), ('Exception', exp)])
            raise
        finally:
            _stop_timer()
            stats.last_ended = datetime.now()
            if not group_failure:
                stats.last_success_at = stats.last_ended
            if not force_run:
                # Do not touch next runtime if job was triggered Manualy
                stats.next_run = calc_next_run(job, stats.last_start)
            stats.is_running = False
            stats.pid = None
            stats.save()

            # Surface result to the syncer Log so notification rules
            # with source_type=log can pick it up.
            if group_failure:
                log.log(
                    f"Cron group '{job.name}' failed: "
                    f"{stats.last_message or 'See Audit / Log view'}",
                    source='cron',
                    details=[('error', stats.last_message or '')],
                )
            elif was_failing:
                log.log(
                    f"Cron group '{job.name}' recovered",
                    source='cron',
                )

    # One record per pass, including the passes where nothing was due.
    # Without it a quiet stream is ambiguous: a scheduler that stopped
    # firing looks exactly like a schedule with nothing to do. It goes to
    # the log pipeline only; in the Log view it would bury the real
    # entries, and the start page reads last_cron_pass instead.
    if started:
        message = f"Cron pass: started {', '.join(started)}"
    else:
        message = f"Cron pass: nothing due ({checked} groups checked)"
    log.stream(message, source="cron",
            details=[('groups_checked', checked),
                     ('groups_started', len(started))])


@_cli_cron.command('install')
@click.option('--interval', default=5, show_default=True, type=click.IntRange(1, 59),
              help="Minutes between two runs of run_jobs")
@click.option('--print', 'print_only', is_flag=True,
              help="Only print the crontab line, change nothing")
@click.option('--allow-root', is_flag=True,
              help="Install it for root anyway; the jobs run plugins and templates")
@click.option('--debug', is_flag=True)
def install(interval, print_only, allow_root, debug):  # pylint: disable=unused-argument
    """
    Add the crontab entry that starts run_jobs to the crontab of the
    current user. Run it as the user the Syncer runs as.

    Example: cmdbsyncer cron install --interval 5
    """
    directory = crontab.config_dir()
    if not directory:
        print(f"{CC.FAIL}No local_config.py found, run "
              f"'cmdbsyncer sys self_configure' first{CC.ENDC}")
        raise SystemExit(1)
    line = crontab.cron_line(interval, directory, crontab.syncer_binary())
    if print_only:
        print(line)
        return

    if os.geteuid() == 0 and not allow_root:
        print(f"{CC.FAIL}Refusing to install the cron job for root. Run it as the "
              f"Syncer user (e.g. sudo -iu cmdbsyncer), or pass --allow-root{CC.ENDC}")
        raise SystemExit(1)

    try:
        current = crontab.read_crontab()
        if existing := crontab.existing_entry(current):
            print(f"{CC.WARNING}The crontab already runs run_jobs, nothing changed:{CC.ENDC}")
            print(f"  {existing}")
            return
        crontab.write_crontab(crontab.with_entry(current, line))
    except crontab.CrontabError as error:
        print(f"{CC.FAIL}{error}{CC.ENDC}")
        raise SystemExit(1) from error
    print(f"{CC.OKGREEN}Cron job installed, every {interval} minutes:{CC.ENDC}")
    print(f"  {line}")
