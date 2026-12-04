"""
Data Quality Checks: count hosts and stop an export when a number is off.

The gate evaluates every enabled check. A check fails when its value is
below the minimum, above the maximum or changed by more percent than
allowed compared to the last run in which it passed. A check that can't
be computed (bad search syntax, database error) is an error and fails
the gate as well: a broken check must not wave an export through.
"""
import json
from datetime import datetime

from application import log
from application.models.data_quality_check import DataQualityCheck
from application.models.host import Host
from application.modules.search_parser import parse_search

LOG_SOURCE = "Data Quality Gate"


class DataQualityGateError(Exception):
    """At least one check failed, the following tasks must not run."""


def entry_count(value):
    """
    The number of entries in an attribute value. A list counts its
    items, a string holding a JSON list (as some imports store lists)
    counts the items of that list, any other non-empty value counts 1.
    """
    if value is None or value == '':
        return 0
    if isinstance(value, (list, tuple, set)):
        return len(value)
    if isinstance(value, str) and value.strip().startswith('['):
        try:
            parsed = json.loads(value)
        except ValueError:
            return 1
        if isinstance(parsed, list):
            return len(parsed)
    return 1


def _hosts(check):
    """The hosts the check covers, templates never included."""
    query = Host.objects(object_type__ne='template')
    if check.scope == 'hosts':
        query = query.filter(is_object=False)
    elif check.scope == 'objects':
        query = query.filter(is_object=True)
    if not check.include_archived:
        query = query.filter(deleted_at__exists=False)
    raw = parse_search(check.search)
    if raw:
        query = query.filter(__raw__=raw)
    return query


def compute_value(check):
    """The current value of the check, raises when it can't be computed."""
    hosts = _hosts(check)
    if check.kind != 'entries':
        return hosts.count()
    attribute = (check.attribute or '').strip()
    if not attribute:
        raise ValueError("No attribute set")
    total = 0
    for host in hosts.only('labels', 'inventory'):
        labels = host.labels or {}
        if attribute in labels:
            total += entry_count(labels[attribute])
        else:
            total += entry_count((host.inventory or {}).get(attribute))
    return total


def limit_problems(check, value):
    """Why the value is not accepted, empty when it is."""
    problems = []
    if check.minimum is not None and value < check.minimum:
        problems.append(f"below the minimum of {check.minimum}")
    if check.maximum is not None and value > check.maximum:
        problems.append(f"above the maximum of {check.maximum}")
    base = check.last_good_value
    if check.max_change_percent is not None and base is not None and value != base:
        if base == 0:
            problems.append(f"changed from 0 to {value}")
        else:
            change = abs(value - base) * 100.0 / base
            if change > check.max_change_percent:
                problems.append(f"changed by {change:.1f}% from {base}, "
                                f"more than {check.max_change_percent:g}%")
    return problems


def run_check(check, save=True):
    """
    Compute and judge one check. Returns (state, value, message), state
    is ok, failed or error. With ``save`` the result is stored and, when
    the check passed, the value becomes the base of the next change.
    """
    try:
        value = compute_value(check)
    except Exception as error:  # pylint: disable=broad-exception-caught
        state, value, message = 'error', None, f"Can't compute: {error}"
    else:
        problems = limit_problems(check, value)
        if problems:
            state, message = 'failed', f"{value}: {', '.join(problems)}"
        else:
            state, message = 'ok', str(value)
    if save:
        check.last_value = value
        check.last_state = state
        check.last_message = message
        check.last_run = datetime.utcnow()
        if state == 'ok':
            check.last_good_value = value
        check.save()
    return state, value, message


def run_gate(names=None):
    """
    Run the enabled checks, or the named ones, store their results and
    write a log entry. Returns the names of the checks that did not pass.
    """
    checks = DataQualityCheck.objects(enabled=True)
    if names:
        checks = DataQualityCheck.objects(name__in=list(names))
        missing = set(names) - {check.name for check in checks}
        if missing:
            raise DataQualityGateError(
                f"Unknown check(s): {', '.join(sorted(missing))}")
    failed = []
    details = []
    for check in checks.order_by('name'):
        state, _value, message = run_check(check)
        line = f"{check.name}: {message}"
        print(f"{state.upper():6} {line}")
        if state == 'ok':
            details.append(('info', line))
        else:
            failed.append(check.name)
            details.append(('error', line))
    if not details:
        print("No Data Quality Checks enabled")
        details.append(('info', "No Data Quality Checks enabled"))
    summary = (f"{len(failed)} of {len(details)} check(s) failed" if failed
               else "All checks passed")
    log.log(f"Data Quality Gate: {summary}", source=LOG_SOURCE, details=details)
    return failed


def gate_task():
    """Cron task: fails the cron group when a check did not pass."""
    failed = run_gate()
    if failed:
        raise DataQualityGateError(
            f"Data Quality Checks failed: {', '.join(failed)}")
