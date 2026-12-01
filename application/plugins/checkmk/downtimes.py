"""
Checkmk Downtime Sync
"""

import datetime
import calendar
import hashlib
import json
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn

from application.plugins.checkmk.cmk2 import CmkException, CMK2
from syncerapi.v1 import Host, cc, render_jinja

_weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

class CheckmkDowntimeSync(CMK2):
    """
    Sync Checkmk Downtimes
    """
    # Reset Log Details
    #log_details = []

    def __init__(self, account=False):
        super().__init__(account)
        # Run statistics for the final status line: without it a run where
        # every configured downtime already exists in Checkmk ends silently
        # and looks broken to the operator.
        self.dt_stats = {'created': 0, 'existing': 0, 'failed': 0}


    def ahead_days(self, offset):
        """
        Calculate how many times ahead we start
        """
        today = datetime.datetime.now()
        if offset:
            today = today + datetime.timedelta(days=offset)
        return [ today + datetime.timedelta(days=i)  for i in range(14) ]

    def calculate_downtime_days(self, start_day, every, offset):
        """
        Calculate the number of days for the downtime
        """
        ahead_days = self.ahead_days(offset)
        if every == "day":
            return ahead_days
        if every == "workday":
            return [ day for day in ahead_days if day.isoweekday() not in [6, 7] ]
        if every == "week":
            return [ day for day in ahead_days if _weekdays[day.weekday()] == start_day]
        return []

    # pylint: disable-next=too-many-locals
    def calculate_downtime_dates(self, start_day, every, offset):
        """
        Calculate configured day for a datime,
        like first of month
        """
        if offset:
            # Wrap around the week so e.g. fri+3 rolls into mon instead
            # of raising IndexError (configured offsets go up to 7 days).
            start_day = _weekdays[(_weekdays.index(start_day) + offset) % 7]

        every = int(every.replace('.', ''))

        now = datetime.datetime.now(datetime.timezone.utc)
        year = now.year
        month = now.month
        next_year = year
        if month == 12:
            next_year = year+1
        next_month = month % 12 + 1

        this_month_dates = [datetime.date(year, month, day) \
                            for day in range(1, calendar.monthrange(year, month)[1] + 1)]
        next_month_dates = [datetime.date(next_year, next_month, day) \
                        for day in range(1, calendar.monthrange(next_year, next_month)[1] + 1)]

        this_month_day_strings = [x.strftime('%a').lower() for x in this_month_dates]
        next_month_day_strings = [x.strftime('%a').lower() for x in next_month_dates]

        hit = 0
        for idx, day in enumerate(this_month_day_strings):
            if day == start_day:
                hit += 1
                if hit == every:
                    yield this_month_dates[idx]
                    break
        hit = 0
        for idx, day in enumerate(next_month_day_strings):
            if day == start_day:
                hit += 1
                if hit == every:
                    yield next_month_dates[idx]
                    break



    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
    def calculate_configured_downtimes(self, rule, attributes):
        """
        Calculate the Downtime payload
        """
        if is_instant(rule):
            yield self.instant_downtime(rule, attributes)
            return
        start_hour = int(render_jinja(rule['start_time_h'], **attributes))
        start_minute = int(render_jinja(rule['start_time_m'], **attributes))
        end_hour = int(render_jinja(rule['end_time_h'], **attributes))
        end_minute = int(render_jinja(rule['end_time_m'], **attributes))
        start_day = rule['start_day']
        if rule['start_day_template']:
            start_day = render_jinja(rule['start_day_template'], **attributes)
        if start_day == 'today':
            now = datetime.datetime.now(datetime.timezone.utc)
            start_day = now.date()
        every = rule_every(rule, attributes)

        duration = False
        if rule['duration_h']:
            # Rendered with the attributes like every other field: a
            # template reading a host attribute or a list column has to
            # see it. An empty result means no duration.
            rendered_duration = render_jinja(rule['duration_h'], **attributes).strip()
            if rendered_duration:
                duration = int(rendered_duration)

        offset = False
        if rule['offset_days']:
            offset = int(rule['offset_days'])
        if rule['offset_days_template']:
            offset = int(render_jinja(rule['offset_days_template'], **attributes))

        now = datetime.datetime.now(datetime.timezone.utc)
        dt_start_time = datetime.time(start_hour, start_minute, 0)
        overnight_downtime = False
        if start_hour > end_hour:
            # End Hour is next Day: Overnight Downtime
            overnight_downtime = True
        dt_end_time = datetime.time(end_hour, end_minute, 0)


        downtime_comment = render_jinja(rule['downtime_comment'], **attributes)


        if every in ['day', 'workday', 'week']:
            for day in self.calculate_downtime_days(start_day, every, offset):
                dt_start = \
                        datetime.datetime.combine(day, dt_start_time)\
                            .astimezone(datetime.timezone.utc)
                end_day = day

                if overnight_downtime:
                    end_day = day + datetime.timedelta(days=1)

                dt_end = \
                        datetime.datetime.combine(end_day, dt_end_time)\
                            .astimezone(datetime.timezone.utc)

                if dt_start < now:
                    continue

                yield {
                    "start" : dt_start,
                    "end" : dt_end,
                    "duration": duration,
                    "comment": downtime_comment,
                }

        elif every == 'once':
            dt_start = \
                    datetime.datetime.combine(start_day, dt_start_time)\
                        .astimezone(datetime.timezone.utc)
            end_day = start_day

            if overnight_downtime:
                end_day = start_day + datetime.timedelta(days=1)

            dt_end = \
                    datetime.datetime.combine(end_day, dt_end_time)\
                        .astimezone(datetime.timezone.utc)

            yield {
                "start" : dt_start,
                "end" : dt_end,
                "duration": duration,
                "comment": downtime_comment,
            }

        else:
            # Flexible Mode
            for day in self.calculate_downtime_dates(start_day, every, offset):
                dt_start = \
                        datetime.datetime.combine(day, dt_start_time)\
                            .astimezone(datetime.timezone.utc)
                end_day = day

                if overnight_downtime:
                    end_day = day + datetime.timedelta(days=1)

                dt_end = \
                        datetime.datetime.combine(end_day, dt_end_time)\
                        .astimezone(datetime.timezone.utc)

                if dt_start < now:
                    continue

                yield {
                    "start" : dt_start,
                    "end" : dt_end,
                    "duration": duration,
                    "comment": downtime_comment,
                }


    @staticmethod
    def instant_downtime(rule, attributes):
        """
        An instant downtime: from now on for the days and hours of the rule
        """
        length = {}
        for unit in ('days', 'hours'):
            value = render_jinja(rule.get(f'instant_{unit}') or '', **attributes).strip()
            length[unit] = int(value) if value else 0
        start = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        return {
            "start": start,
            "end": start + datetime.timedelta(**length),
            "duration": False,
            "comment": render_jinja(rule['downtime_comment'], **attributes),
        }

    def set_downtime(self, host, downtime):
        """
        host: Hostname as in Checkmk
        start: Downtime start as a datetime object
        end: Downtime end as a datetime object
        """
        url = "domain-types/downtime/collections/host"
        data = {
            "host_name" : host,
            "downtime_type" : "host",
            "comment" : downtime['comment'],
            "start_time" : downtime['start'].isoformat(timespec='seconds'),
            "end_time" : downtime['end'].isoformat(timespec='seconds'),
        }
        if downtime['duration']:
            data['duration'] = int(downtime['duration'])
        try:
            self.request(url, method="POST", data=data)
            self.dt_stats['created'] += 1
            print(f"\n{cc.OKGREEN} *{cc.ENDC} Set Downtime for "\
                  f"{data['start_time']} ({data['comment']})")
            return True
        except CmkException as error:
            self.dt_stats['failed'] += 1
            self.log_details.append(("error", f"Downtime failed {error}"))
            print(f"\n{cc.WARNING} *{cc.ENDC} Downtime failed: "\
                  f"{error}")
            return False

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def do_hosts_downtimes(self, hostname, host_actions, attributes, current_downtimes,
                           once_done=()):
        """
        Set the configured downtimes for one host that are not already
        present in Checkmk. ``current_downtimes`` is this host's slice of the
        downtimes ``run()`` read once up front in a single bulk query.
        An "Only Once" outcome in ``once_done`` was set before and is
        skipped. Returns the "Only Once" outcomes that are set now.
        """
        done = set()
        try:
            for _rule_type, rules in host_actions.items():
                for rule in rules:
                    once_key = None
                    if is_instant(rule) or rule_every(rule, attributes['all']) == 'once':
                        once_key = outcome_key(rule)
                        if once_key in once_done:
                            done.add(once_key)
                            continue
                    all_set = True
                    for downtime in self.calculate_configured_downtimes(rule,
                                                                        attributes['all']):
                        if downtime not in current_downtimes \
                                and not running_instant(rule, downtime, current_downtimes):
                            all_set = self.set_downtime(hostname, downtime) and all_set
                        else:
                            self.dt_stats['existing'] += 1
                    if once_key and all_set:
                        done.add(once_key)
        except Exception as exp:  # pylint: disable=broad-exception-caught
            self.log_details.append(('error', f'{hostname}: Exception {exp}'))
            print(f"Exception for {hostname}: {exp}")
            # Keep what was set before, a failed run forgets nothing
            done |= set(once_done)
        return done

    def remember_once_downtimes(self, db_host, done):
        """
        Store the "Only Once" outcomes set on the host, see
        Host.checkmk_once_downtimes
        """
        stored = (db_host.checkmk_once_downtimes or {}).get(self.account_id, [])
        if sorted(done) != sorted(stored):
            Host.objects(id=db_host.id).update(**{
                f'set__checkmk_once_downtimes__{self.account_id}': sorted(done)})

    def run(self):
        """
        Export Downtimes
        """
        # Read every current host downtime in a single bulk query up front
        # instead of one query per host inside the loop. On large inventories
        # that turns hundreds of serial livestatus round-trips (one per host
        # matching a downtime rule) into a single call — the previous
        # per-host reads were what made the export appear to hang.
        current_by_host = self.get_all_cmk_downtimes()

        # Collect Rules
        total = Host.active_non_template().count()
        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            task1 = progress.add_task("Calculating Downtimes", total=total)
            object_filter = self.config['settings'].get(self.name, {}).get('filter')
            db_objects = Host.objects_by_filter(object_filter)
            for db_host in db_objects:
                hostname = db_host.hostname
                progress.console.print(f"- Started for {hostname}")
                attributes = self.get_attributes(db_host, 'checkmk')
                # pylint: disable-next=no-member
                host_actions = attributes and self.actions.get_outcomes(db_host,
                                                                        attributes['all'])
                done = set()
                if host_actions:
                    once_done = (db_host.checkmk_once_downtimes or {}).get(self.account_id, [])
                    done = self.do_hosts_downtimes(hostname, host_actions, attributes,
                                                   current_by_host.get(hostname, []), once_done)
                self.remember_once_downtimes(db_host, done)
                progress.advance(task1)

            # A row of a list rule sets its downtimes on the host it names.
            self.export_list_rows(
                lambda row: self.do_hosts_downtimes(row.name, row.outcomes, row.attributes,
                                                    current_by_host.get(row.name, [])),
                named=True)

        # Final status line: a fully deduplicated run creates nothing and
        # would otherwise end without any output, which reads like a failure.
        print(f"{cc.OKGREEN} -- {cc.ENDC}Downtimes: {self.dt_stats['created']} created, "
              f"{self.dt_stats['existing']} already present in Checkmk, "
              f"{self.dt_stats['failed']} failed")
        for key, value in self.dt_stats.items():
            self.log_details.append((f'downtimes_{key}', value))

    def run_async(self):
        """
        Export Downtimes
        """
        #@TODO: Fix Error: AttributeError:
        # Can't pickle local object 'export_downtimes.<locals>.ExportDowntimes'
        # Collect Rules
        #total = Host.objects.count()
        #with Progress(SpinnerColumn(),
        #              MofNCompleteColumn(),
        #              *Progress.get_default_columns(),
        #              TimeElapsedColumn()) as progress:
        #    task1 = progress.add_task("Calculating Downtimes", total=total)
        #    with multiprocessing.Pool() as pool:
        #        for db_host in Host.objects():
        #            hostname = db_host.hostname
        #            progress.console.print(f"- Started for {hostname}")
        #            attributes = self.get_attributes(db_host, 'checkmk')
        #            if not attributes:
        #                progress.advance(task1)
        #                continue

        #            host_actions = self.actions.get_outcomes(db_host, attributes['all'])
        #            if not host_actions:
        #                progress.advance(task1)
        #                continue
        #            davor += 1
        #            pool.apply_async(self.do_hosts_downtimes,
        #                             args=(hostname, host_actions, attributes),
        #                             callback=lambda x: progress.advance(task1))
        #            danach += 1

        #        pool.close()
        #        pool.join()

    def get_all_cmk_downtimes(self):
        """
        Read all host downtimes from Checkmk in one query, grouped by
        hostname (``{hostname: [downtime, ...]}``).

        Used by ``run()`` so the whole export does a single downtime read
        instead of one per host — the per-host reads were the reason the
        export appeared to hang on large inventories.
        """
        url = "domain-types/downtime/collections/all?downtime_type=host"
        response = self.request(url, method="GET")
        # request() returns an empty ``{}`` body on error responses
        # (404, non-200, no content). Guard the lookup so a failed
        # downtime read yields "no current downtimes" instead of a bare
        # KeyError that would escape as a detail-less run failure.
        downtimes = response[0].get('value', []) if response[0] else []
        by_host = {}
        for downtime in downtimes:
            extensions = downtime.get('extensions', {})
            hostname = extensions.get('host_name')
            if not hostname:
                continue
            by_host.setdefault(hostname, []).append({
                "start": datetime.datetime.fromisoformat(extensions["start_time"]),
                "end": datetime.datetime.fromisoformat(extensions["end_time"]),
                "comment": extensions["comment"],
                "duration": _flexible_duration(extensions),
            })
        return by_host


def rule_every(rule, attributes):
    """
    The Every of a downtime rule outcome, from the template if it has one
    """
    if rule.get('every_template'):
        return render_jinja(rule['every_template'], **attributes)
    return rule.get('every')


def is_instant(rule):
    """
    True for an instant downtime outcome, it starts at the export
    """
    return rule.get('downtime_type') == 'instant'


def running_instant(rule, downtime, current_downtimes):
    """
    True when an instant downtime with the same comment is still running,
    so a list row does not set it on every run
    """
    return is_instant(rule) and any(x['comment'] == downtime['comment']
                                    for x in current_downtimes)


def outcome_key(rule):
    """
    A short key for a downtime rule outcome: the same settings give the
    same key
    """
    text = json.dumps(dict(rule), sort_keys=True, default=str)
    return hashlib.sha1(text.encode('utf-8')).hexdigest()[:16]


def _flexible_duration(extensions):
    """
    The duration of a downtime read from Checkmk, in the shape
    calculate_configured_downtimes gives it: the minutes of a flexible
    downtime, False for a fixed one. Checkmk 2.4 and 2.5 report it as
    ``mode.duration_minutes``; without reading it there, a configured
    flexible downtime never equals the one already set and is set again
    on every run.
    """
    if "duration" in extensions:
        return extensions["duration"] or False
    mode = extensions.get("mode") or {}
    if mode.get("type") == "flexible":
        return mode.get("duration_minutes") or False
    return False
