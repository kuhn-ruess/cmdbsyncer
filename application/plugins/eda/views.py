"""
Views of Event Driven Ansible
"""
import json
from datetime import datetime

from flask import request
from flask_admin import BaseView, expose
from flask_admin.contrib.mongoengine.filters import FilterEqual, FilterLike
from flask_admin.form import rules as form_rules
from flask_login import current_user
from markupsafe import Markup, escape
from wtforms import HiddenField, StringField, TextAreaField
from wtforms.validators import ValidationError

from application.helpers.get_account import mask_account_secrets
from application.helpers.syncer_jinja import check_jinja_syntax
from application.models.account import Account
from application.modules.rule.views import (
    RuleModelView,
    _modern_rule_form,
    div_close,
    div_open,
)
from application.views.default import DefaultModelView

from .models import EdaEventLog, EdaTestPayload, event_statuses, repeat_states
from .rules import resolve_account_refs
from .sender import EdaSender, full_response

# Same right as the rest of Ansible: whoever may fire playbooks may send
# events that start them.
EDA_RIGHT = 'ansible'


def _render_eda_outcomes(_view, _context, model, _name):
    """The events of a rule as cards in the list."""
    html = ""
    for entry in model.outcomes:
        extra = ""
        if entry.payload:
            extra = f'<pre class="syncer-code">{escape(entry.payload)}</pre>'
        elif entry.extra_vars:
            extra = f'<pre class="syncer-code">{escape(entry.extra_vars)}</pre>'
        html += f'''
            <div class="card">
              <div class="card-body">
                <h6 class="card-subtitle mb-2 text-muted">{escape(entry.event)}
                 <small>(resend after {escape(str(entry.resend_after_hours))} h)</small></h6>
                <div class="card-text">{extra}</div>
              </div>
            </div>
            '''
    return Markup(html)


class EdaEventRuleView(RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Editor of the rules deciding which hosts send which events
    """
    column_exclude_list = [
        'conditions', 'outcomes',
    ]

    column_formatters = {
        **RuleModelView.column_formatters,
        'render_eda_outcomes': _render_eda_outcomes,
    }

    column_labels = {
        **RuleModelView.column_labels,
        'render_eda_outcomes': "Events",
    }

    form_overrides = {
        **RuleModelView.form_overrides,
        'render_eda_outcomes': HiddenField,
    }

    form_rules = _modern_rule_form(
        main_fields=[
            form_rules.Field('name'),
            form_rules.Field('documentation'),
            div_open,
            form_rules.NestedRule(('enabled', 'last_match')),
            div_close,
            form_rules.Field('sort_field'),
        ],
        condition_fields=[
            form_rules.Field('condition_typ'),
            form_rules.Field('conditions'),
        ],
        outcome_fields=[form_rules.Field('outcomes')],
        outcome_title='Events',
        outcome_desc='Which event(s) matching hosts send to Event Driven Ansible. '
                     'Each event takes either Extra Vars, sent in the fixed format '
                     'with event name and hostname, or its own Payload, sent as it is. '
                     'Both are YAML key: value pairs, Jinja with the host attributes '
                     'and {{ACCOUNT:name:field}} is allowed.',
    )

    form_subdocuments = dict(RuleModelView.form_subdocuments)
    form_subdocuments['outcomes'] = {
        'form_subdocuments': {
            '': {
                'form_overrides': {
                    'event': StringField,
                    'extra_vars': TextAreaField,
                    'payload': TextAreaField,
                },
                'form_args': {
                    'event': {
                        'label': 'Event Name',
                        'description': 'With Extra Vars: sent as event.payload.event, '
                                       'the rulebook matches on it, e.g. register_agent_tls. '
                                       'With a Payload: only the name in the Event History',
                    },
                    'extra_vars': {
                        'label': 'Extra Vars (or Payload)',
                        'description': 'YAML, sent as event.payload.vars next to event, '
                                       'hostname and rule. Example: os: "{{ os }}"',
                    },
                    'payload': {
                        'label': 'Payload (or Extra Vars)',
                        'description': 'YAML, sent as the whole event.payload, nothing '
                                       'added. Example: action: deploy, '
                                       'host: "{{ HOSTNAME }}"',
                    },
                    'resend_after_hours': {
                        'description': 'Send again after this many hours while '
                                       'the host still matches. 0 sends only once.',
                    },
                },
                'form_widget_args': {
                    'extra_vars': {'rows': 4, 'style': 'font-family: monospace;'},
                    'payload': {'rows': 8, 'style': 'font-family: monospace;'},
                },
            },
        },
    }

    def on_model_change(self, form, model, is_created):
        """
        An event takes Extra Vars or a Payload, not both, and its Jinja
        has to compile
        """
        for outcome in model.outcomes:
            if (outcome.extra_vars or '').strip() and (outcome.payload or '').strip():
                raise ValidationError(f"Event {outcome.event}: either Extra Vars "
                                      "or a Payload, not both")
            for label, value in (('Event Name', outcome.event),
                                 ('Extra Vars', outcome.extra_vars),
                                 ('Payload', outcome.payload)):
                if error := check_jinja_syntax(value):
                    raise ValidationError(f"Event {outcome.event}, {label}: "
                                          f"Jinja syntax error: {error}")
        super().on_model_change(form, model, is_created)

    def is_accessible(self):
        """Overwrite"""
        return current_user.is_authenticated and current_user.has_right(EDA_RIGHT)


def _status_markup(status):
    """Color-coded outcome of a send."""
    color = {'success': 'green', 'failure': 'red'}.get(status, '#888')
    label = (status or 'unknown').capitalize()
    return Markup(f'<span style="color:{color};font-weight:600;">{escape(label)}</span>')


def _format_status(_v, _c, m, _p):
    """Color-code the outcome of a send."""
    return _status_markup(m.status)


def _format_status_field(_v, _c, m, p):
    """Color-code a status kept in another field."""
    return _status_markup(getattr(m, p, None))


def _format_pre(_v, _c, m, p):
    """A text kept as it is, line breaks included."""
    return Markup(f'<pre class="syncer-code">{escape(getattr(m, p, None) or "")}</pre>')


def _format_payload(_v, _c, m, p):
    """The JSON of an event, indented."""
    value = getattr(m, p, None) or ''
    try:
        value = json.dumps(json.loads(value), indent=2)
    except ValueError:
        pass
    return Markup(f'<pre class="syncer-code">{escape(value)}</pre>')


def _format_date(_v, _c, m, p):
    """Format datetime fields."""
    if value := getattr(m, p, None):
        return datetime.strftime(value, "%d.%m.%Y %H:%M:%S")
    return ""


class EdaEventLogView(DefaultModelView):
    """
    Read-only history of the events sent to Event Driven Ansible
    """
    can_create = False
    can_edit = False
    can_delete = False
    can_export = True
    can_view_details = True

    column_extra_row_actions = []  # No clone icon for history rows
    export_types = ['xlsx', 'csv']
    page_size = 50

    column_default_sort = ('sent_at', True)

    column_list = (
        'sent_at', 'hostname', 'event', 'rule_name', 'account',
        'status', 'http_status',
    )
    column_sortable_list = column_list

    column_filters = (
        FilterLike('hostname', 'Host'),
        FilterLike('event', 'Event'),
        FilterLike('rule_name', 'Rule'),
        FilterLike('account', 'Account'),
        FilterEqual('status', 'Status', options=event_statuses),
    )

    column_formatters = {
        'sent_at': _format_date,
        'status': _format_status,
    }

    column_details_list = (
        'sent_at', 'hostname', 'event', 'rule_name', 'rule_id', 'account',
        'url', 'status', 'http_status', 'payload', 'response',
    )

    column_formatters_detail = {
        'sent_at': _format_date,
        'status': _format_status,
        'payload': _format_payload,
        'response': _format_pre,
    }

    def is_accessible(self):
        """Overwrite"""
        return current_user.is_authenticated and current_user.has_right(EDA_RIGHT)


def _format_repeat_state(_v, _c, m, _p):
    """Color-code the streak of an event."""
    color = {'repeating': 'red', 'pending': 'orange', 'resolved': 'green'}.get(m.state, '#888')
    label = (m.state or 'unknown').capitalize()
    return Markup(f'<span style="color:{color};font-weight:600;">{escape(label)}</span>')


class EdaEventStateView(DefaultModelView):
    """
    Read-only overview of how often each host was sent each event while
    it kept matching. Repeating streaks are the ones without effect.
    """
    can_create = False
    can_edit = False
    can_delete = False
    can_export = True
    can_view_details = True

    column_extra_row_actions = []  # No clone icon for state rows
    export_types = ['xlsx', 'csv']
    page_size = 50

    column_default_sort = ('sends', True)

    column_list = (
        'state', 'hostname', 'event', 'rule_name', 'account', 'sends',
        'failures', 'repeat_threshold', 'first_sent', 'last_sent',
        'last_status', 'resolved_at',
    )
    column_sortable_list = column_list

    column_labels = {
        'sends': 'Sends (streak)',
        'failures': 'Failed sends',
        'repeat_threshold': 'Threshold',
    }

    column_filters = (
        FilterEqual('state', 'State', options=repeat_states),
        FilterLike('hostname', 'Host'),
        FilterLike('event', 'Event'),
        FilterLike('rule_name', 'Rule'),
        FilterLike('account', 'Account'),
        FilterEqual('last_status', 'Last Status', options=event_statuses),
    )

    column_formatters = {
        'state': _format_repeat_state,
        'last_status': _format_status_field,
        'first_sent': _format_date,
        'last_sent': _format_date,
        'resolved_at': _format_date,
    }

    column_details_list = column_list + ('total_sends', 'last_http_status',
                                         'last_match', 'rule_id')

    column_formatters_detail = {
        **column_formatters,
        'last_match': _format_date,
    }

    def is_accessible(self):
        """Overwrite"""
        return current_user.is_authenticated and current_user.has_right(EDA_RIGHT)


def _sample_payload():
    """Prefill of the test form, shaped like a rule event."""
    return json.dumps({
        'source': 'cmdbsyncer',
        'event': 'test',
        'hostname': 'srv01',
        'rule': 'Test Event',
        'vars': {},
        'timestamp': datetime.now().astimezone().isoformat(timespec='seconds'),
    }, indent=2)


def send_test_event(account, payload):
    """
    Post `payload` with its {{ACCOUNT:...}} references resolved to the
    event stream of `account` and record it in the Event History.
    Returns a dict with ok, status, url, the full response and the
    payload as sent, secrets masked. The history gets that masked
    payload and the full response.
    """
    resolved = resolve_account_refs(payload)
    with mask_account_secrets():
        shown = resolve_account_refs(payload)
    sender = EdaSender(account)
    try:
        ok, status, answer = sender.post_event(resolved)
    finally:
        sender.close()
    full_answer = full_response(sender.last_response, answer)
    EdaEventLog(
        account=sender.account_name,
        rule_name='Test Event',
        hostname=str(shown.get('hostname', '')),
        event=str(shown.get('event', '')),
        url=sender.config['address'],
        payload=json.dumps(shown),
        sent_at=datetime.now(),
        status='success' if ok else 'failure',
        http_status=status,
        response=full_answer,
    ).save()
    return {'ok': ok, 'status': status, 'url': sender.config['address'],
            'answer': full_answer,
            'payload': json.dumps(shown, indent=2)}


def save_test_payload(account, payload):
    """Keep the payload as written for the next test of this account."""
    entry = EdaTestPayload.objects(account=account).first() \
        or EdaTestPayload(account=account)
    entry.payload = payload
    entry.saved_by = current_user.email
    entry.saved_at = datetime.now()
    entry.save()


def _form_defaults(account):
    """The saved payload of the account, else the sample."""
    saved = EdaTestPayload.objects(account=account).first() if account else None
    return {'account': account, 'payload': saved.payload if saved else _sample_payload(),
            'saved': saved}


class EdaTestEventView(BaseView):
    """
    Send one hand written event to the event stream of an EDA account,
    to test the account and the rulebook without rules or hosts.
    """

    @expose('/', methods=('GET', 'POST'))
    def index(self):
        """Form, and the answer of the event stream after a send"""
        accounts = [account.name for account in
                    Account.objects(enabled=True, type='eda').order_by('name')]
        account = request.values.get('account', '')
        form = _form_defaults(account if account in accounts else '')
        result = None
        error = None
        if request.method == 'POST':
            form['payload'] = request.form.get('payload', '')
            try:
                payload = json.loads(form['payload'])
                if not isinstance(payload, dict):
                    raise ValueError("The payload has to be a JSON object")
                if account not in accounts:
                    raise ValueError("Select an enabled EDA account")
                if request.form.get('action') == 'save':
                    save_test_payload(account, form['payload'])
                    form['saved'] = EdaTestPayload.objects(account=account).first()
                else:
                    result = send_test_event(account, payload)
            except ValueError as exc:
                error = str(exc)
        return self.render('admin/eda_test_event.html', accounts=accounts,
                           form=form, result=result, error=error)

    def is_accessible(self):
        """Overwrite"""
        return current_user.is_authenticated and current_user.has_right(EDA_RIGHT)
