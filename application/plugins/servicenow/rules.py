#!/usr/bin/env python3
"""
ServiceNow Export Rules
"""
from ast import literal_eval

from application.helpers.syncer_jinja import render_jinja
from application.modules.rule.rule import Rule


def parse_field_param(rendered):
    """
    The fields of a rendered snow_field parameter as a dict: either a
    python dict literal, {'serial_number': 'X', 'location': 'Berlin'},
    or a single field:value pair, serial_number:X. The value may
    contain colons itself. Returns {} for something that is neither.
    """
    rendered = (rendered or '').strip()
    if not rendered:
        return {}
    if rendered.startswith('{'):
        try:
            as_dict = literal_eval(rendered)
        except (ValueError, SyntaxError):
            return {}
        if not isinstance(as_dict, dict):
            return {}
        return {str(key).strip(): '' if value is None else str(value)
                for key, value in as_dict.items() if str(key).strip()}
    field, sep, value = rendered.partition(':')
    if not sep or not field.strip():
        return {}
    return {field.strip(): value.strip()}


class ServiceNowVariableRule(Rule):
    """
    Build the ServiceNow CI of a host
    """

    name = "ServiceNow -> Export Rules"

    def _render(self, hostname, param):
        """
        Render one outcome parameter with the host attributes
        """
        return render_jinja(param or '', mode='nullify', replace_newlines=False,
                            _ctx={'HOSTNAME': hostname, **(self.attributes or {})})

    def add_outcomes(self, _rule, rule_outcomes, outcomes):
        """
        Collect the outcomes of a matching rule. Later rules add fields,
        and replace class, correlation id and identifier fields.
        """
        # A row of a list rule has no host, it is named by the row.
        hostname = self.db_host.hostname if self.db_host else self.hostname
        outcomes.setdefault('snow_fields', {})
        for outcome in rule_outcomes:
            action = outcome['action']
            param = outcome.get('param') or ''
            if action == 'snow_field':
                # nullify: a template using an attribute the host does
                # not have renders empty, so it sets no field at all
                # instead of clearing it in ServiceNow
                outcomes['snow_fields'].update(
                    parse_field_param(self._render(hostname, param)))
            elif action == 'snow_class':
                if new_value := self._render(hostname, param).strip():
                    outcomes['snow_class'] = new_value
            elif action == 'snow_correlation_id':
                if new_value := self._render(hostname, param).strip():
                    outcomes['snow_correlation_id'] = new_value
            elif action == 'snow_identifier_fields':
                fields = [x.strip() for x in self._render(hostname, param).split(',')
                          if x.strip()]
                if fields:
                    outcomes['snow_identifier_fields'] = fields
            elif action == 'ignore_host':
                outcomes['ignore_host'] = True
            else:
                outcomes[action] = param
        return outcomes
