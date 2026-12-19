#!/usr/bin/env python3
"""
ServiceNow Export Rules
"""
from ast import literal_eval

import jinja2

from application.helpers.syncer_jinja import render_jinja
from application.modules.rule.rule import Rule


def _dict_fields(param, render):
    """
    The fields of a dict literal parameter, its values rendered one by one
    """
    try:
        as_dict = literal_eval(param)
    except (ValueError, SyntaxError, TypeError):
        return {}
    if not isinstance(as_dict, dict):
        return {}
    return {str(key).strip(): '' if value is None else render(str(value))
            for key, value in as_dict.items() if str(key).strip()}


def parse_field_param(param, render):
    """
    The fields of a snow_field parameter as a dict: a single field:value
    pair, serial_number:{{ serial }}, whose value may contain colons
    itself, or a python dict literal, {'serial_number': '{{ serial }}',
    'location': 'Berlin'}.

    render(template) renders one template with the host attributes and
    raises for an attribute the host does not have: the parameter then
    sets no field at all. A dict is parsed before its values are
    rendered, so a quote in an attribute value cannot add fields.
    Returns {} for something that is neither.
    """
    param = (param or '').strip()
    try:
        # {{ … }}, {% … %} and {# … #} start a template, not a dict
        if param.startswith('{') and param[1:2] not in ('{', '%', '#'):
            return _dict_fields(param, render)
        field, sep, value = render(param).partition(':') if param else ('', '', '')
    except (jinja2.exceptions.TemplateError, TypeError, SyntaxError):
        return {}
    if not sep or not field.strip():
        return {}
    return {field.strip(): value.strip()}


class ServiceNowVariableRule(Rule):
    """
    Build the ServiceNow CI of a host
    """

    name = "ServiceNow -> Export Rules"

    def _render(self, hostname, param, mode='nullify'):
        """
        Render one outcome parameter with the host attributes
        """
        return render_jinja(param or '', mode=mode, replace_newlines=False,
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
                # an attribute the host does not have sets no field at
                # all instead of clearing it in ServiceNow
                outcomes['snow_fields'].update(parse_field_param(
                    param, lambda tpl: self._render(hostname, tpl, mode='raise')))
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
