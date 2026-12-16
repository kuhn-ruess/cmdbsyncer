"""
Rule engine of Event Driven Ansible: which events a host sends
"""
import functools
import re

import yaml

from application.helpers.get_account import get_account_variable, mask_account_secrets
from application.modules.rule.rule import Rule
from application.helpers.syncer_jinja import check_jinja_syntax, render_jinja

from .models import DEFAULT_RESEND_HOURS


@functools.lru_cache(maxsize=256)
def _syntax_error(template):
    """check_jinja_syntax, once per template instead of once per host."""
    return check_jinja_syntax(template)


def render_extra_vars(template, attributes):
    """
    The `vars` of an event: the outcome's YAML after rendering its Jinja
    with the host attributes. An empty field means no vars. Raises
    ValueError when the result is not a YAML mapping, so a typo shows up
    as a failed event instead of an event with garbage in it.
    """
    if not (template or '').strip():
        return {}
    # A template that does not compile renders to nothing, which would
    # go out as an empty event
    if error := _syntax_error(template):
        raise ValueError(f"Jinja syntax error: {error}")
    # Newlines are what separates the YAML lines, so they have to stay
    rendered = render_jinja(template, replace_newlines=False, _ctx=attributes)
    try:
        data = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:
        raise ValueError(f"Extra vars are no valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Extra vars must be YAML key: value pairs")
    return data


def render_masked(template, attributes):
    """
    (real, shown) of an outcome YAML: `real` is sent, `shown` goes to the
    history and the dry run, with the secrets of {{ACCOUNT:...}}
    references masked.
    """
    real = render_extra_vars(template, attributes)
    if 'ACCOUNT:' not in (template or ''):
        return real, real
    with mask_account_secrets():
        shown = render_extra_vars(template, attributes)
    return real, shown


_ACCOUNT_MACRO = re.compile(r'\{\{\s*ACCOUNT:[^}]+\}\}')


def resolve_account_refs(value):
    """
    `value` with every {{ACCOUNT:name:field}} in its strings replaced by
    the field of that account, through dicts and lists. Other Jinja stays
    as it is: it may be meant for the rulebook. Raises ValueError for a
    reference to an unknown account or field.
    """
    if isinstance(value, dict):
        return {key: resolve_account_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_account_refs(item) for item in value]
    if not isinstance(value, str):
        return value

    def _replace(match):
        try:
            return str(get_account_variable(match.group(0)))
        except ValueError as exc:
            raise ValueError(f"Unknown account reference {match.group(0)}") from exc

    return _ACCOUNT_MACRO.sub(_replace, value)


def resend_hours(value):
    """Hours until an event is sent again, the default for a missing value."""
    if value is None or value == '':
        return DEFAULT_RESEND_HOURS
    return max(int(value), 0)


class EdaEventRuleEngine(Rule):
    """
    Collects the events of every matching rule under `events`, one entry
    per outcome, with its vars or own payload already rendered for the host.
    """

    name = "Event Driven Ansible -> Events"

    def add_outcomes(self, rule, rule_outcomes, outcomes):
        """Add one event per outcome of a matching rule."""
        events = outcomes.setdefault('events', [])
        for outcome in rule_outcomes:
            event_name = render_jinja(outcome.get('event') or '',
                                      _ctx=self.attributes).strip()
            if not event_name:
                continue
            entry = {
                'rule_id': str(rule['_id']),
                'rule_name': rule['name'],
                'event': event_name,
                'resend_after_hours': resend_hours(outcome.get('resend_after_hours')),
                'vars': {},
                'shown_vars': {},
                'payload': None,
                'shown_payload': None,
                'error': None,
            }
            try:
                entry['vars'], entry['shown_vars'] = render_masked(
                    outcome.get('extra_vars'), self.attributes)
                if (outcome.get('payload') or '').strip():
                    entry['payload'], entry['shown_payload'] = render_masked(
                        outcome['payload'], self.attributes)
            except ValueError as exc:
                entry['error'] = str(exc)
            events.append(entry)
        return outcomes
