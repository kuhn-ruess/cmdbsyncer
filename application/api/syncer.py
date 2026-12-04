"""
Syncer API.

Read-only access to log entries, cron status, host counters, the
repeated Event Driven Ansible events, plus a webhook trigger for cron
groups. Authenticated via ``@require_token``;
a user with ``api_roles = ['syncer']`` (or ``'all'``) can call this
namespace. The ``/cron/trigger/<group>`` route additionally accepts an
``X-Webhook-Token`` header tied to the CronGroup, so external systems
can fire a sync without carrying a user credential.
"""
from datetime import datetime, timedelta
from mongoengine.errors import DoesNotExist
from flask import request
from flask_restx import Namespace, Resource, fields

from application import log
from application.api import (
    api_scope_active, hostnames_in_scope, get_api_account_scope,
    require_token, scope_host_query,
)
from application.enterprise import run_hook as _ent_run_hook
from application.helpers.audit import audit
from application.helpers.get_account import protected_override_keys
from application.modules.log.models import LogEntry
from application.models.host import Host
from application.models.cron import CronStats, CronGroup
from application.plugins.eda.repeats import DEFAULT_OFFENDER_LIMIT, collect_summary

API = Namespace(
    'syncer',
    description='Logs, cron status, host counters and webhook triggers.',
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

LOG_DETAIL = API.model('log_detail', {
    'name': fields.String(description='Severity / level label'),
    'message': fields.String(description='Detail line text'),
})

LOG_ENTRY = API.model('log_entry', {
    'entry_id': fields.String(description='Mongo ObjectId of the log entry'),
    'time': fields.String(example='2026-04-26 17:55:00',
                          description='Local time the entry was written'),
    'message': fields.String(description='Top-line summary'),
    'source': fields.String(description='Source / component name '
                                       '(e.g. "API", "checkmk")'),
    'details': fields.List(fields.Nested(LOG_DETAIL),
                           description='Per-line detail rows'),
    'has_error': fields.Boolean(description='True iff at least one detail '
                                            'line is at error level'),
})

LOG_RESPONSE = API.model('log_response', {
    'result': fields.List(fields.Nested(LOG_ENTRY)),
})

LOG_SINGLE_RESPONSE = API.model('log_single_response', {
    'result': fields.Nested(LOG_ENTRY),
})

CRON_STATUS = API.model('cron_status', {
    'name': fields.String(description='Cron group name'),
    'last_start': fields.String(example='2026-04-26 17:50:00',
                                description='Last execution time, '
                                            'or null if never ran'),
    'next_run': fields.String(example='2026-04-26 18:00:00',
                              description='Scheduled next run, or null'),
    'is_running': fields.Boolean(description='True while a run is in flight'),
    'last_message': fields.String(description='Last progress / result line'),
    'has_error': fields.Boolean(description='True iff the last run failed'),
    'enabled': fields.Boolean(description='False if the group is disabled '
                                          'or no longer exists'),
})

CRON_LIST_RESPONSE = API.model('cron_list_response', {
    'result': fields.List(fields.Nested(CRON_STATUS)),
})

CRON_UPDATE = API.model('cron_update', {
    'job_name': fields.String(required=True,
                              description='Name of the CronGroup to update'),
    'run_once_next': fields.Boolean(required=True,
                                    description='Set true to schedule one '
                                                'extra run on the next pass'),
})

CRON_TRIGGER_REQUEST = API.model('cron_trigger_request', {
    'config': fields.Raw(example={'import_filter': 'name:srv01'},
                         description='Optional key/value pairs that add or '
                                     'replace account config for the next run'),
})

CRON_TRIGGER_RESPONSE = API.model('cron_trigger_response', {
    'status': fields.String(example='triggered'),
    'group': fields.String(description='Group name that was scheduled'),
    'note': fields.String(description='Human-readable scheduling hint'),
})

HOSTS_STATS = API.model('hosts_stats', {
    '24h_checkpoint': fields.String(example='2026-04-25 17:55:00',
                                    description='Cut-off used by '
                                                '``not_updated_last_24h``'),
    'num_hosts': fields.Integer(description='Total hosts in the syncer'),
    'num_objects': fields.Integer(description='Total non-host objects '
                                              '(e.g. apps, services)'),
    'not_updated_last_24h': fields.Integer(
        description='Hosts whose ``last_import_seen`` is older than 24h'),
})

EDA_COUNTS = {
    'events_24h': fields.Integer(description='Events sent (or tried) in '
                                             'the last 24 hours'),
    'failed_24h': fields.Integer(description='Of those, the ones the event '
                                             'stream did not accept'),
    'pending': fields.Integer(description='Open streaks below the '
                                          'threshold: sent, host still '
                                          'matches'),
    'repeating': fields.Integer(description='Open streaks at or above the '
                                            'threshold: sent again and '
                                            'again without effect'),
    'repeating_hosts': fields.Integer(description='Distinct hosts with a '
                                                  'repeating event'),
    'failing': fields.Integer(description='Open streaks whose last send '
                                          'failed'),
    'max_sends': fields.Integer(description='Most sends of one open streak'),
}

EDA_ACCOUNT = API.model('eda_account', {
    'account': fields.String(description='EDA account the events go to'),
    **EDA_COUNTS,
})

EDA_OFFENDER = API.model('eda_offender', {
    'account': fields.String(),
    'hostname': fields.String(),
    'event': fields.String(description='Event name as sent'),
    'rule': fields.String(description='Name of the Event Rule'),
    'rule_id': fields.String(),
    'sends': fields.Integer(description='Sends since the host matches'),
    'failures': fields.Integer(description='Of those, failed sends'),
    'threshold': fields.Integer(description='Threshold the streak was '
                                            'measured against'),
    'first_sent': fields.String(example='2026-10-10 06:00:00'),
    'last_sent': fields.String(example='2026-10-13 06:00:00'),
    'last_status': fields.String(example='success',
                                 description='success or failure'),
    'last_http_status': fields.Integer(),
})

EDA_SUMMARY = API.model('eda_summary', {
    **EDA_COUNTS,
    'min_sends': fields.Integer(description='Threshold override of the '
                                            'request, null = per account'),
    'accounts': fields.List(fields.Nested(EDA_ACCOUNT)),
    'offenders': fields.List(fields.Nested(EDA_OFFENDER),
                             description='Repeating streaks, most sends '
                                         'first'),
    'offenders_truncated': fields.Boolean(description='True when the '
                                                      'limit cut the list'),
})

EDA_RESPONSE = API.model('eda_response', {
    'result': fields.Nested(EDA_SUMMARY),
})

DATA_QUALITY_CHECK = API.model('data_quality_check', {
    'name': fields.String(),
    'search': fields.String(description='Host search selecting the hosts'),
    'scope': fields.String(example='hosts', description='hosts, objects or all'),
    'kind': fields.String(example='count',
                          description='count (hosts) or entries (sum of the '
                                      'entries of an attribute)'),
    'attribute': fields.String(description='Attribute of an entries check'),
    'value': fields.Integer(description='Value of the last run, null on error'),
    'minimum': fields.Integer(),
    'maximum': fields.Integer(),
    'max_change_percent': fields.Float(),
    'last_good_value': fields.Integer(description='Base of the change limit'),
    'state': fields.String(example='ok',
                           description='ok, failed, error, or null before the '
                                       'first run'),
    'message': fields.String(),
    'last_run': fields.String(example='2026-12-04 06:00:00',
                              description='UTC time of the last run'),
})

DATA_QUALITY_RESPONSE = API.model('data_quality_response', {
    'result': fields.List(fields.Nested(DATA_QUALITY_CHECK)),
})

ERROR = API.model('error', {
    'error': fields.String(description='Human-readable error message'),
})

STATUS = API.model('status', {
    'status': fields.String(example='saved'),
})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@API.route('/logs')
class SyncerLogsApi(Resource):
    """Latest entries from the syncer log."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Last 100 log entries, newest first.', LOG_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def get(self):
        """Return the latest 100 log messages, newest first."""
        limit = 100
        response = []
        for entry in LogEntry.objects().order_by('-id')[:limit]:
            response.append({
                'entry_id': str(entry.id),
                'time': entry.datetime.strftime('%Y-%m-%d %H:%M:%S'),
                'message': entry.message,
                'source': entry.source,
                'details': [{'name': x.level, 'message': x.message}
                            for x in entry.details],
                'has_error': entry.has_error,
            })
        return {
            'result': response,
        }, 200


@API.route('/services/<service_name>')
@API.param('service_name', 'Component / source ident as written to '
                           'log entries (e.g. ``checkmk``, ``netbox``).')
class SyncerServiceApi(Resource):
    """Most recent log entry for a single source component."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Latest log entry for the source.', LOG_SINGLE_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'No log entry exists for this service yet.', ERROR)
    @require_token
    def get(self, service_name):
        """Return the most recent log message for the given service."""
        try:
            entry = LogEntry.objects(source=service_name).order_by('-id').first()
            if not entry:
                raise IndexError
            response = {
                'entry_id': str(entry.id),
                'time': entry.datetime.strftime('%Y-%m-%d %H:%M:%S'),
                'message': entry.message,
                'source': entry.source,
                'details': [{'name': x.level, 'message': x.message}
                            for x in entry.details],
                'has_error': entry.has_error,
            }
            return {
                'result': response,
            }, 200
        except IndexError:
            return {
                'error': "No Entry for Service Found",
            }, 404


@API.route('/cron/')
class SyncerCronApi(Resource):
    """Status of every CronGroup, plus the run-once-next trigger."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Status for every CronGroup.', CRON_LIST_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def get(self):
        """Return the current status of every CronGroup."""
        try:
            response = []
            enabled = {group.name: bool(group.enabled)
                       for group in CronGroup.objects.only('name', 'enabled')}
            for entry in CronStats.objects:
                last_start = entry.last_start
                if last_start:
                    last_start = last_start.strftime('%Y-%m-%d %H:%M:%S')
                next_run = entry.next_run
                if next_run:
                    next_run = next_run.strftime('%Y-%m-%d %H:%M:%S')
                response.append({
                    'name': str(entry.group),
                    'last_start': last_start,
                    'next_run': next_run,
                    'is_running': entry.is_running,
                    'last_message': entry.last_message,
                    'has_error': entry.failure,
                    'enabled': enabled.get(entry.group, False),
                })
            return {
                'result': response,
            }, 200
        except DoesNotExist:
            return {
                'error': "No Status for CronGroup Found",
            }, 404

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(CRON_UPDATE, validate=True)
    @API.response(200, 'Cron group updated.', STATUS)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'CronGroup with that name does not exist.', ERROR)
    @require_token
    def post(self):
        """Mark a CronGroup to run once on the next cron pass.

        Set ``run_once_next: true`` to schedule one extra run outside the
        group's usual interval; ``false`` clears the flag.
        """
        try:
            req_json = request.json
            job_name = req_json['job_name']
            run_once_next = req_json['run_once_next']
            job = CronGroup.objects.get(name=job_name)
            job.run_once_next = run_once_next
            job.save()
            status = 'saved'
            status_code = 200

            return {'status': status}, status_code
        except DoesNotExist:
            return {
                'error': "Cron not Found",
            }, 404


@API.route('/cron/trigger/<string:group_name>')
@API.param('group_name', 'CronGroup name to trigger.')
class SyncerCronTriggerApi(Resource):
    """
    Webhook trigger that schedules a CronGroup to run on the next cron
    pass. Authentication can be:

    * standard user auth (Basic / x-login-user), checked against the
      caller's ``api_roles``;
    * an enterprise webhook signature policy, when configured;
    * a per-group ``X-Webhook-Token`` header, set on the CronGroup.

    External systems (GitHub, Jenkins, Netbox hooks, …) typically use
    the third option so they can fire a sync without carrying a user
    credential.
    """

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.doc(params={'X-Webhook-Token': {
        'in': 'header',
        'description': ('Per-CronGroup webhook token. When set on the '
                        'CronGroup, callers may use this header instead of '
                        'user credentials.'),
        'required': False,
    }})
    @API.expect(CRON_TRIGGER_REQUEST, validate=False)
    @API.doc(params={'payload': {'in': 'body', 'required': False}})
    @API.response(202, 'Run scheduled for the next cron pass.',
                  CRON_TRIGGER_RESPONSE)
    @API.response(401, 'Token mismatch or no valid credentials.', ERROR)
    @API.response(403, 'Webhook is disabled for this CronGroup.', ERROR)
    @API.response(404, 'CronGroup with that name does not exist.', ERROR)
    @API.response(409, 'CronGroup is disabled and cannot run.', ERROR)
    def post(self, group_name):  # pylint: disable=too-many-return-statements
        """Schedule a one-off run of the named CronGroup."""
        try:
            group = CronGroup.objects.get(name=group_name)
        except DoesNotExist:
            return {'error': "Cron not Found"}, 404

        # Enterprise webhook_signatures: when a signature policy is attached
        # to this group, the enterprise verifier runs first. It returns:
        #   'ok'   → validation passed, skip the OSS auth below
        #   dict   → validation failed, propagate status/error verbatim
        #   None   → no policy / not licensed, fall through to OSS auth
        enterprise_result = _ent_run_hook('webhook_auth', group, request)
        auth_method = None
        if enterprise_result == 'ok':
            auth_method = 'signature'
        elif isinstance(enterprise_result, dict):
            reason = enterprise_result.get('error', 'Unauthorized')
            status = enterprise_result.get('status', 401)
            log.log("Webhook trigger rejected", source="API",
                    details=[('group', group_name),
                             ('reason', reason),
                             ('ip', request.remote_addr)])
            audit('webhook.rejected', outcome='failure',
                  actor_type='webhook',
                  target_type='CronGroup', target_id=str(group.id),
                  target_name=group_name,
                  metadata={'reason': reason})
            return {'error': reason}, status

        token = request.headers.get('X-Webhook-Token')
        if auth_method is None and token:
            # Hash-on-read: legacy rows still carrying plaintext get
            # upgraded the first time they authenticate after the
            # rollout, so operators don't have to run a separate
            # migration step.
            if group.migrate_legacy_webhook_token():
                group.save()
            if not group.webhook_enabled or not group.webhook_token_hash:
                log.log("Webhook trigger rejected", source="API",
                        details=[('group', group_name),
                                 ('reason', 'webhook disabled or no token set'),
                                 ('ip', request.remote_addr)])
                audit('webhook.rejected', outcome='failure',
                      actor_type='webhook',
                      target_type='CronGroup', target_id=str(group.id),
                      target_name=group_name,
                      metadata={'reason': 'webhook disabled or no token set'})
                return {'error': "Webhook not enabled for this group"}, 403
            # verify_webhook_token uses hmac.compare_digest internally.
            if not group.verify_webhook_token(token):
                log.log("Webhook trigger rejected", source="API",
                        details=[('group', group_name),
                                 ('reason', 'token mismatch'),
                                 ('ip', request.remote_addr)])
                audit('webhook.rejected', outcome='failure',
                      actor_type='webhook',
                      target_type='CronGroup', target_id=str(group.id),
                      target_name=group_name,
                      metadata={'reason': 'token mismatch'})
                return {'error': "Invalid webhook token"}, 401
            auth_method = 'token'
        elif auth_method is None:
            # No enterprise signature and no webhook token → fall back to
            # normal user auth. Calling the decorator with a no-op lets
            # us reuse the existing credential, HTTPS and role-path checks,
            # which abort(401) on failure so control only returns here
            # when the caller is valid.
            require_token(lambda: None)()
            auth_method = 'user'

        if not group.enabled:
            return {'error': "Group disabled"}, 409

        body = request.get_json(silent=True)
        config = (body.get('config') if isinstance(body, dict) else body) or {}
        if not isinstance(config, dict):
            return {'error': "config must be an object"}, 400
        config = {str(key): str(value) for key, value in config.items()}
        if protected := protected_override_keys(config):
            return {'error': f"config can't set: {', '.join(protected)}"}, 400

        # Atomic, so parallel triggers all land in the queue; the same
        # config twice runs once
        CronGroup.objects(id=group.id).update_one(
            **({'add_to_set__run_once_configs': config} if config
               else {'set__run_once_next': True}))
        log.log("Cron group triggered via webhook", source="API",
                details=[('group', group_name),
                         ('auth', auth_method),
                         ('ip', request.remote_addr),
                         ('config', str(config))])
        audit('webhook.triggered',
              actor_type='user' if auth_method == 'user' else 'webhook',
              target_type='CronGroup', target_id=str(group.id),
              target_name=group_name,
              metadata={'auth': auth_method})
        return {
            'status': 'triggered',
            'group': group_name,
            'note': 'Group will run on the next cron pass.',
        }, 202


@API.route('/hosts')
class SyncerHostsApi(Resource):
    """Aggregate counters over the host collection."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Aggregate host stats.', HOSTS_STATS)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def get(self):
        """Return totals plus a 24-hour staleness counter."""
        ago_24h = datetime.utcnow() - timedelta(hours=24)
        # Restricted API users only see counters for the hosts they may
        # reach — their accounts, carrying their templates.
        return {
            '24h_checkpoint': str(ago_24h),
            'num_hosts': scope_host_query(
                Host.objects(is_object=False)).count(),
            'num_objects': scope_host_query(
                Host.objects(is_object=True)).count(),
            'not_updated_last_24h': scope_host_query(Host.objects(
                is_object=False,
                last_import_seen__lt=ago_24h,
            )).count(),
        }, 200


def _int_arg(name, default, minimum):
    """An integer query argument, None when it is not valid."""
    value = request.args.get(name)
    if value in (None, ''):
        return default
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number >= minimum else None


def _eda_hostname_filter():
    """Hosts a restricted API user may see, None when unrestricted."""
    if not api_scope_active():
        return None
    scope = get_api_account_scope()

    def allowed(hostnames):
        return hostnames_in_scope(hostnames, scope)
    return allowed


@API.route('/eda')
class SyncerEdaApi(Resource):
    """Event Driven Ansible: events sent again and again without effect."""

    @API.doc(security=['basicAuth', 'apiToken'], params={
        'account': 'Only this EDA account',
        'min_sends': 'Count a streak as repeating from this many sends on, '
                     'instead of the repeat_threshold of each account',
        'limit': f'Most offenders listed (default {DEFAULT_OFFENDER_LIMIT})',
    })
    @API.response(200, 'Counters and repeating events.', EDA_RESPONSE)
    @API.response(400, 'Invalid query argument', ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def get(self):
        """Return how many events repeat without effect, and which.

        A streak starts when a host matches an Event Rule and counts
        every send of that event. It ends (resolved) on the first run in
        which the host no longer gives the event. A streak that is still
        open after ``repeat_threshold`` sends (account field, default 3)
        is repeating.
        """
        min_sends = _int_arg('min_sends', None, 1)
        limit = _int_arg('limit', DEFAULT_OFFENDER_LIMIT, 0)
        if (request.args.get('min_sends') and min_sends is None) or limit is None:
            return {'error': 'min_sends must be >= 1, limit >= 0'}, 400
        return {
            'result': collect_summary(
                account=request.args.get('account') or None,
                min_sends=min_sends, limit=limit,
                hostname_filter=_eda_hostname_filter()),
        }, 200


@API.route('/data_quality')
class SyncerDataQualityApi(Resource):
    """Data Quality Checks with the result of the last gate run."""

    @API.doc(security=['basicAuth', 'apiToken'], params={
        'refresh': 'Set to 1 to compute the values now. Nothing is '
                   'stored and the gate is not affected.',
    })
    @API.response(200, 'The enabled checks.', DATA_QUALITY_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(403, 'Not for users limited to accounts or templates', ERROR)
    @require_token
    def get(self):
        """Return every enabled Data Quality Check with its value and state.

        Without ``refresh`` the values are those of the last run of the
        Data Quality Gate (cron task or ``data_quality gate``).
        """
        # pylint: disable=import-outside-toplevel
        from application.models.data_quality_check import DataQualityCheck
        from application.helpers.data_quality_checks import run_check
        # The checks count all hosts, a restricted user may not see that.
        if api_scope_active():
            return {'error': 'Not available for users limited to accounts '
                             'or templates'}, 403
        refresh = request.args.get('refresh') in ('1', 'true', 'yes')
        result = []
        for check in DataQualityCheck.objects(enabled=True).order_by('name'):
            if refresh:
                state, value, message = run_check(check, save=False)
                last_run = datetime.utcnow()
            else:
                state, value, message = (check.last_state, check.last_value,
                                         check.last_message)
                last_run = check.last_run
            result.append({
                'name': check.name,
                'search': check.search or '',
                'scope': check.scope,
                'kind': check.kind,
                'attribute': check.attribute or '',
                'value': value,
                'minimum': check.minimum,
                'maximum': check.maximum,
                'max_change_percent': check.max_change_percent,
                'last_good_value': check.last_good_value,
                'state': state,
                'message': message,
                'last_run': last_run.strftime('%Y-%m-%d %H:%M:%S') if last_run else None,
            })
        return {'result': result}, 200
