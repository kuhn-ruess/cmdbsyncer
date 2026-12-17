"""
Editor of the Checkmk Service Discovery rules
"""
from flask_admin.form import rules as form_rules
from flask_login import current_user
from markupsafe import Markup, escape
from wtforms import HiddenField

from application.docu_links import docu_links
from application.modules.rule.views import (
    RuleModelView,
    _modern_rule_form,
    div_close,
    div_open,
)

_LABELS = (
    ('add_new_services', 'new services'),
    ('remove_vanished_services', 'remove vanished'),
    ('update_host_labels', 'host labels'),
)


def _render_discovery_outcomes(_view, _context, model, _name):
    """What the discovery of a matching host may change, in the list"""
    parts = [label for outcome in model.outcomes for field, label in _LABELS
             if getattr(outcome, field, False)]
    return Markup(escape(', '.join(dict.fromkeys(parts)) or 'nothing'))


class CheckmkDiscoveryRuleView(RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Rules deciding which hosts checkmk discover_hosts discovers
    """
    column_exclude_list = [
        'conditions', 'outcomes',
    ]

    column_formatters = {
        **RuleModelView.column_formatters,
        'render_discovery_outcomes': _render_discovery_outcomes,
    }

    column_labels = {
        **RuleModelView.column_labels,
        'render_discovery_outcomes': "Discovery",
    }

    form_overrides = {
        **RuleModelView.form_overrides,
        'render_discovery_outcomes': HiddenField,
    }

    form_rules = [form_rules.HTML(
        f'<a href="{docu_links["cmk_service_discovery"]}" target="_blank" '
        f'class="badge badge-light" style="margin-bottom: 8px;">'
        f'<i class="fa fa-info-circle"></i> Documentation</a>')] + _modern_rule_form(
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
        outcome_title='Discovery',
        outcome_desc='What the service discovery of a matching host may change. '
                     './cmdbsyncer checkmk discover_hosts ACCOUNT (or the cron job '
                     'Checkmk: Service Discovery) discovers the matching hosts that '
                     'are in Checkmk, until a discovery succeeded.',
    )

    form_subdocuments = dict(RuleModelView.form_subdocuments)
    form_subdocuments['outcomes'] = {
        'form_subdocuments': {
            '': {
                'form_args': {
                    'add_new_services': {'label': 'Add new services'},
                    'remove_vanished_services': {'label': 'Remove vanished services'},
                    'update_host_labels': {'label': 'Update host labels'},
                },
            },
        },
    }

    def is_accessible(self):
        """Overwrite"""
        return current_user.is_authenticated and current_user.has_right('checkmk')
