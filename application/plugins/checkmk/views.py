"""
Checkmk Rule Views
"""
# pylint: disable=too-many-lines
# pylint: disable=duplicate-code
import re

import requests
from markupsafe import Markup, escape

from pygments import highlight
from pygments.formatters import HtmlFormatter  # pylint: disable=no-name-in-module
from pygments.lexers import DjangoLexer  # pylint: disable=no-name-in-module

from wtforms import HiddenField, StringField, SelectMultipleField, SelectField, \
    TextAreaField, BooleanField
from wtforms.validators import ValidationError
from flask_admin import BaseView
from flask_admin.form import rules
from flask_admin.model.template import EndpointLinkRowAction
from flask_admin.actions import action
from flask_admin.base import expose
from flask_admin.contrib.mongoengine.filters import (
    BaseMongoEngineFilter,
    BooleanEqualFilter,
    FilterLike,
)
from flask import abort, redirect, url_for, request, render_template, flash

from flask_login import current_user
from application import app
from application.views.default import DefaultModelView
from application.views.template_select import TemplatesMultiSelectField
from application.models.account import Account, CustomEntry
from application.models.host import Host
from application.docu_links import docu_links

from application.modules.rule.views import (
    RuleModelView,
    form_subdocuments_template,
    _render_full_conditions,
    get_rule_json,
    _render_jinja,
)
from application.views._form_sections import modern_form, section
from application.models.project import Project
from application.plugins.ansible.runner import run_playbook
from application.helpers.get_account import mask_account_secrets
from application.helpers.syncer_jinja import check_jinja_syntax
from application.modules.rule.list_source import is_list_rule, rule_uses_list
from application.modules.rule.list_source_views import (
    RULE_MAIN_FIELDS,
    ListSourceViewMixin,
    list_source_rule_form,
)
from .editions import edition_for_version
from .models import (
    action_outcome_types,
    ACTION_CATALOG,
    DEPRECATED_ACTIONS,
    DEPRECATION_WARNING,
    HOST_ATTRIBUTE_SUGGESTIONS,
    CheckmkSite,
    CheckmkSettings,
    CheckmkRuleMngmt,
    CheckmkFolderPool,
    CheckmkSitePool,
    schedule_weekdays,
)
from .folder_attributes import CONTACTGROUP_FLAGS, FOLDER_ATTRIBUTE_CATALOG
from .cmk_rules import (
    HOST_FOLDER,
    label_condition_problems,
    label_suggestions,
    preview_list_rule,
)
from .list_source import OUTCOME_TEMPLATE_FIELDS
from . import download_catalog
from .ssh_key import check_ssh_private_key
from .server_schedule import (
    PLAYBOOK, SkipRun, site_servers, depends_on, dependency_chain, request_run,
)
from .notification_rules import JINJA_FIELDS, validate_outcome_jinja


def _subform_data(subform, name):
    """Stripped value of field ``name`` on an inline outcome subform."""
    field = getattr(subform, name, None)
    return (field.data or '').strip() if field is not None else ''


def _ldap_account_choices():
    """Blank + every enabled LDAP account — feeds the group lookup picker."""
    names = [a.name for a in
             Account.objects(enabled=True, type='ldap').order_by('name')]
    return [('', '— none, users get no mail address —'), *((n, n) for n in names)]


class LdapAccountSelectField(SelectField):  # pylint: disable=too-few-public-methods
    """Dropdown of the LDAP accounts, resolved at render time."""
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('choices', _ldap_account_choices)
        # A saved account that was since disabled or removed must not
        # block editing the rest of the rule.
        kwargs.setdefault('validate_choice', False)
        super().__init__(*args, **kwargs)


def _project_choices():
    """Blank + every existing project — feeds the rule's project picker."""
    names = [p.name for p in Project.objects.order_by('name')]
    return [('', '— none (global) —'), *((n, n) for n in names)]


class ProjectSelectField(SelectField):
    """SelectField populated from the Project collection."""
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('choices', _project_choices)
        # Keep editing a rule whose project was renamed/removed working.
        kwargs.setdefault('validate_choice', False)
        super().__init__(*args, **kwargs)


div_open = rules.HTML('<div class="form-check form-check-inline">')
div_close = rules.HTML("</div>")

# Main card of the rule types without a sort field (BI, Downtimes).
MAIN_FIELDS_WITHOUT_SORT = (
    rules.Field('name'),
    rules.Field('documentation'),
    div_open,
    rules.NestedRule(('enabled', 'last_match')),
    div_close,
)

main_open = rules.HTML('<div class="card">'\
        '<h5 class="card-header">Main Options</h5>'\
        '<div class="card-body">')
main_close = rules.HTML("</div></div><br>")

checkmk_open = rules.HTML('<div class="card">'\
        '<h5 class="card-header">Checkmk Options</h5>'\
        '<div class="card-body">')
checkmkl_close = rules.HTML("</div></div>")

addional_open = rules.HTML('<div class="card">'\
    '<h5 class="card-header">Addional Options</h5>'\
        '<div class="card-body">')
addional_close = rules.HTML("</div></div>")

def _render_dw_rule(_view, _context, model, _name):
    """
    Render Downtime Rule
    """
    html = ""
    for idx, entry in enumerate(model.outcomes):
        idx += 1
        data = [
            ("Instant", f"{entry['instant_days'] or 0}d {entry['instant_hours'] or 0}h"),
        ] if entry['downtime_type'] == 'instant' else [
            ("Every", entry['every']),
            ("Day", entry['start_day']),
            ("Hour", entry['start_time_h']),
            ("Min", entry['start_time_m']),
        ]
        out_lines = ""
        for what, value in data:
            if not value:
                continue
            highlighted = \
                    highlight(value, DjangoLexer(),
                              HtmlFormatter(sytle='colorfull'))
            out_lines += f"{what}: {highlighted}"

        html += f'''
            <div class="card">
              <div class="card-body">
                <p class="card-text">
                 <h6 class="card-subtitle mb-2 text-muted">Downtime {idx}</h6>
                </p>
                  {out_lines}
              </div>
            </div>
            '''

    return Markup(html)


def _render_service_label_rule(_view, _context, model, _name):
    """
    Render Service Label Rule
    """
    html = ""
    for entry in model.outcomes:
        lines = ""
        for what, value in (("Service", entry.service_pattern),
                            ("Label", entry.label_name),
                            ("Value", entry.label_value),
                            ("Host", entry.host_name)):
            if value:
                lines += f"{what}: " + highlight(value, DjangoLexer(),
                                                 HtmlFormatter(sytle='colorfull'))
        html += f'''
            <div class="card">
              <div class="card-body">
                  {lines}
              </div>
            </div>
            '''
    return Markup(html)


def _render_dcd_rule(_view, _context, model, _name):
    """
    Render Downtime Rule
    """

    html = ""
    for entry in model.outcomes:
        dcd_id = \
                highlight(str(entry['dcd_id']), DjangoLexer(),
                          HtmlFormatter(sytle='colorfull'))
        title  = \
                highlight(str(entry['title']), DjangoLexer(),
                          HtmlFormatter(sytle='colorfull'))
        html += f'''
            <div class="card">
              <div class="card-body">
                <p class="card-text">
                 <h6 class="card-subtitle mb-2 text-muted">{dcd_id}</h6>
                 {title}
                </p>
              </div>
            </div>
            '''
    return Markup(html)

def _render_bi_rule(_view, _context, model, _name):
    """
    Render BI Rule
    """
    html = '''
        <div class="card">
            <div class="card-body">
            <p class="card-text">
            <ul class="list-group">
    '''
    for idx, entry in enumerate(model.outcomes):
        html += f"<li class='list-group-item'>{idx}: {escape(entry['description'])}</li>"
    html += '''
            </ul>
            </p>
            </div>
        </div>
    '''
    return Markup(html)

def _render_checkmk_outcome(_view, _context, model, _name):
    """
    Render Checkmk outcomes
    """
    html = ""
    for entry in model.outcomes:
        name = escape(dict(action_outcome_types).get(entry.action, entry.action))
        highlighted_param = ""
        if entry.action_param:
            highlighted_param = highlight(
                str(entry.action_param),
                DjangoLexer(),
                HtmlFormatter(sytle='colorfull')
            )
        html += f'''
            <div class="card">
              <div class="card-body">
                <p class="card-text">
                 <h6 class="card-subtitle mb-2 text-muted">{name}</h6>
                </p>
                <p class="card-text">
                {highlighted_param}
                </p>
              </div>
            </div>
            '''

    return Markup(html)

def _render_group_outcome(_view, _context, model, _name):
    """
    Render Group Outcome
    """
    entry = model.outcome
    if not entry:
        return Markup('<span class="text-muted">—</span>')
    html = f'''
        <div class="card">
            <div class="card-body">
            <p class="card-text">
                <h6 class="card-subtitle mb-2 text-muted">{escape(entry.group_name)}</h6>
            </p>
            <p class="card-text">
            <ul>
            {''.join(f"<li>Foreach: {escape(source.foreach_type)}: "
                     f"{escape(source.foreach)}</li>"
                     for source in entry.foreach_list or [])}
            <li>Jinja Name Rewrite: {escape(entry.rewrite)}</li>
            <li>Jinja Title Rewrite: {escape(entry.rewrite_title)}</li>
            </ul>
            </p>
            </div>
        </div>
    '''
    return Markup(html)


class CheckmkRuleView(RuleModelView):
    """
    Custom Rule Model View
    """

    edit_template = 'admin/model/checkmk_rule_edit.html'
    create_template = 'admin/model/checkmk_rule_create.html'

    def render(self, template, **kwargs):
        """Feed the action catalog + deprecation info to the edit/create forms."""
        kwargs.setdefault('action_catalog', ACTION_CATALOG)
        kwargs.setdefault('deprecated_actions', sorted(DEPRECATED_ACTIONS))
        kwargs.setdefault('deprecation_warning', DEPRECATION_WARNING)
        # Folder builder: the typical folder attributes and the contactgroups
        # sub-fields, so move_folder/create_folder can be edited per folder
        # instead of hand-writing the |{...} dict.
        kwargs.setdefault('folder_attribute_catalog', FOLDER_ATTRIBUTE_CATALOG)
        kwargs.setdefault('contactgroup_flags', CONTACTGROUP_FLAGS)
        # Pool actions get live suggestions (the pools already defined) or a
        # "no pools yet" warning, so the operator knows what to type/create.
        kwargs.setdefault('pool_suggestions', {
            'folder_pool': [
                p.folder_name for p in
                CheckmkFolderPool.objects(enabled=True)
                .only('folder_name').order_by('folder_name')
            ],
            'site_pool': [
                p.name for p in
                CheckmkSitePool.objects(enabled=True)
                .only('name').order_by('name')
            ],
        })
        return super().render(template, **kwargs)

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        self.column_formatters.update({
            'render_checkmk_outcome': _render_checkmk_outcome,
        })

        self.form_overrides.update({
            'render_checkmk_outcome': HiddenField,
        })

        self.column_labels.update({
            'render_checkmk_outcome': "Checkmk Outcomes",
        })

        base_config = dict(self.form_subdocuments)
        base_config.update({
            'outcomes': {
                'form_subdocuments' : {
                    '': {
                        'form_overrides' : {
                            #'action_param': StringField,
                        }
                    },
                }
            }
        })
        self.form_subdocuments = base_config

        super().__init__(model, **kwargs)

    def rule_import_problems(self, model):
        """Malformed folder options, see ``validate_form``."""
        # pylint: disable-next=import-outside-toplevel
        from .rules import validate_folder_option_param
        problems = super().rule_import_problems(model)
        for outcome in model.outcomes:
            if outcome.action in ('move_folder', 'create_folder'):
                if error := validate_folder_option_param(outcome.action_param or ''):
                    problems.append(error)
        return problems

    def validate_form(self, form):
        """
        Reject saves whose move_folder/create_folder outcome carries malformed
        folder options (unbalanced braces, or ``contactgroups`` as a bare list).
        Doing it here keeps Flask-Admin's flow intact — the user sees a flash
        and stays on the edit form with their inputs preserved — instead of the
        options being silently dropped at export time.
        """
        if not super().validate_form(form):
            return False
        # pylint: disable-next=import-outside-toplevel
        from .rules import validate_folder_option_param
        outcomes = getattr(form, 'outcomes', None)
        if outcomes is not None and getattr(outcomes, 'entries', None):
            for entry in outcomes.entries:
                entry_form = getattr(entry, 'form', None)
                if entry_form is None:
                    continue
                action_field = getattr(entry_form, 'action', None)
                param_field = getattr(entry_form, 'action_param', None)
                outcome_action = action_field.data if action_field is not None else None
                # Block saving rules that still use a deprecated action. This
                # forces a migration before the action is removed with 4.4.
                if outcome_action in DEPRECATED_ACTIONS:
                    flash(
                        f"Action '{outcome_action}' is deprecated and {DEPRECATION_WARNING}. "
                        "Please migrate this rule to a supported action before saving.",
                        'danger')
                    return False
                if outcome_action not in ('move_folder', 'create_folder'):
                    continue
                param = param_field.data if param_field is not None else ''
                error = validate_folder_option_param(param)
                if error:
                    flash(error, 'danger')
                    return False
        return True

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


_RULE_MNGMT_CARD_CSS = (
    '<style>'
    '.cmk-rule-card{max-width:100%;margin-bottom:6px;}'
    '.cmk-rule-card .card-title{font-size:0.95rem;margin:0;'
    'word-break:break-all;overflow-wrap:anywhere;}'
    '.cmk-rule-card .card-body{padding:8px 12px;}'
    '.cmk-rule-card ul{margin:4px 0 0;padding-left:20px;}'
    '.cmk-rule-card li{word-break:break-word;overflow-wrap:anywhere;}'
    '.cmk-rule-card .highlight{max-width:100%;overflow-x:auto;'
    'background:rgba(127,127,127,0.15);padding:2px 6px;border-radius:3px;'
    'display:inline-block;vertical-align:top;color:inherit;}'
    '.cmk-rule-card .highlight pre{margin:0;white-space:pre-wrap;'
    'word-break:break-all;}'
    '.cmk-rule-folder{font-size:0.85rem;margin:2px 0 4px;'
    'word-break:break-all;overflow-wrap:anywhere;opacity:0.85;}'
    '.cmk-rule-folder code{background:rgba(127,127,127,0.15);'
    'padding:1px 5px;border-radius:3px;color:inherit;}'
    '</style>'
)


def _render_rule_mngmt_outcome(_view, _context, model, _name):
    """
    Render Group Outcome — long ruleset names / value templates wrap
    inside the card instead of overflowing the table column.
    """
    html = [_RULE_MNGMT_CARD_CSS]
    for _idx, rule in enumerate(model.outcomes):
        value_template = highlight(
            rule.value_template, DjangoLexer(),
            HtmlFormatter(sytle='colorfull'),
        )
        # The folder decides where the rule ends up in Checkmk — show it
        # right under the ruleset instead of forcing a click into the edit
        # form. Index only when it's actually set (0 = top of the folder).
        folder = escape(rule.folder or '/')
        index = f' &middot; Index {rule.folder_index}' if rule.folder_index else ''
        html.append(f'''
           <div class="card cmk-rule-card">
             <div class="card-body">
               <h5 class="card-title mb-2">{escape(rule.ruleset)}</h5>
               <div class="cmk-rule-folder">
                 <i class="fa fa-folder-o"></i> <code>{folder}</code>{index}
               </div>
               <ul>
                <li><b>Template</b>: {value_template}</li>
        ''')
        if rule.loop_over_list:
            html.append(
                f'<li><b>Loop over</b>: {escape(rule.list_to_loop)}</li>'
            )
        html.append('</ul>')
        html.append(
            '<h6 class="card-subtitle mb-2 mt-2">Conditions:</h6><ul>'
        )
        if rule.condition_host:
            html.append(f'<li><b>Host</b>: {escape(rule.condition_host)}</li>')
        if rule.condition_label_template:
            html.append(
                f'<li><b>Host Label</b>: {escape(rule.condition_label_template)}</li>'
            )
        if rule.condition_service:
            html.append(
                f'<li><b>Service</b>: {escape(rule.condition_service)}</li>'
            )
        if rule.condition_service_label:
            html.append(
                f'<li><b>Service Label</b>: {escape(rule.condition_service_label)}</li>'
            )
        html.append('</ul></div></div>')
    return Markup(''.join(html))

FOREACH_PLACEHOLDER = (
    'Name of Attribute, Attribute Value or Lookup Table, '
    'depending on Foreach Type. You can use *. '
    'Several names separated by comma'
)


class CheckmkGroupRuleView(RuleModelView):
    """
    Custom Group Model View
    """
    column_default_sort = "name"

    column_exclude_list = [
        'conditions', 'outcomes', 'outcome',
    ]

    form_subdocuments = {
        'outcome': {
            'form_excluded_columns': ['foreach_type', 'foreach'],
            'form_overrides': {
                'rewrite': StringField,
                'rewrite_title': StringField,
            },
            'form_widget_args': {
                'rewrite': {'placeholder': '{{name}}'},
                'rewrite_title': {'placeholder': '{{name}}'},
            },
            'form_args': {
                'foreach_list': {'label': 'Foreach'},
            },
            'form_subdocuments': {
                'foreach_list': {
                    'form_subdocuments': {
                        '': {
                            'form_overrides': {
                                'foreach': StringField,
                            },
                            'form_widget_args': {
                                'foreach': {'placeholder': FOREACH_PLACEHOLDER},
                            },
                        },
                    },
                },
            },
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_groups"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Main Options',
                    'Name, description and activation.',
                    [rules.Field('name'),
                     rules.Field('documentation'),
                     rules.Field('enabled')]),
            section('2', 'out', 'Group Outcome',
                    'Create host/contact/service groups for hosts this '
                    'rule matches on.',
                    [rules.Field('outcome')]),
        ),
    ]


    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        # Default Form rules not match for the Fields of this Form
        #self.form_rules = []

        self.column_formatters.update({
            'render_checkmk_group_outcome': _render_group_outcome,
        })

        self.form_overrides.update({
            'render_checkmk_group_outcome': HiddenField,
            'name': StringField,
        })


        self.column_labels.update({
            'render_checkmk_group_outcome': "Create following Groups",
        })

        super().__init__(model, **kwargs)

    def create_form(self, obj=None):
        """A new rule starts with one Foreach to fill in."""
        form = super().create_form(obj)
        if not form.outcome.foreach_list.entries:
            form.outcome.foreach_list.append_entry()
        return form

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')



def _render_user_generation_outcome(_view, _context, model, _name):
    """
    Render User Generation Outcome
    """
    entry = model.outcome
    if not entry:
        return Markup('<span class="text-muted">—</span>')
    ldap = escape(entry.ldap_account) if entry.ldap_account \
            else '— none, users get no mail address —'
    html = f'''
        <div class="card">
            <div class="card-body">
            <p class="card-text">
            <ul>
            {''.join(f"<li>Foreach: {escape(source.foreach_type)}: "
                     f"{escape(source.foreach)}</li>"
                     for source in entry.foreach_list or [])}
            <li>Jinja User ID: {escape(entry.rewrite_user_id)}</li>
            <li>Jinja Full Name: {escape(entry.rewrite_full_name)}</li>
            <li>Jinja Mail: {escape(entry.rewrite_email)}</li>
            <li>Group Data from LDAP Account: {ldap}</li>
            </ul>
            </p>
            </div>
        </div>
    '''
    return Markup(html)


class CheckmkUserGenerationRuleView(RuleModelView):
    """
    Custom User Generation Model View
    """
    # The preview belongs to the rules as a whole, not into one of them:
    # it answers what the enabled rules together would create.
    list_template = 'admin/checkmk_user_generation_rule_list.html'

    column_default_sort = "name"

    column_exclude_list = [
        'conditions', 'outcomes', 'outcome',
    ]

    form_subdocuments = {
        'outcome': {
            'form_excluded_columns': ['foreach_type', 'foreach'],
            'form_overrides': {
                'rewrite_group_name': StringField,
                'rewrite_user_id': StringField,
                'rewrite_full_name': StringField,
                'rewrite_email': StringField,
                'rewrite_pager_address': StringField,
                'ldap_account': LdapAccountSelectField,
                'ldap_base_dn': StringField,
                'ldap_group_filter': StringField,
                'ldap_name_attribute': StringField,
                'ldap_attributes': StringField,
            },
            'form_args': {
                'foreach_list': {
                    'label': '1. Where the group names sit',
                    'description': (
                        'One entry per source, all of them are read.'
                        ' Attribute Name: your hosts carry something like'
                        ' ldap_group: grp-dba \u2014 pick this one, with'
                        ' ldap_group as name. Attribute Value: they carry'
                        ' grp-dba: ldap_group. Value in List: one attribute'
                        ' holds several groups, comma separated. Lookup'
                        ' Table: the first column of every row is a group,'
                        ' its columns are variables of the user fields.'
                        ' Several names separated by comma; a trailing *'
                        ' takes every attribute starting with it.'
                    ),
                },
                'rewrite_group_name': {
                    'label': 'Rewrite the group name (optional)',
                    'description': (
                        'Jinja, run before the group is searched, for'
                        ' hosts that carry the name in a different shape'
                        ' than the directory uses. {{name}} is the value'
                        ' of the attribute, so'
                        ' {{name|replace("grp-", "")}} drops a prefix and'
                        ' {{name.split("@")[0]}} cuts off a domain.'
                        ' Anything it cannot produce for a value \u2014 a'
                        ' variable the hosts do not carry, an expression'
                        ' that fails on it \u2014 counts as empty, and an'
                        ' empty result skips that value: no group is'
                        ' searched and no user is created for it.'
                    ),
                },
                'ldap_account': {
                    'label': '3. Look the groups up in this LDAP account',
                    'description': (
                        'The account contributes the address and the'
                        ' credentials, nothing else \u2014 where the groups'
                        ' are and how they are read is the four fields'
                        ' below. Everything a group carries then becomes a'
                        ' variable of the Jinja fields further down. Leave'
                        ' empty to create the users from the group names'
                        ' alone, without any directory data.'
                    ),
                },
                'ldap_base_dn': {
                    'label': 'Group base DN',
                    'description': (
                        'The subtree the groups live in, for example'
                        ' ou=groups,dc=example,dc=com. Empty falls back to'
                        ' the base DN of the account.'
                    ),
                },
                'ldap_group_filter': {
                    'label': 'Group search filter',
                    'description': (
                        'LDAP filter picking the group objects, for example'
                        ' (objectClass=group). The search filter of the'
                        ' account is never used here \u2014 it matches the'
                        ' imported hosts, not their groups.'
                    ),
                },
                'ldap_name_attribute': {
                    'label': 'Group name attribute',
                    'description': (
                        'The attribute your host attribute values are'
                        ' matched against. cn in most directories,'
                        ' sAMAccountName in some Active Directories.'
                    ),
                },
                'ldap_attributes': {
                    'label': 'Attributes to read',
                    'description': (
                        'Comma separated. Empty reads everything the group'
                        ' has \u2014 narrow it when your groups carry large'
                        ' multi-valued attributes such as member.'
                    ),
                },
                'rewrite_user_id': {
                    'label': '4. Checkmk user ID',
                    'description': (
                        'Jinja. {{name}} names the user after the group as'
                        ' it was searched, {{original_name}} after the'
                        ' value the host carried before the rewrite.'
                        ' cg_{{name}} or {{sAMAccountName}} work just as'
                        ' well.'
                    ),
                },
                'rewrite_full_name': {
                    'label': 'Full name',
                    'description': (
                        'Jinja. What Checkmk shows in its user list, for'
                        ' example {{description}}.'
                    ),
                },
                'rewrite_email': {
                    'label': 'Mail address',
                    'description': (
                        'Jinja, usually {{mail}}. A template that renders'
                        ' to nothing leaves the field as it is instead of'
                        ' emptying it.'
                    ),
                },
                'rewrite_pager_address': {
                    'label': 'Pager address',
                    'description': (
                        'Jinja, for a group carrying a second contact'
                        ' route. Leave empty if you do not use it.'
                    ),
                },
                'roles': {
                    'label': 'Checkmk roles',
                    'description': 'Roles every generated user is given.',
                },
                'contact_groups': {
                    'label': 'Contact groups',
                    'description': (
                        'Contact groups every generated user is put into.'
                    ),
                },
                'disable_login': {
                    'label': 'No login',
                    'description': (
                        'Generated users are notification contacts, not'
                        ' people logging in. Uncheck only if they should'
                        ' be able to log into Checkmk.'
                    ),
                },
            },
            'form_subdocuments': {
                'foreach_list': {
                    'form_subdocuments': {
                        '': {
                            'form_overrides': {
                                'foreach': StringField,
                            },
                            'form_widget_args': {
                                'foreach': {'placeholder': 'ldap_group'},
                            },
                        },
                    },
                },
            },
            'form_widget_args': {
                'rewrite_group_name': {'placeholder': '{{name}}'},
                'ldap_base_dn': {'placeholder': 'ou=groups,dc=example,dc=com'},
                'ldap_group_filter': {'placeholder': '(objectClass=group)'},
                'ldap_name_attribute': {'placeholder': 'cn'},
                'ldap_attributes': {'placeholder': 'all attributes'},
                'rewrite_user_id': {'placeholder': '{{name}}'},
                'rewrite_full_name': {'placeholder': '{{name}}'},
                'rewrite_email': {'placeholder': '{{mail}}'},
                'rewrite_pager_address': {'placeholder': '{{telephoneNumber}}'},
            }
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_user_generation"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a> '
                   f'<a href="/admin/ldap_search/?mode=group" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-search"></i> Look up what a group carries '
                   f'in the directory</a>'),
        *modern_form(
            section('1', 'main', 'Main Options',
                    'Name, description and activation.',
                    [rules.Field('name'),
                     rules.Field('documentation'),
                     rules.Field('enabled')]),
            section('2', 'out', 'One User per LDAP Group',
                    'Your hosts carry LDAP group names in an attribute. This '
                    'creates one Checkmk user per group found. Every Jinja '
                    'field below sees the same variables: {{name}} for the '
                    'group name as it was searched, {{original_name}} for the '
                    'value the host carried, plus every attribute the group '
                    'itself has in the directory \u2014 {{mail}}, '
                    '{{description}}, {{dn}} and whatever else the attribute '
                    'list below reads.',
                    [rules.Field('outcome')]),
        ),
    ]

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        self.column_formatters.update({
            'render_checkmk_user_generation_outcome': _render_user_generation_outcome,
        })

        self.form_overrides.update({
            'render_checkmk_user_generation_outcome': HiddenField,
            'name': StringField,
        })

        self.column_labels.update({
            'render_checkmk_user_generation_outcome': "Create following Users",
        })

        super().__init__(model, **kwargs)

    def create_form(self, obj=None):
        """A new rule starts with one Foreach to fill in."""
        form = super().create_form(obj)
        if not form.outcome.foreach_list.entries:
            form.outcome.foreach_list.append_entry()
        return form

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


bi_rule_template = form_subdocuments_template.copy()
bi_rule_template.update({
        'outcomes' : {
            'form_subdocuments' : {
                '': {
                    'form_widget_args': {
                        'rule_template' : {"rows": 10},
                    },
                }
            }
        }
    })

class CheckmkBiRuleView(ListSourceViewMixin, DefaultModelView):  # pylint: disable=too-many-ancestors
    """
    Custom BI Rule View
    """
    list_source_creates = 'BI object'
    list_source_per_outcome = True
    list_source_main_fields = MAIN_FIELDS_WITHOUT_SORT
    list_source_help_items = (
        'Objects with the same ID are created once.',
    )
    list_source_outcome = ('BI Rule', 'Business Intelligence object pushed into Checkmk.')
    list_source_template_fields = (('rule_template', 'Template'),)
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }


    form_excluded_columns = (
        'render_full_conditions',
        'render_cmk_bi_aggregation',
    )

    column_editable_list = [
        'enabled',
    ]

    form_subdocuments = bi_rule_template

    column_formatters = {
        'render_full_conditions': _render_full_conditions,
        'render_cmk_bi_rule': _render_bi_rule,
    }

    column_labels = {
        'render_cmk_bi_rule': "Rules",
        'render_full_conditions': "Conditions",
    }

    column_exclude_list = [
        'conditions', 'outcomes',
    ]

    form_overrides = {
        'render_cmk_bi_rule': HiddenField,
    }

    def on_model_change(self, form, model, is_created):
        """
        Cleanup Inputs
        """
        for rule in model.outcomes:
            rule.rule_template = rule.rule_template.replace('\\n',' ')
            rule.rule_template = rule.rule_template.replace('false','False')
            rule.rule_template = rule.rule_template.replace('true','True')

        return super().on_model_change(form, model, is_created)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')



class FilterRulesetContains(BaseMongoEngineFilter):
    """Substring filter against any outcome's ruleset on a CheckmkRuleMngmt
    document. Uses `__raw__` because mongoengine's keyword form is
    fiddly on embedded ListField regex matches."""

    def apply(self, query, value):
        value = (value or '').strip()
        if not value:
            return query
        return query.filter(__raw__={
            'outcomes': {
                '$elemMatch': {
                    'ruleset': {'$regex': value, '$options': 'i'},
                },
            },
        })

    def operation(self):
        return "contains"


# What a row of a Setup Rule's list does, shown above its List field.
SETUP_RULE_LIST_HELP = (
    'A row whose Value, service or host name condition renders empty '
    'creates no rule (otherwise it would apply to every service or host).',
    '<b>Rows that only differ in the service name are joined</b> into one '
    'Checkmk rule matching all of their services; identical rules are '
    'created once.',
    '<b>Changing the list later:</b> the next <code>checkmk export_rules'
    '</code> creates the rules of new rows, updates changed ones and removes '
    'the rules this Setup Rule created for rows that are gone.',
    '<b>Debugging:</b> <span id="list-rule-debug-slot">after saving, the '
    'bug icon of this rule in the Setup Rules list</span> opens its debug '
    'page: every row with the number of rules it produced and the Checkmk '
    'rules the export would send, without touching Checkmk. To compare with '
    'Checkmk, run <code>checkmk export_rules &lt;account&gt; --dry-run</code>.',
    'Checkmk compares service names as regex prefix: add <code>$</code> for '
    'an exact match, e.g. <code>{{ service }}$</code>.',
)


class CheckmkMngmtRuleView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Management of Rules inside Checkmk
    """
    list_template = 'admin/checkmk_rule_mngmt_list.html'
    edit_template = 'admin/model/checkmk_rule_mngmt_edit.html'
    create_template = 'admin/model/checkmk_rule_mngmt_create.html'

    # Group the listing by the rule's ruleset so rules of the same
    # Checkmk ruleset land next to each other. `primary_ruleset` is
    # denormalised in on_model_change; legacy rows are backfilled
    # lazily by `get_query` below. The field itself is hidden from
    # the form and the column list — operators only see/edit the
    # ruleset on the single outcome.
    column_default_sort = ('primary_ruleset', False)

    column_exclude_list = list(RuleModelView.column_exclude_list) + ['primary_ruleset']
    form_excluded_columns = ('primary_ruleset',)

    column_searchable_list = ('name', 'primary_ruleset', 'project')

    def init_search(self):
        """
        Bypass Flask-Admin's strict `type(p) in allowed_search_types`
        check — flask-mongoengine wraps StringField in a subclass that
        fails identity comparison and raises
        "Can only search on text columns. Failed to setup search for
        StringField …". Mirrors the same workaround used by
        `HostnameAndLabelSearchMixin` on the host views.
        """
        for name in self.column_searchable_list or []:
            field = self.model._fields.get(name) if isinstance(name, str) else name
            if field is None:
                raise ValueError(f"Invalid search field: {name!r}")
            self._search_fields.append(field)
        return bool(self._search_fields)

    def _search(self, query, search_term):
        """
        Match `name` OR `primary_ruleset` OR any outcome's `ruleset`.
        Without this override the toolbar quick-search would only hit
        the two top-level columns and miss rules whose ruleset the
        operator is typing — exactly what people expect when looking
        for "all my labels rules" or similar.
        """
        term = (search_term or '').strip()
        if not term:
            return query
        regex = {'$regex': term, '$options': 'i'}
        return query.filter(__raw__={
            '$or': [
                {'name': regex},
                {'primary_ruleset': regex},
                {'outcomes.ruleset': regex},
                {'project': regex},
            ],
        })

    def get_query(self):
        """Backfill `primary_ruleset` on legacy rows so existing data
        sorts/searches without a separate one-shot migration. Uses an
        atomic update per row instead of `.save()` so the partial
        `only('id', 'outcomes')` fetch can't trip Document-level
        validation (e.g. the required `name` field)."""
        legacy = CheckmkRuleMngmt.objects(
            primary_ruleset__exists=False,
        ).only('id', 'outcomes')
        for stale in legacy:
            value = stale.outcomes[0].ruleset if stale.outcomes else ''
            CheckmkRuleMngmt.objects(id=stale.id).update_one(
                set__primary_ruleset=value or '',
            )
        return super().get_query()

    column_filters = (
        FilterLike("name", 'Name'),
        FilterLike("project", 'Project'),
        BooleanEqualFilter("enabled", 'Enabled'),
        FilterRulesetContains("outcomes.ruleset", 'Ruleset'),
    )

    @expose('/_ruleset_choices')
    def ruleset_choices(self):
        """JSON list of distinct rulesets currently in use — feeds the
        ruleset filter's <datalist> autocomplete on the list view."""
        seen = set()
        for rule in CheckmkRuleMngmt.objects.only('outcomes.ruleset'):
            for outcome in rule.outcomes or []:
                if outcome.ruleset:
                    seen.add(outcome.ruleset)
        return {'rulesets': sorted(seen)}

    @expose('/_ruleset_catalog')
    def ruleset_catalog(self):
        """Version-tagged catalog of every known Checkmk ruleset plus example
        value templates — feeds the ruleset autocomplete on the edit form.
        Data comes entirely from the JSON files under the plugin's data/ dir
        (regenerate with `checkmk export_rulesets <account>`). Imported
        lazily so loading this view module in isolation (unit tests, CLI)
        doesn't pull in the Checkmk request stack."""
        # pylint: disable=import-outside-toplevel
        from .rulesets_catalog import load_catalog
        return load_catalog()

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_setup_rules"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *list_source_rule_form(
            main_fields=[
                rules.Field('name'),
                rules.Field('documentation'),
                rules.Field('project'),
                div_open,
                rules.NestedRule(('enabled', 'last_match', 'static_rule',
                                  'per_template')),
                div_close,
            ],
            creates='Checkmk rule',
            help_items=SETUP_RULE_LIST_HELP,
            outcome=('Checkmk Setup Rule',
                     'The actual ruleset entry to create inside Checkmk.'),
        ),
    ]

    list_source_template_fields = OUTCOME_TEMPLATE_FIELDS
    list_source_placeholder = 'service;level\nDisk C:;gold\nCPU load;silver'

    jinja_help_fields = ('value_template', 'folder')
    jinja_help_note = ('Per host the host attributes are the variables, from '
                       'a pasted list its columns (HOSTNAME and HOST_FOLDER '
                       'are not set there).')
    jinja_help_variables = 'SETUP_RULE_VARIABLES'
    jinja_help_extra = (('Passwords in the value', 'CHECKMK_RULE_PASSWORDS'),)

    @expose('/_label_suggestions')
    def label_suggestions(self):
        """Keys, or with ``key`` the values, the label condition editor
        of the form suggests for host (``kind=host``) or service labels."""
        return {'suggestions': label_suggestions(request.args.get('kind'),
                                                 request.args.get('key'))}

    def __init__(self, model, **kwargs):
        """
        Update elements
        """

        self.column_formatters.update({
            'render_cmk_rule_mngmt': _render_rule_mngmt_outcome,
        })
        # Debug page of the rule, next to the inherited row actions.
        self.column_extra_row_actions = [
            *(self.column_extra_row_actions or []),
            EndpointLinkRowAction("fa fa-bug", ".list_rule_debug",
                                  title="Debug this rule"),
        ]

        self.form_overrides.update({
            'render_cmk_rule_mngmt': HiddenField,
            'project': ProjectSelectField,
        })

        self.column_labels.update({
            'render_cmk_rule_mngmt': "Create following Rules",
        })

        self.form_descriptions = dict(getattr(self, 'form_descriptions', {}) or {})
        self.form_descriptions['static_rule'] = (
            "Host-independent rule: render once and always create it, "
            "ignoring the host match conditions. Use only when the "
            "outcome templates reference no host attributes — it skips "
            "the per-host calculation entirely."
        )
        self.form_descriptions['per_template'] = (
            "Evaluate the rule once per CMDB template of the host, each "
            "time with only that template's labels, so the values of two "
            "templates using the same attributes (a contact group and its "
            "services) never end up in one Checkmk rule. A host without "
            "templates gets the rule once. Has no effect on a Static Rule."
        )
        self.form_descriptions['project'] = (
            "Assign this rule to a Project. Project rules are exported "
            "by the normal 'export_rules' run, but only to the accounts the "
            "project's account filter allows (empty filter = all accounts)."
        )

        base_config = dict(self.form_subdocuments)
        base_config.update({
            'outcomes': {
                'form_subdocuments' : {
                    '': {
                        # `loop_over_list` is derived from `list_to_loop` in
                        # on_model_change: the loop is active whenever an
                        # attribute is named, so the extra checkbox only ever
                        # confused operators (checked + empty = silently no
                        # loop). Hide it and let the single field speak.
                        'form_excluded_columns': ['loop_over_list'],
                        'form_overrides' : {
                            'ruleset': StringField,
                            'folder': StringField,
                            'condition_host': StringField,
                            'create_host_templates': TemplatesMultiSelectField,
                            'list_to_loop': StringField,
                            'value_template': TextAreaField,
                            'condition_label_template': StringField,
                            'condition_service_label': StringField,
                            'condition_service': StringField,
                        },
                        'form_args': {
                            'create_condition_hosts': {
                                'label': 'Create missing Hosts',
                                'description': (
                                    'The export of the rules creates the hosts'
                                    ' named in Condition — Host name as CMDB'
                                    ' hosts if the Syncer does not know them yet.'
                                    ' Regular expressions are left out.'
                                ),
                            },
                            'create_host_templates': {
                                'label': 'Templates of created Hosts',
                                'description': (
                                    'Optional. The CMDB Templates a created host'
                                    ' gets its attributes from. Hosts that'
                                    ' already exist stay as they are.'
                                ),
                            },
                            'keep_value': {
                                'label': 'Keep manual Value',
                                'description': (
                                    'Write the Value only once, when the rule is'
                                    ' first created. On later syncs the rule is'
                                    ' kept but its Value is no longer overwritten,'
                                    ' so it can be adjusted in Checkmk. A hint is'
                                    ' added to the rule comment.'
                                ),
                            },
                            'enforce_value': {
                                'label': 'Enforce exact Value',
                                'description': (
                                    'Compare the Value exactly. By default keys'
                                    ' which exist only in Checkmk count as'
                                    ' defaults of the ruleset, so keys you remove'
                                    ' from the Value Template are not applied.'
                                    ' Enable this to push removals as well —'
                                    ' but if Checkmk adds defaults to this'
                                    ' ruleset, the rule is rewritten on every run.'
                                ),
                            },
                            'list_to_loop': {
                                'label': 'Loop over List (Attribute or Jinja)',
                                'description': (
                                    'Optional. Creates one rule per list entry.'
                                    ' Either the name of a Host Attribute'
                                    ' holding the list (a list or a comma'
                                    ' separated string), or several names'
                                    ' separated by commas, e.g.'
                                    ' services, extra_services: their entries'
                                    ' are merged, a missing attribute adds'
                                    ' nothing. Or, as soon as it contains'
                                    ' Jinja, any expression rendering to a list or'
                                    ' a comma separated string, with all host'
                                    ' attributes and filters available, e.g.'
                                    ' {{ get_list(services)|reject("equalto",'
                                    ' "web")|join(",") }}. In every template'
                                    ' below use'
                                    ' {{ loop }} for the current entry and'
                                    ' {{ loop_idx }} for its 0-based index.'
                                    ' Leave empty to create a single rule.'
                                ),
                            },
                            # The four conditions restrict WHERE the created
                            # Checkmk rule applies. Empty = no restriction on
                            # that dimension. All support Jinja. The label
                            # fields expect key:value; the confusing part is
                            # that "condition_label_template" is a HOST label
                            # while "condition_service_label" is a SERVICE
                            # label, and comma means OR for names but AND for
                            # service labels — so spell all of that out.
                            'condition_host': {
                                'label': 'Condition — Host name',
                                'description': (
                                    'Optional. Only apply to these hosts.'
                                    ' Comma-separated = any of them matches (OR).'
                                    ' Jinja supported; {{ HOSTNAME }} is the'
                                    ' current host. Empty = no host-name condition.'
                                ),
                            },
                            'folder': {
                                'description': (
                                    'Checkmk folder the rule is created in, e.g.'
                                    ' /linux. Jinja supported. {{ HOST_FOLDER }}'
                                    ' is the folder the host lands in (Export'
                                    ' Rules: Move to Folder or Pool Folder), only'
                                    ' for rules rendered per host.'
                                ),
                            },
                            'condition_label_template': {
                                'label': 'Condition — Host label',
                                'description': (
                                    'Optional. Only apply to hosts carrying these'
                                    ' labels: key and value per label, + adds one,'
                                    ' all must match (AND). Suggested from the'
                                    ' existing labels, Jinja works in both. Empty ='
                                    ' no host-label condition.'
                                ),
                            },
                            'condition_service': {
                                'label': 'Condition — Service name',
                                'description': (
                                    'Optional. For service rulesets only: apply'
                                    ' to these services. Comma-separated = any of'
                                    ' them matches (OR). Jinja supported. Empty ='
                                    ' no service-name condition.'
                                ),
                            },
                            'condition_service_label': {
                                'label': 'Condition — Service label',
                                'description': (
                                    'Optional. For service rulesets only: apply'
                                    ' to services carrying these labels: key and'
                                    ' value per label, + adds one, all must match'
                                    ' (AND). Suggested from the labels other Setup'
                                    ' Rules use, Jinja works in both. Empty = no'
                                    ' service-label condition.'
                                ),
                            },
                        },
                        'form_widget_args': {
                            'list_to_loop': {
                                'placeholder': (
                                    'list_attribute, other_list_attribute or'
                                    ' {{ get_list(services)|join(",") }}'
                                    ' — one rule per entry, empty = single rule'
                                )
                            },
                            'value_template': {
                                'placeholder': (
                                    'Jinja. In loop mode use {{ loop }} for the'
                                    ' current entry and {{ loop_idx }} for its index.'
                                ),
                                'rows': 10,
                                'style': 'font-family: monospace; white-space: pre;',
                            },
                            'condition_label_template': {
                                'placeholder': 'key:value, key:value (comma = AND)'
                            },
                            'condition_host': {
                                'placeholder': (
                                    '{{ HOSTNAME }} or host1, host2 (comma = OR)'
                                )
                            },
                            'condition_service': {
                                'placeholder': (
                                    'e.g. CPU load, Memory (comma = OR)'
                                )
                            },
                            'condition_service_label': {
                                'placeholder': (
                                    'key:value, key:value (comma = AND)'
                                )
                            },
                        }
                    },
                }
            }
        })
        self.form_subdocuments = base_config


        super().__init__(model, **kwargs)

    def scaffold_form(self):
        """
        Build the form class normally, then drop `min_entries` on the
        `outcomes` inline list so the operator can remove every entry,
        including the last one. Patching the field's kwargs dict
        sidesteps the
        "got multiple values for keyword argument 'min_entries'"
        crash that `form_args` runs into.
        """
        form_class = super().scaffold_form()
        outcomes_field = getattr(form_class, 'outcomes', None)
        if outcomes_field is not None:
            outcomes_field.kwargs['min_entries'] = 0
        return form_class

    def rule_import_problems(self, model):
        """Outcomes of one rule target one ruleset, see ``validate_form``."""
        problems = super().rule_import_problems(model)
        if len({(outcome.ruleset or '').strip() for outcome in model.outcomes}) > 1:
            problems.append("All outcomes on a rule must use the same Ruleset")
        return problems

    def validate_form(self, form):
        """
        Reject saves where outcomes target different rulesets. Doing
        the check here (instead of raising from `on_model_change`)
        keeps Flask-Admin's standard validation flow intact —
        the user sees a flash and stays on the edit form with their
        inputs preserved, instead of getting a raw 500.
        """
        if not super().validate_form(form):
            return False
        outcomes = getattr(form, 'outcomes', None)
        if outcomes is not None and getattr(outcomes, 'entries', None):
            rulesets = set()
            for entry in outcomes.entries:
                rs_field = entry.form.ruleset if hasattr(entry, 'form') else None
                if rs_field is None:
                    continue
                rulesets.add((rs_field.data or '').strip())
            if len(rulesets) > 1:
                seen = sorted(r for r in rulesets if r)
                flash(
                    'All outcomes on a rule must use the same Ruleset; '
                    f'got {", ".join(seen) or "(empty)"}. '
                    'Split into one rule per ruleset, or harmonise '
                    'the ruleset field on every outcome.',
                    'danger',
                )
                return False
        label_errors = self._condition_label_errors(outcomes)
        loop_errors = self._loop_list_errors(outcomes)
        folder_errors = self._host_folder_errors(form, outcomes)
        if label_errors or loop_errors or folder_errors:
            for message in label_errors + loop_errors + folder_errors:
                flash(message, 'danger')
            return False
        return True

    @expose('/list_rule_debug')
    def list_rule_debug(self):
        """
        Debug page of one Setup Rule. For a rule rendered from its list:
        the parsed rows, how many Checkmk rules each row produced and the
        rules the export would send after joining, all without contacting
        Checkmk. A rule rendered per host is debugged per host, so the page
        points to the host debug with this rule preselected.
        """
        rule = CheckmkRuleMngmt.objects(id=request.args.get('id')).first()
        if rule is None:
            flash('Setup Rule not found', 'danger')
            return redirect(self.get_url('.index_view'))
        host_debug_url = (f"{app.config['BASE_PREFIX']}admin/host/debug"
                          f"?mode=checkmk_host&preview_rule_id=setup_rule:{rule.id}")
        preview = None
        if is_list_rule(rule):
            # Shown on the page: the {{ACCOUNT:...}} macro stays masked, as
            # on the host debug
            with mask_account_secrets():
                preview = preview_list_rule(rule)
        return self.render('admin/checkmk_list_rule_debug.html', rule=rule,
                           preview=preview, host_debug_url=host_debug_url,
                           edit_url=self.get_url('.edit_view', id=rule.id))

    @staticmethod
    def _loop_list_errors(outcomes):
        """
        Report a loop list whose Jinja does not compile. Such a template
        renders to an empty string at export time, so the outcome would
        silently create no rule at all — say it while it is being saved.
        """
        errors = []
        for pos, entry in enumerate(getattr(outcomes, 'entries', None) or [], start=1):
            subform = getattr(entry, 'form', None)
            if subform is None:
                continue
            if defect := check_jinja_syntax(_subform_data(subform, 'list_to_loop')):
                errors.append(
                    f"Outcome {pos}: the Jinja of 'Loop over List' is not "
                    f"valid: {defect}.")
        return errors

    @staticmethod
    def _host_folder_errors(form, outcomes):
        """
        Refuse HOST_FOLDER in a rule without a host: rendered from a list
        or as Static Rule it would always be empty.
        """
        rule_source = getattr(getattr(form, 'rule_source', None), 'data', None)
        list_source = getattr(getattr(form, 'list_source', None), 'data', None)
        static = getattr(getattr(form, 'static_rule', None), 'data', False)
        if rule_uses_list(rule_source, list_source):
            mode = 'a rule from a pasted list'
        elif static:
            mode = 'a Static Rule'
        else:
            return []
        errors = []
        for pos, entry in enumerate(getattr(outcomes, 'entries', None) or [], start=1):
            subform = getattr(entry, 'form', None)
            if subform is None:
                continue
            for field in subform:
                if HOST_FOLDER in str(field.data or ''):
                    errors.append(
                        f"Outcome {pos}: {{{{ {HOST_FOLDER} }}}} needs a host, "
                        f"{mode} has none. Switch the rule to 'Per host' or "
                        f"enter the folder.")
                    break
        return errors

    @staticmethod
    def _condition_label_errors(outcomes):
        """
        Report malformed label conditions at save time instead of letting the
        export silently drop the rule later. The heavy lifting (what counts as
        a static, certain-wrong value vs. a Jinja value trusted until export)
        lives in ``label_condition_problems``; here we just tag each message
        with its outcome position.
        """
        errors = []
        for pos, entry in enumerate(getattr(outcomes, 'entries', None) or [], start=1):
            subform = getattr(entry, 'form', None)
            if subform is None:
                continue
            for problem in label_condition_problems(
                    _subform_data(subform, 'condition_label_template'),
                    _subform_data(subform, 'condition_service_label')):
                errors.append(f"Outcome {pos}: {problem}.")
        return errors

    def on_model_change(self, form, model, is_created):
        """
        Cleanup Inputs and refresh the denormalised primary_ruleset so
        the list view sorts/groups by it without re-reading the
        embedded outcomes. The uniform-ruleset rule is enforced in
        `validate_form` above; here we just trust the model.
        """
        for rule in model.outcomes:
            if rule.value_template[0] == '"':
                rule.value_template = rule.value_template[1:]
            if rule.value_template[-1] == '"':
                rule.value_template = rule.value_template[:-1]
            rule.value_template = rule.value_template.replace('\\n',' ')
            # The loop is active whenever an attribute is named — the
            # separate checkbox is gone from the form, so keep the stored
            # flag in sync with the field the engine actually needs.
            rule.list_to_loop = (rule.list_to_loop or '').strip()
            rule.loop_over_list = bool(rule.list_to_loop)

        model.primary_ruleset = (
            model.outcomes[0].ruleset if model.outcomes else ''
        )

        return super().on_model_change(form, model, is_created)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


class CheckmkSiteView(DefaultModelView):
    """
    Checkmk Site Management Config
    """
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }

    # Sorted by settings first, so the list template can group the sites
    # of one settings entry under a header row.
    list_template = 'admin/checkmk_site_list.html'
    column_default_sort = [('settings_master', False), ('name', False)]


    column_editable_list = [
        'enabled',
    ]

    form_args = {
        'bake_agents_after_update': {
            'label': 'Bake Agents after the Update',
            'description': (
                'Set it on the central site only, the agent bakery runs there. '
                'After a successful update the playbook bakes the agents through '
                'the Checkmk API of the Site Settings, signed when they have a '
                'bakery key.'
            ),
        },
    }

    form_rules = modern_form(
        section('1', 'main', 'Basics',
                'Name of the Checkmk site, description and activation.',
                [rules.Field('name'),
                 rules.Field('documentation'),
                 rules.Field('enabled')]),
        section('2', 'cond', 'Connection',
                'Server address and the Site Settings template to '
                'inherit (edition, version, certs, …).',
                [rules.Field('server_address'),
                 rules.Field('settings_master'),
                 rules.Field('bake_agents_after_update')]),
        section('3', 'out', 'Ansible Overrides',
                'Per-site custom Ansible variables applied on top of '
                'the Site Settings defaults.',
                [rules.Field('custom_ansible_variables')]),
    )

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


class CheckmkTagMngmtView(DefaultModelView):
    """
    Checkmk Tag Management
    """

    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }
    form_widget_args = {
        'group_topic_name': {
            'placeholder': 'Name of Topic for Hosttags in Checkmk'
        },
        'group_title': {
            'placeholder': 'Groups Title'
        },
        'rewrite_title': {
            'placeholder': '{{name}}'
        },
        'rewrite_id': {
            'placeholder': '{{name}}'
        },
        'group_multiply_list': {
            'placeholder': (
                'some_list_attribute or {{ get_list(sites)|join(",") }}'
            )
        },
    }

    form_args = {
        'group_multiply_by_list': {
            'label': 'Create one Group per List Entry',
            'description': (
                'Build one tag group per entry of the list below instead of'
                ' a single group. Every field above can use the current'
                ' entry as {{ name }}.'
            ),
        },
        'group_multiply_list': {
            'label': 'List to Loop over (Attribute or Jinja)',
            'description': (
                'Either the plain name of a Host Attribute holding the'
                ' list, or — as soon as it contains Jinja — any expression'
                ' rendering to a list or a comma separated string, with all'
                ' host attributes and filters available, e.g.'
                ' {{ get_list(sites)|reject("equalto", "test")|join(",") }}.'
            ),
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_hosttags"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Checkmk Group Data',
                    'Topic, title, id and help text that appear in '
                    'Checkmk Setup.',
                    [rules.Field('group_topic_name'),
                     rules.Field('group_title'),
                     rules.Field('group_id'),
                     rules.Field('group_help')]),
            section('2', 'cond', 'ID & Title Rewrites',
                    'Define which ID and title the tag should have in Checkmk.',
                    [rules.Field('rewrite_id'),
                     rules.Field('rewrite_title'),
                     rules.Field('enabled')]),
            section('3', 'aux', 'Additional Options',
                    'Create multiple groups, filter input, internal notes.',
                    [rules.Field('group_multiply_list'),
                     rules.Field('group_multiply_by_list'),
                     rules.Field('filter_by_account'),
                     rules.Field('documentation')]),
        ),
    ]

    form_overrides = {
        'group_topic_name': StringField,
        'group_title': StringField,
        'group_id': StringField,
        'group_help': StringField,
    }

    column_exclude_list = [
        'documentation', 'group_help',

    ]
    column_editable_list = [
        'enabled',
    ]

    column_formatters = {
            'rewrite_id': _render_jinja,
            'rewrite_title': _render_jinja,
    }

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')



class CheckmkUserMngmtView(DefaultModelView):
    """
    Checkmk User Management
    """
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }


    column_exclude_list = [
        'password', 'email',
        'pager_address'
    ]

    column_editable_list = [
        'disabled',
        'remove_if_found',
        'disable_login'
    ]

    form_rules = modern_form(
        section('1', 'main', 'Identity',
                'Login ID, name and contact — these are the fields '
                'Checkmk shows in the user list.',
                [rules.Field('user_id'),
                 rules.Field('full_name'),
                 rules.Field('email'),
                 rules.Field('pager_address'),
                 rules.Field('documentation')]),
        section('2', 'cond', 'Roles & Groups',
                'Which Checkmk roles and contact groups this user '
                'belongs to.',
                [rules.Field('roles'),
                 rules.Field('contact_groups')]),
        section('3', 'out', 'Authentication',
                'Password handling and login state on the Checkmk side.',
                [rules.Field('password'),
                 rules.Field('overwrite_password'),
                 rules.Field('force_password_change'),
                 rules.Field('disable_login')]),
        section('4', 'aux', 'Lifecycle',
                'Sync flags controlling how this user entry reacts to '
                'the Checkmk state.',
                [rules.Field('remove_if_found'),
                 rules.Field('disabled')]),
    )

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')



def _render_run_server_mngmt(_view, _context, model, _name):
    """Button that starts Manage OMD Server for the sites of these settings"""
    if model.enabled is False:
        return Markup('<span class="text-muted">Disabled</span>')
    # Opens the run dialog of the list, which can ask for the passwords
    run_url = url_for('.run_server_mngmt', settings_id=model.id)
    return Markup(
        f'<button class="btn btn-primary btn-sm cmk-run-mngmt" type="button" '
        f'data-url="{escape(run_url)}" data-name="{escape(model.name)}" '
        f'data-ask="{1 if model.ask_ssh_password else 0}">'
        f'<i class="fa fa-play"></i> Run Playbook</button>'
    )


def _render_schedule(_view, _context, model, _name):
    """Weekday, hour and what the weekly run of the settings does"""
    doing = [text for flag, text in ((model.schedule_update_version, 'Version check'),
                                      (model.schedule_run_playbook, 'Install'))
             if flag]
    if not model.schedule_weekday or not doing:
        return Markup('<span class="text-muted">None</span>')
    day = dict(schedule_weekdays)[model.schedule_weekday][:3]
    hour = int(model.schedule_hour or 0)
    html = f"{escape(day)} {hour:02d}:00: {escape(', '.join(doing))}"
    try:
        dependency = depends_on(model)
        dependency = dependency.name if dependency else None
    except SkipRun:
        dependency = 'missing settings'
    if dependency:
        html += f"<br><small>after success of {escape(dependency)}</small>"
    if model.schedule_last_status:
        css = {'success': 'text-success', 'failure': 'text-danger'}.get(
            model.schedule_last_status, 'text-warning')
        html += (f'<br><small class="{css}" title="{escape(model.schedule_last_message or "")}">'
                 f"Last: {escape(model.schedule_last_status)} "
                 f"{model.schedule_last_run:%Y-%m-%d %H:%M}</small>")
    return Markup(html)


def _align_edition(setting):
    """Set the edition that fits the version, with a warning when it changes"""
    edition = edition_for_version(setting.cmk_edition, setting.cmk_version)
    if edition != setting.cmk_edition:
        flash(f"{setting.name}: Edition {setting.cmk_edition} does not exist in "
              f"Checkmk {setting.cmk_version}, it is set to {edition}. Checkmk 2.5 "
              "renamed the editions, check the CMK Version Filename too.", 'warning')
        setting.cmk_edition = edition


class CheckmkSettingsView(DefaultModelView):
    """
    Checkmk Server Settings View
    """
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }

    form_widget_args = {
        'cmk_version_filename': {
            'placeholder': (
                'Filename of installation file. '
                'You can use {{CMK_VERSION}} and {{CMK_EDITION}} as placeholders'
            )
        },
        'cmk_version': {
            'placeholder': "Target Checkmk Version Number",
        },
        'installation_staging_path': {
            'placeholder': (
                "Directory to stage the downloaded installer in (default "
                "/tmp). Set a custom path if the executing user can't use "
                "/tmp — e.g. permission or private-tmp isolation issues."
            ),
        },
        'server_user': {
            'placeholder': "User to connect to server where the site is running",
        },
        'pre_update_url': {
            'placeholder': "https://automation.example.com/api/webhook/<guid>",
        },
        'pre_update_token': {
            'placeholder': "Sent as Authorization: Bearer, e.g. {{ACCOUNT:snapshot:password}}",
        },
        'pre_update_body': {
            'rows': 7,
            'placeholder': ('{"Parameters": {"VM Name": "{{ SERVER }}", '
                            '"Snapshot Name": "cmk-{{ CMK_VERSION }}", '
                            '"vCenter Host": "{{ vcenter_host }}"}}'),
        },
        'pre_update_success_field': {
            'placeholder': "Dotted path in the JSON answer, e.g. item2.workflowStatus",
        },
        'pre_update_success_value': {
            'placeholder': "e.g. Completed. Empty field and value: HTTP 2xx is enough",
        },
        'server_ssh_key': {
            'rows': 4,
            'placeholder': "-----BEGIN OPENSSH PRIVATE KEY-----",
        },
        'inital_password': {
            'placeholder': "Initial Passwort if we need to create the site",
        },
        'subscription_username': {
            'placeholder': (
                "Enter Data if you want the syncer to download this "
                "Versions directly from checkmk"
            ),
        },
        'download_proxy': {
            'placeholder': (
                "Optional: proxy for the download from checkmk.com, "
                "e.g. http://proxy.example.com:3128. "
                "You can use {{ACCOUNT:x:password}}"
            ),
        },
        'cmk_user': {
            'placeholder': (
                "API user for CheckMK automation"
                " (for downtime management)."
                " You can use {{ACCOUNT:x:username}}"
                " as Placeholder"
            ),
        },
        'cmk_secret': {
            'placeholder': (
                "API secret/password for CheckMK"
                " automation ({{ACCOUNT:x:password}}"
            ),
        },
        'cmk_server_address': {
            'placeholder': (
                "CheckMK server address for API calls"
                " (with site, or {{ACCOUNT:x:address}})"
            ),
        },
        'bakery_key_id': {
            'placeholder': (
                "Optional: ID of the agent signature key, to sign the baked"
                " agents. You can use {{ACCOUNT:x:bakery_key_id}}"
            ),
        },
        'bakery_passphrase': {
            'placeholder': (
                "Passphrase of the signature key"
                " ({{ACCOUNT:x:bakery_passphrase}})"
            ),
        },
        'webserver_certificate': {
            'placeholder': (
                "Optional: Add Paths to your Webserver Certificate Files "
                "to automaticly update them if needed"
            ),
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_sites"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Basics',
                    'Name, documentation and the Ansible user for site ops.',
                    [rules.Field('name'),
                     rules.Field('documentation'),
                     rules.Field('enabled'),
                     rules.Field('server_user'),
                     rules.Field('server_ssh_key'),
                     rules.Field('remove_server_ssh_key'),
                     rules.Field('ask_ssh_password')]),
            section('2', 'cond', 'Checkmk Site',
                    'Edition, version, filename and initial password — used '
                    'when rolling out a fresh site.',
                    [rules.Field('cmk_edition'),
                     rules.Field('cmk_version'),
                     rules.Field('cmk_version_filename'),
                     rules.Field('installation_staging_path'),
                     rules.Field('inital_password')]),
            section('3', 'out', 'Checkmk API',
                    'Optional: credentials + API address for automated '
                    'downtimes / status reads, and the bakery key for the '
                    'site that bakes the agents after its update.',
                    [rules.Field('cmk_user'),
                     rules.Field('cmk_secret'),
                     rules.Field('cmk_server_address'),
                     rules.Field('bakery_key_id'),
                     rules.Field('bakery_passphrase')]),
            section('4', 'cond', 'Before the Update: Call a URL',
                    'Optional, e.g. for a VM snapshot: before a site is updated '
                    'the playbook POSTs the body to the URL, from the Syncer '
                    'host. The update of that server goes on only after HTTP 2xx '
                    'and, when set, the success field of the JSON answer having '
                    'the success value; otherwise it stops before the downtime, '
                    'or with Continue on Failure only reports it and goes on. '
                    'The body may use {{ SERVER }}, {{ SITE }}, {{ CMK_VERSION }}, '
                    '{{ CMK_EDITION }} and the Ansible custom variables of the site.',
                    [rules.Field('pre_update_url'),
                     rules.Field('pre_update_token'),
                     rules.Field('pre_update_body'),
                     # Field and value belong together: one row
                     rules.HTML("<div class='form-row'><div class='col'>"),
                     rules.Field('pre_update_success_field'),
                     rules.HTML("</div><div class='col'>"),
                     rules.Field('pre_update_success_value'),
                     rules.HTML("</div></div>"),
                     rules.Field('pre_update_timeout'),
                     rules.Field('pre_update_continue_on_failure')]),
            section('5', 'aux', 'Automatic Download & Certificates',
                    'Optional: subscription creds and proxy for '
                    'auto-version-download and paths to webserver certs for '
                    'auto-renewal.',
                    [rules.Field('subscription_username'),
                     rules.Field('subscription_password'),
                     rules.Field('download_proxy'),
                     rules.Field('webserver_certificate'),
                     rules.Field('webserver_certificate_private_key'),
                     rules.Field('webserver_certificate_intermediate')]),
            section('6', 'aux', 'Weekly Schedule',
                    'Optional: what to do once a week on this day and hour. '
                    'The cron group Checkmk Server: Scheduled Updates runs it; '
                    'it is set up and switched on with the first schedule.',
                    [rules.Field('schedule_weekday'),
                     rules.Field('schedule_hour'),
                     rules.Field('schedule_update_version'),
                     rules.Field('schedule_run_playbook'),
                     rules.Field('schedule_depends_on')]),
        ),
    ]

    column_list = ('name', 'documentation', 'enabled', 'cmk_version', 'server_user',
                   'schedule_weekday', 'run_playbook')

    column_editable_list = ('enabled', 'cmk_version')

    column_formatters = {
        'run_playbook': _render_run_server_mngmt,
        'schedule_weekday': _render_schedule,
    }

    form_excluded_columns = ('server_ssh_key_crypted', 'schedule_last_run',
                             'schedule_last_status', 'schedule_last_message',
                             'schedule_last_version')

    # One line, also for the inline edit of the list: a StringField without
    # max_length would be a resizable text area. The weekday gets a choice
    # for no schedule.
    form_overrides = {
        **{field: StringField for field in (
            'name', 'server_user', 'cmk_version', 'cmk_version_filename',
            'installation_staging_path', 'inital_password',
            'subscription_username', 'subscription_password', 'download_proxy',
            'cmk_user', 'cmk_secret', 'cmk_server_address',
            'bakery_key_id', 'bakery_passphrase',
            'pre_update_url', 'pre_update_token',
            'pre_update_success_field', 'pre_update_success_value',
            'webserver_certificate', 'webserver_certificate_private_key',
            'webserver_certificate_intermediate')},
        'schedule_weekday': SelectField,
        'pre_update_body': TextAreaField,
    }

    def scaffold_form(self):
        form_class = super().scaffold_form()
        form_class.server_ssh_key = TextAreaField(
            "Server SSH Private Key",
            description="Used to log in as the Server User. Stored encrypted and "
                        "never shown again: leave empty to keep the stored key. "
                        "Without a key, the SSH setup of the Syncer host applies.")
        form_class.remove_server_ssh_key = BooleanField("Remove stored SSH Private Key")
        return form_class

    def on_form_prefill(self, form, id):  # pylint: disable=redefined-builtin
        """Tell whether a key is stored, without showing it"""
        model = self.get_one(id)
        if model and model.server_ssh_key_crypted:
            form.server_ssh_key.description = \
                "A key is stored. " + form.server_ssh_key.description

    def on_model_change(self, form, model, is_created):
        """Encrypt a new SSH key; the inline edits of the list carry none"""
        model.schedule_weekday = model.schedule_weekday or None
        if model.schedule_depends_on is not None:
            if model.id and model.schedule_depends_on.id == model.id:
                raise ValidationError("Settings can't depend on themselves")
            try:
                dependency_chain(model)
            except ValueError as exp:
                raise ValidationError(str(exp)) from exp
        if hasattr(form, 'server_ssh_key'):
            if form.remove_server_ssh_key.data:
                model.set_server_ssh_key(None)
            elif form.server_ssh_key.data and form.server_ssh_key.data.strip():
                try:
                    key = check_ssh_private_key(form.server_ssh_key.data)
                except ValueError as exp:
                    raise ValidationError(str(exp)) from exp
                model.set_server_ssh_key(key)
        _align_edition(model)
        return super().on_model_change(form, model, is_created)

    column_labels = {
        'run_playbook': 'Manage OMD Server',
        'schedule_weekday': 'Weekly Schedule',
    }

    form_args = {
        'ask_ssh_password': {
            'label': 'Ask for the SSH password on Run',
            'description': 'Run Playbook asks for the password of the Server '
                           'User, for this run only, never stored. Needs '
                           'sshpass on the Syncer host. The weekly schedule '
                           'skips these settings: nobody is there to ask.',
        },
        'schedule_weekday': {
            'label': 'Weekday',
            'choices': [('', 'No schedule')] + schedule_weekdays,
            'description': 'Day of the weekly run. No schedule: only by hand.',
        },
        'schedule_hour': {
            'label': 'Hour',
        },
        'schedule_update_version': {
            'label': 'Check for new version',
            'description': 'Look up the newest patch release of the major '
                           'release of CMK Version on checkmk.com and set it '
                           'as CMK Version.',
        },
        'schedule_run_playbook': {
            'label': 'Install and update the sites',
            'description': 'Run Manage OMD Server, like the Run Playbook '
                           'button: installs CMK Version on the servers and '
                           'updates the enabled sites of these settings to it.',
        },
        'schedule_depends_on': {
            'label': 'Only after success of',
            'description': 'For example the test settings for production: '
                           'runs only if their weekly run succeeded within '
                           'the last 7 days, and takes the version they ended '
                           'with instead of the newest one. Otherwise the run '
                           'is skipped and logged as an error.',
        },
    }

    # Fill-in help for version and filename, see _checkmk_download_help.html
    create_template = 'admin/checkmk_settings_create.html'
    edit_template = 'admin/checkmk_settings_edit.html'

    @expose('/_download_catalog')
    def download_catalog(self):
        """
        The versions and installation files checkmk.com offers, for the
        fill-in help of the form. Loaded through the download proxy of
        the edited settings, if any.
        """
        settings = CheckmkSettings.objects(id=request.args.get('id')).first() \
            if request.args.get('id') else None
        proxy = settings.download_proxy if settings else None
        try:
            return {'majors': download_catalog.fetch(proxy)}
        except (requests.exceptions.RequestException, ValueError) as exp:
            return {'error': f"Could not load the versions from checkmk.com: {exp}"}, 502

    column_sortable_list = (
        'name',
    )

    def on_model_delete(self, model):
        """
        Prevent deletion of Sites with Assignes configs
        """
        for site in CheckmkSite.objects():
            if site.settings_master == model:
                raise ValidationError(f"Can't delete: Still used by a Siteconfig {site.name}")
        other = CheckmkSettings.objects(schedule_depends_on=model).first()
        if other:
            raise ValidationError(f"Can't delete: {other.name} runs only after these settings")

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    list_template = 'admin/checkmk_settings_list.html'

    # Modernized list template intercepts the action client-side and
    # opens a modal instead of navigating to /set_cmk_version_form.
    # The redirect path below remains as a graceful fallback for
    # JS-disabled clients.
    @action('set_cmk_version', 'Set CMK Version', None)
    def action_set_cmk_version(self, ids):
        """
        Action to set CMK Version for selected Entries
        """
        url = url_for('.set_cmk_version_form', ids=','.join(ids))
        return redirect(url)

    @action('run_weekly_now', 'Run weekly run now',
            'Run the weekly run of the selected settings on the next cron pass, '
            'whatever weekday and hour say?')
    def action_run_weekly_now(self, ids):
        """
        Test the weekly run without waiting for its day: the next pass of
        the cron group Checkmk Server: Scheduled Updates runs it
        """
        queued, skipped = request_run(CheckmkSettings.objects(id__in=ids))
        if queued:
            flash(f"Weekly run of {', '.join(queued)} starts on the next cron pass, "
                  "within a few minutes. The result shows in the Schedule column "
                  "and under Log, source Checkmk Server.", 'success')
        if skipped:
            flash(f"Nothing to run for {', '.join(skipped)}: tick Check for new "
                  "version or Install and update the sites first.", 'warning')
        return redirect(url_for('.index_view'))

    @action('run_server_mngmt', 'Run Manage OMD Server',
            'Install or update Checkmk on the servers of the enabled sites '
            'that use the selected settings?')
    def action_run_server_mngmt(self, ids):
        """
        Action to start Manage OMD Server for the selected Entries
        """
        return self._run_server_mngmt(ids)

    @expose('/run/<settings_id>', methods=('POST',))
    def run_server_mngmt(self, settings_id):
        """
        Run button of a single row. With "Ask for passwords" ticked, the
        dialog sends the SSH and the sudo password for this run; an empty
        sudo password is the SSH password, as with ansible-playbook -k -K.
        """
        login = {}
        if request.form.get('ask_password'):
            ssh_password = request.form.get('ssh_password') or None
            become_password = request.form.get('become_password') or ssh_password
            if not ssh_password and not become_password:
                flash('Enter the SSH or the sudo password, or untick Ask for passwords',
                      'error')
                return redirect(url_for('.index_view'))
            login = {'ssh_password': ssh_password, 'become_password': become_password}
        return self._run_server_mngmt([settings_id], **login)

    def _run_server_mngmt(self, ids, **login):
        """
        Start the Manage OMD Server playbook, limited to the servers of the
        enabled sites that use the given settings
        """
        if not current_user.has_right('ansible'):
            flash('Running playbooks needs the Ansible right', 'error')
            return redirect(url_for('.index_view'))
        # One run per settings, each with an inventory of only its sites:
        # a server may have a site per settings (production and test).
        jobs = []
        asked = False
        for setting in CheckmkSettings.objects(id__in=ids, enabled__ne=False).order_by('name'):
            if setting.ask_ssh_password and not login.get('ssh_password'):
                flash(f"{setting.name} asks for the SSH password: start it with its "
                      "Run Playbook button and enter it", 'error')
                asked = True
                continue
            servers = site_servers(setting)
            if servers:
                jobs.append((setting, servers))
        if not jobs:
            if not asked:
                flash('No enabled site uses the selected enabled settings', 'error')
            return redirect(url_for('.index_view'))
        all_servers = [server for _, servers in jobs for server in servers]
        shared = sorted({server for server in all_servers if all_servers.count(server) > 1})
        if shared:
            flash(f"{', '.join(shared)} have sites of several selected settings. "
                  "Start one settings at a time, so the installations do not "
                  "run on the same server at once", 'error')
            return redirect(url_for('.index_view'))
        for setting, servers in jobs:
            stats = run_playbook(
                PLAYBOOK,
                target_host=','.join(servers),
                provider=f'cmk_sites:{setting.name}',
                ssh_private_key=setting.get_server_ssh_key(),
                source='ui',
                triggered_by=current_user.email,
                **login,
            )
            flash(f"Run for {setting.name} started for {', '.join(servers)}", 'success')
        if len(jobs) > 1:
            return redirect(url_for('ansiblerunstats.index_view'))
        return redirect(url_for('ansiblerunstats.details_view', id=str(stats.pk)))

    @expose('/set_cmk_version_form')
    def set_cmk_version_form(self):
        """
        Custom form for CMK Version selection
        """
        ids = [str(escape(i)) for i in request.args.get('ids', '').split(',')]

        return render_template('admin/set_cmk_version_form.html', ids=ids)

    @expose('/process_cmk_version_assignment', methods=['POST'])
    def process_cmk_version_assignment(self):
        """
        Process the CMK Version assignment
        """
        rule_ids = request.form.get('rule_ids', '').split(',')
        cmk_version = request.form.get('cmk_version', '').strip()

        if not cmk_version:
            flash('Please enter a CMK Version', 'error')
            return redirect(url_for('.index_view'))

        updated_count = 0
        try:
            for rule_id in rule_ids:
                if not rule_id.strip():
                    continue
                entry = CheckmkSettings.objects(id=rule_id).first()
                if entry:
                    entry.cmk_version = cmk_version
                    _align_edition(entry)
                    entry.save()
                    updated_count += 1
            flash(f'CMK Version "{cmk_version}" applied to {updated_count} entries', 'success')
        except (ValueError, ValidationError) as e:
            flash(f'Error applying CMK Version: {str(e)}', 'error')

        return redirect(url_for('.index_view'))


class CheckmkFolderPoolView(DefaultModelView):
    """
    Folder Pool Model
    """
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }

    column_default_sort = "folder_name"

    column_editable_list = [
        'enabled',
    ]

    column_filters = (
       FilterLike(
            "folder_name",
           'Folder Name'
       ),
       BooleanEqualFilter(
            "enabled",
           'Enabled'
       )
    )

    form_widget_args = {
        'folder_seats_taken': {'disabled': True},
    }

    @action('reset_pool', 'Reset Pool',
            'Free the seats of the selected pools? Their hosts lose the folder '
            'and are distributed again on the next export.')
    def action_reset_pool(self, ids):
        """
        Reset the selected Folder Pools: every host locked to their folder is
        released and the seat counter starts at zero, so the next export
        distributes those hosts again.
        """
        # pylint: disable-next=import-outside-toplevel
        from .inits import reset_folderpool
        hosts = 0
        pools = 0
        for pool in CheckmkFolderPool.objects(id__in=ids):
            hosts += reset_folderpool(pool)
            pools += 1
        flash(f"Reset {pools} Folder Pool(s); {hosts} host(s) will be "
              f"distributed again on the next export.", 'success')
        return redirect(request.referrer or url_for('.index_view'))

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    def on_model_change(self, form, model, is_created):
        """
        Make Sure Folder are saved correct
        """

        if not  model.folder_name.startswith('/'):
            model.folder_name = "/" + model.folder_name

        return super().on_model_change(form, model, is_created)

def format_site_pool_members(_view, _context, model, _name):
    """Render the member sites of a Site Pool with their current host usage."""
    members = model.member_sites or []
    if not members:
        return Markup('<span class="text-muted">No sites</span>')
    parts = []
    for member in members:
        parts.append(
            '<span class="badge badge-secondary" style="margin:1px;">'
            f'{escape(member.site_id)} &middot; {member.hosts_taken} hosts'
            '</span>'
        )
    return Markup(' '.join(parts))


class CheckmkSitePoolView(DefaultModelView):
    """
    Site Pool Model
    """
    column_default_sort = "name"

    column_list = ('name', 'member_sites', 'enabled', 'documentation')

    column_formatters = {
        'member_sites': format_site_pool_members,
    }

    column_labels = {
        'member_sites': 'Member Sites (host usage)',
    }

    column_editable_list = [
        'enabled',
    ]

    column_filters = (
        FilterLike(
            "name",
            'Name'
        ),
        BooleanEqualFilter(
            "enabled",
            'Enabled'
        )
    )

    form_subdocuments = {
        'member_sites': {
            'form_subdocuments': {
                '': {
                    # hosts_taken is maintained by the engine, not the operator.
                    'form_widget_args': {
                        'hosts_taken': {'disabled': True},
                    },
                },
            }
        }
    }

    @action('reset_pool', 'Reset Pool',
            'Free the seats of the selected pools? Their hosts lose their site '
            'and are spread across the pool again on the next export.')
    def action_reset_pool(self, ids):
        """
        Reset the selected Site Pools: every host on one of their member sites
        is released and the seat counters start at zero, so the next export
        spreads those hosts across the pool again.
        """
        # pylint: disable-next=import-outside-toplevel
        from .inits import reset_sitepool
        hosts = 0
        pools = 0
        for pool in CheckmkSitePool.objects(id__in=ids):
            hosts += reset_sitepool(pool)
            pools += 1
        flash(f"Reset {pools} Site Pool(s); {hosts} host(s) will be "
              f"spread across the pool again on the next export.", 'success')
        return redirect(request.referrer or url_for('.index_view'))

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


# Labels and help of the downtime outcome fields. New outcomes start with
# Today and Only once, stored outcomes keep their values.
DOWNTIME_FORM_ARGS = {
    'downtime_type': {'label': 'Kind', 'description': (
        "Scheduled: on the day and at the time below. Instant: starts when the "
        "downtime export runs and is set once per host, not again while "
        "the rule matches.")},
    'instant_days': {'label': 'Days', 'description': "Length in days, e.g. 1"},
    'instant_hours': {'label': 'Hours', 'description': "Length in hours, e.g. 4"},
    'every': {'label': 'Repeat', 'default': 'once', 'description': (
        "Only once: one downtime per host while the rule matches. Monthly: "
        "2nd of the weekday with Day Tuesday is the second Tuesday of the month.")},
    'start_day': {'label': 'Day', 'default': 'today', 'description': (
        "Only once needs Today. Every week and Monthly use the weekday.")},
    'offset_days': {'label': 'Move by days', 'description': (
        "Only for Monthly: moves the weekday. Example: 2nd of the weekday, "
        "Tuesday, 2 days later gives the 2nd Thursday of the month.")},
    'start_time_h': {'label': 'Start hour', 'description': "0 to 23"},
    'start_time_m': {'label': 'Start minute'},
    'end_time_h': {'label': 'End hour', 'description': (
        "Before the start hour: ends the next day")},
    'end_time_m': {'label': 'End minute'},
    'downtime_comment': {'label': 'Comment'},
    'duration_h': {'label': 'Flexible, minutes', 'description': (
        "Optional. Empty: the downtime runs from start to end. A number, e.g. "
        "60: it starts only when the host goes down between start and end, "
        "and then lasts that many minutes.")},
    'start_day_template': {'label': 'Day template', 'description': (
        "Used when Day is From template. Result: today, mon, tue, wed, thu, "
        "fri, sat or sun. Example: {{ patch_day }}")},
    'every_template': {'label': 'Repeat template', 'description': (
        "Used when Repeat is From template. Result: once, day, workday, week "
        "or 1. to 5.")},
    'offset_days_template': {'label': 'Move by days template', 'description': (
        "A number of days, replaces Move by days when set")},
}

DOWNTIME_FORM_COLUMNS = (
    'downtime_type', 'instant_days', 'instant_hours',
    'every', 'start_day', 'offset_days',
    'start_time_h', 'start_time_m', 'end_time_h', 'end_time_m',
    'downtime_comment', 'duration_h',
    'start_day_template', 'every_template', 'offset_days_template',
)


class CheckmkDowntimeView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Checkmk Downtimes
    """
    list_source_creates = 'set of downtimes'
    list_source_main_fields = MAIN_FIELDS_WITHOUT_SORT
    list_source_help_items = (
        'The column <code>hostname</code> (or <code>name</code>) names the '
        'Checkmk host the downtimes are set on, a row without it sets none.',
    )
    list_source_outcome = ('Downtime', 'Schedule a Checkmk downtime window.')
    create_template = 'admin/model/checkmk_downtime_create.html'
    edit_template = 'admin/model/checkmk_downtime_edit.html'
    list_source_template_fields = (
        ('instant_days', 'Days'),
        ('instant_hours', 'Hours'),
        ('start_day_template', 'Start Day Template'),
        ('every_template', 'Every Template'),
        ('offset_days_template', 'Offset Days Template'),
        ('start_time_h', 'Start Hour'),
        ('start_time_m', 'Start Minute'),
        ('end_time_h', 'End Hour'),
        ('end_time_m', 'End Minute'),
        ('duration_h', 'Duration'),
        ('downtime_comment', 'Comment'),
    )

    column_labels = {
        'render_cmk_downtime_rule': "Downtimes",
        'render_full_conditions': "Conditions",
    }

    def __init__(self, model, **kwargs):
        """
        Update elements
        """

        self.column_formatters.update({
            'render_cmk_downtime_rule': _render_dw_rule,
        })

        self.form_overrides.update({
            'render_cmk_downtime_rule': HiddenField,
            'name': StringField,
        })
        self.form_subdocuments = {
            **(getattr(self, 'form_subdocuments', None) or {}),
            'outcomes': {'form_subdocuments': {'': {
                'form_args': DOWNTIME_FORM_ARGS,
                'form_columns': DOWNTIME_FORM_COLUMNS,
            }}},
        }

        super().__init__(model, **kwargs)

    def on_model_change(self, form, model, is_created):
        """
        Refuse an instant downtime without a length
        """
        for outcome in model.outcomes:
            if outcome.downtime_type == 'instant' \
                    and not (outcome.instant_days or outcome.instant_hours):
                raise ValidationError("An instant downtime needs Days or Hours")
        super().on_model_change(form, model, is_created)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

class CheckmkServiceLabelView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Checkmk Service Labels
    """
    column_labels = {
        'render_service_labels': "Service Labels",
        'render_full_conditions': "Conditions",
    }

    jinja_help_fields = ('label_value', 'label_name', 'folder', 'host_name')
    jinja_help_note = ('Per host rendered per service of the host. From a '
                       'pasted list rendered per row with its columns, the '
                       'Service Pattern included; SERVICE, MATCH and LABELS '
                       'are not set there.')
    jinja_help_variables = 'SERVICE_LABEL_VARIABLES'

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_service_labels"]}" '
                   f'target="_blank" class="badge badge-light" '
                   f'style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *list_source_rule_form(
            main_fields=list(RULE_MAIN_FIELDS),
            creates='service label',
            help_items=(
                'The Host Name of an outcome names the Checkmk host the labels '
                'are set on. Left empty, the column <code>hostname</code> (or '
                '<code>name</code>) does, a row without either sets none.',
                'Every field of an outcome is Jinja, the Service Pattern too: '
                '<code>^{{ service }}$</code> labels exactly that service.',
            ),
            outcome=('Service Labels',
                     'The labels to set on the services a pattern matches.'),
        ),
    ]

    list_source_per_outcome = True
    list_source_template_fields = (
        ('service_pattern', 'Service Pattern'),
        ('label_name', 'Label Name'),
        ('label_value', 'Label Value'),
        ('folder', 'Folder'),
        ('host_name', 'Host Name'),
    )
    list_source_placeholder = ('hostname;service;owner\n'
                               'srv01;Port 1;team-a\nsrv02;Port 2;team-b')

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        self.column_formatters.update({
            'render_service_labels': _render_service_label_rule,
        })
        self.form_overrides.update({
            'render_service_labels': HiddenField,
        })

        widgets = {
            'service_pattern': {'placeholder': r'^Port (\d+)$'},
            'label_value': {'placeholder': '{{ HOSTNAME }}-{{ MATCH[1] }}'},
        }
        self.form_subdocuments = {
            **(getattr(self, 'form_subdocuments', None) or {}),
            'outcomes': {'form_subdocuments': {'': {
                'form_widget_args': widgets,
                'form_args': {
                    'service_pattern': {'description': (
                        "Regular expression on the service name. Services known "
                        "from the source Labels per Service in Inventorize get a "
                        "rule each, any other pattern goes to Checkmk as it is.")},
                    'label_value': {'description': (
                        "Jinja. An empty result sets nothing, and the next "
                        "rule can set this label.")},
                    'folder': {'description': "Checkmk folder of the rule (Jinja)."},
                    'host_name': {'description': (
                        "Checkmk host the labels are set on (Jinja). Empty: the "
                        "host of the rule, from a list the hostname column.")},
                },
            }}},
        }
        super().__init__(model, **kwargs)

    def rule_import_problems(self, model):
        """
        What could only fail later during the export
        """
        problems = super().rule_import_problems(model)
        from_list = is_list_rule(model)
        for outcome in model.outcomes:
            # From a list the pattern is a template, its regex is only known
            # per row and checked by the export.
            if not from_list:
                try:
                    re.compile(outcome.service_pattern)
                except re.error as error:
                    problems.append(f"Service Pattern '{outcome.service_pattern}': {error}")
            templates = (outcome.label_name, outcome.label_value, outcome.folder,
                         outcome.host_name)
            if from_list:
                templates = (outcome.service_pattern, *templates)
            for template in templates:
                if defect := check_jinja_syntax(template or ''):
                    problems.append(f"Jinja in '{template}': {defect}")
        return problems

    def on_model_change(self, form, model, is_created):
        """
        Refuse what could only fail later during the export
        """
        problems = self.rule_import_problems(model)
        if problems:
            raise ValidationError(problems[0])
        super().on_model_change(form, model, is_created)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


_NOTIFICATION_LIST_LABELS = [
    ('match_contact_groups', 'Filter Contact Groups'),
    ('match_host_groups', 'Filter Host Groups'),
    ('match_service_groups', 'Filter Service Groups'),
    ('match_sites', 'Filter Sites'),
    ('match_folder', 'Filter Folder'),
    ('match_hosts', 'Filter Hosts'),
    ('match_exclude_hosts', 'Exclude Hosts'),
    ('match_services', 'Filter Services'),
    ('match_exclude_services', 'Exclude Services'),
    ('match_host_labels', 'Filter Host Labels'),
    ('match_service_labels', 'Filter Service Labels'),
    ('match_host_tags', 'Filter Host Tags'),
    ('match_check_types', 'Filter Check Types'),
    ('match_plugin_output', 'Filter Plugin Output'),
    ('match_only_during_time_period', 'Filter Time Period'),
    ('match_service_levels', 'Filter Service Levels (host or service)'),
    ('match_contacts', 'Filter Contacts'),
    ('the_following_users', 'The Following Users'),
    ('explicit_email_addresses', 'Explicit Email Addresses'),
    ('restrict_by_contact_groups', 'Restrict by Contact Groups'),
    ('restrict_by_custom_macros', 'Restrict by Custom Macros'),
]

# Recipients that are a checkbox in Checkmk.
_NOTIFICATION_RECIPIENT_FLAGS = [
    ('all_contacts_of_the_notified_object', 'All Contacts of the Notified Object'),
    ('all_users', 'All Users'),
    ('all_users_with_an_email_address', 'All Users with an Email Address'),
]

# Placeholder hints for the Jinja rendered outcome fields. All of them
# are rendered once per pass of the "One Rule per List Entry" loop, so
# the loop hint is appended to every one of them.
_NOTIFICATION_LOOP_HINT = ' | in loop mode {{name}} is the current entry'

_NOTIFICATION_PLACEHOLDERS = {
    'match_contact_groups':
        'Comma-separated CG names, Jinja. e.g. {{cmk_contact_group}}',
    'match_host_groups': 'Comma-separated host group names, Jinja',
    'match_service_groups': 'Comma-separated service group names, Jinja',
    'match_sites': 'Comma-separated site IDs, Jinja',
    'match_folder': 'Single folder path (subfolders matched), Jinja',
    'match_hosts': 'Comma-separated host names, Jinja',
    'match_exclude_hosts': 'Comma-separated host names, Jinja',
    'match_services': 'Comma-separated service descriptions / regex, Jinja',
    'match_exclude_services': 'Comma-separated service descriptions / regex, Jinja',
    'match_host_labels': 'Comma-separated key:value pairs, Jinja',
    'match_service_labels': 'Comma-separated key:value pairs, Jinja',
    'match_host_tags': 'Comma-separated tag_group:tag_id pairs, Jinja',
    'match_check_types': 'Comma-separated check plugin names, Jinja',
    'match_plugin_output': 'Regex against service plugin output, Jinja',
    'match_only_during_time_period': 'Single time period name, Jinja',
    'match_contacts': 'Comma-separated user IDs, Jinja',
}

# Help text and example of the recipient fields. All take Jinja and a
# comma-separated list.
_NOTIFICATION_RECIPIENT_HELP = {
    'contact_group_recipients': (
        'Members of these contact groups.',
        'e.g. {{cmk_contact_group}}_ALARM, admins'),
    'the_following_users': ('Checkmk user IDs.', 'e.g. alice, bob'),
    'explicit_email_addresses': (
        'Addresses that get the notification directly.',
        'e.g. oncall@example.com'),
    'restrict_by_contact_groups': (
        'Only recipients who are also in one of these contact groups.',
        'e.g. linux_admins'),
    'restrict_by_custom_macros': (
        'Only recipients whose custom macros match all pairs '
        'of macro_name:regex.',
        'e.g. PAGER:^yes$'),
}


def _filter_block(title, fields):
    """
    One collapsible block of filters in a notification rule outcome. The
    summary line names its filters, so a folded one is still found.
    """
    labels = {**dict(_NOTIFICATION_LIST_LABELS),
              'match_host_event_types': 'Host Event Types',
              'match_service_event_types': 'Service Event Types'}
    names = ', '.join(labels.get(field, field).removeprefix('Filter ')
                      for field in fields)
    return [rules.HTML(f'<details class="nrule-filters"><summary>{escape(title)}'
                       f' <small>{escape(names)}</small></summary>'),
            *(rules.Field(field) for field in fields),
            rules.HTML('</details>')]


# Recipients as in Checkmk: who gets the notification, then what narrows
# them down. Layout and summary line in _notification_recipients.html.
_NOTIFICATION_RECIPIENT_RULES = [
    rules.HTML('<div class="nrule-recipients">'
               '<fieldset class="nrule-section"><legend>Recipients</legend>'
               '<small class="form-text text-muted">Who gets the notification. '
               'At least one is needed, they can be combined.</small>'
               '<div class="nrule-flags">'),
    *(rules.Field(flag) for flag, _label in _NOTIFICATION_RECIPIENT_FLAGS),
    rules.HTML('</div>'),
    rules.Field('contact_group_recipients'),
    rules.Field('the_following_users'),
    rules.Field('explicit_email_addresses'),
    rules.HTML('</fieldset>'
               '<fieldset class="nrule-section"><legend>Restrict</legend>'
               '<small class="form-text text-muted">Optional. Only the '
               'recipients above who also match.</small>'),
    rules.Field('restrict_by_contact_groups'),
    rules.Field('restrict_by_custom_macros'),
    rules.HTML('</fieldset><small class="form-text text-muted nrule-summary">'
               '</small></div>'),
]

# The outcome form: what to send and to whom first, then the filters in
# blocks. A block that holds a value opens on load (see
# _notification_filter_blocks.html).
_NOTIFICATION_OUTCOME_RULES = [
    rules.Field('notification_method'),
    rules.Field('notification_parameters'),
    *_NOTIFICATION_RECIPIENT_RULES,
    rules.Field('multiply_by_list'),
    rules.Field('multiply_list'),
    *_filter_block('Event Types and Service Levels', (
        'match_host_event_types', 'match_service_event_types',
        'match_service_levels')),
    *_filter_block('Hosts', (
        'match_sites', 'match_folder', 'match_hosts', 'match_exclude_hosts',
        'match_host_groups', 'match_host_labels', 'match_host_tags')),
    *_filter_block('Services', (
        'match_services', 'match_exclude_services', 'match_service_groups',
        'match_service_labels', 'match_check_types',
        'match_plugin_output')),
    *_filter_block('Contacts and Time', (
        'match_contact_groups', 'match_contacts',
        'match_only_during_time_period')),
    rules.Field('disable_rule'),
]


def _render_notification_rule(_view, _context, model, _name):
    """
    Compact key/value listing of a notification rule's outcomes for
    the Flask-Admin list column.
    """
    # pylint: disable=import-outside-toplevel
    from .notification_rules import (
        HOST_EVENT_TYPE_CHOICES, SERVICE_EVENT_TYPE_CHOICES)
    host_labels = dict(HOST_EVENT_TYPE_CHOICES)
    svc_labels = dict(SERVICE_EVENT_TYPE_CHOICES)

    html = [_RULE_MNGMT_CARD_CSS]
    for entry in model.outcomes:
        rows = [('Method', entry.notification_method or 'mail')]
        if entry.notification_parameters:
            rows.append(('Parameters', entry.notification_parameters))
        if entry.multiply_by_list and entry.multiply_list:
            rows.append(('One rule per entry of', entry.multiply_list))
        if entry.contact_group_recipients:
            rows.append(('Recipients', entry.contact_group_recipients))
        for field, label in _NOTIFICATION_RECIPIENT_FLAGS:
            if getattr(entry, field, False):
                rows.append((label, 'yes'))
        for field, label in _NOTIFICATION_LIST_LABELS:
            value = getattr(entry, field, None)
            if value:
                rows.append((label, value))
        if entry.match_host_event_types:
            rows.append(('Host events', ', '.join(
                host_labels.get(f, f) for f in entry.match_host_event_types)))
        if entry.match_service_event_types:
            rows.append(('Service events', ', '.join(
                svc_labels.get(f, f) for f in entry.match_service_event_types)))
        if entry.disable_rule:
            rows.append(('Disabled', 'yes'))
        items = ''.join(
            f'<li><b>{escape(label)}</b>: {escape(value)}</li>'
            for label, value in rows
        )
        html.append(
            '<div class="card cmk-rule-card"><div class="card-body">'
            f'<ul>{items}</ul>'
            '</div></div>'
        )
    return Markup(''.join(html))


class _NotificationMethodWidget:
    """Render a free-text input with a <datalist> of built-in plugins
    so admins get autocomplete suggestions but can still type any
    custom notification plugin name."""
    # pylint: disable=too-few-public-methods

    def __call__(self, field, **kwargs):
        # pylint: disable=import-outside-toplevel
        from .notification_rules import NOTIFICATION_METHOD_SUGGESTIONS
        kwargs.setdefault('id', field.id)
        kwargs.setdefault('class', 'form-control')
        list_id = f'{field.id}_suggestions'
        value = field.data or ''
        options = ''.join(
            f'<option value="{escape(name)}">' for name in NOTIFICATION_METHOD_SUGGESTIONS
        )
        return Markup(
            f'<input type="text" name="{field.name}" '
            f'id="{kwargs["id"]}" class="{kwargs["class"]}" '
            f'list="{list_id}" value="{escape(value)}" '
            f'placeholder="mail, slack, msteams, custom_script_name, …">'
            f'<datalist id="{list_id}" class="notification-method-suggestions">'
            f'{options}</datalist>'
        )


class _StringFieldWithDatalist(StringField):
    """StringField that renders with the datalist widget above."""
    widget = _NotificationMethodWidget()


class _CheckboxMultiWidget:
    """
    Render a SelectMultipleField as a contained, scrollable
    Bootstrap form-check group so the checkboxes don't overflow into
    the surrounding inputs (which the wtforms ListWidget did) and
    remain unambiguously multi-select (Flask-Admin's default Select2
    hijacks a plain ``<select multiple>`` to single-select).
    """
    # pylint: disable=too-few-public-methods

    def __call__(self, field, **_kwargs):
        selected = set(field.data or [])
        parts = [
            '<div class="cmk-event-checkboxes" '
            'style="max-height:220px;overflow-y:auto;padding:8px 12px;'
            'border:1px solid var(--bs-border-color, #ced4da);'
            'border-radius:4px;">'
        ]
        for value, label in field.choices:
            cid = f'{field.id}-{value}'
            check = ' checked' if value in selected else ''
            parts.append(
                f'<div class="form-check">'
                f'<input class="form-check-input" type="checkbox" '
                f'name="{field.name}" id="{cid}" '
                f'value="{escape(value)}"{check}>'
                f'<label class="form-check-label" for="{cid}">'
                f'{escape(label)}</label>'
                f'</div>'
            )
        parts.append('</div>')
        return Markup(''.join(parts))


class _CheckboxMultiField(SelectMultipleField):
    widget = _CheckboxMultiWidget()


class _ServiceLevelRangeWidget:
    """
    Two number inputs, From and To, for the service level condition.
    The levels are whatever the Checkmk site defines, so they are typed in.
    """
    # pylint: disable=too-few-public-methods

    def __call__(self, field, **_kwargs):
        parts = [part.strip() for part in (field.data or '').split(',')]
        stored = (parts + ['', ''])[:2]
        inputs = [
            f'<span>{side}</span>'
            f'<input type="number" step="1" class="form-control" '
            f'style="width:8em" name="{field.name}" id="{field.id}-{side}" '
            f'value="{escape(value)}" placeholder="e.g. {example}">'
            for side, value, example in (('from', stored[0], 10),
                                         ('to', stored[1], 30))]
        return Markup(
            '<div style="display:flex;align-items:center;gap:8px">'
            f'{"".join(inputs)}</div>')


class _ServiceLevelRangeField(StringField):
    """
    Service level condition, stored as "from,to" like before, so the
    export and existing rules stay as they are.
    """
    widget = _ServiceLevelRangeWidget()

    def process_formdata(self, valuelist):
        # Both selects post under the field name, From first.
        if len(valuelist) == 2:
            low, high = (value.strip() for value in valuelist)
            valuelist = [f'{low},{high}' if low or high else '']
        super().process_formdata(valuelist)

    def pre_validate(self, form):
        if not self.data:
            return
        try:
            low, high = (int(part) for part in self.data.split(','))
        except ValueError as error:
            raise ValidationError(
                'Choose both a From and a To service level.') from error
        if low > high:
            raise ValidationError(
                'The From service level must not be above the To level.')


def _host_event_select(*args, **kwargs):
    # pylint: disable=import-outside-toplevel
    from .notification_rules import HOST_EVENT_TYPE_CHOICES
    kwargs.setdefault('choices', HOST_EVENT_TYPE_CHOICES)
    return _CheckboxMultiField(*args, **kwargs)


def _service_event_select(*args, **kwargs):
    # pylint: disable=import-outside-toplevel
    from .notification_rules import SERVICE_EVENT_TYPE_CHOICES
    kwargs.setdefault('choices', SERVICE_EVENT_TYPE_CHOICES)
    return _CheckboxMultiField(*args, **kwargs)


class CheckmkNotificationRuleView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Custom Notification Rule Model View
    """
    list_source_creates = 'notification rule'
    list_source_per_outcome = True
    list_source_help_items = (
        'Identical rules are created once.',
    )
    list_source_outcome = ('Notification Rule',
                           'One Checkmk notification rule body. Empty fields '
                           'disable the corresponding condition.')
    list_source_template_fields = tuple(
        (field, field.replace('_', ' ').capitalize()) for field in JINJA_FIELDS)
    edit_template = 'admin/model/checkmk_notification_rule_edit.html'
    create_template = 'admin/model/checkmk_notification_rule_create.html'

    @expose('/_notification_plugins')
    def notification_plugins(self):
        """
        Plug-in names to offer in the Notification Method field.

        Checkmk's REST API has no endpoint that lists the notification
        scripts installed in a site, so the names used by the
        notification rules that already exist there are read instead —
        that is where a third-party script shows up — and merged with
        the plug-ins Checkmk ships with.
        """
        # pylint: disable-next=import-outside-toplevel
        from .notification_rules import NOTIFICATION_METHOD_SUGGESTIONS
        accounts = [account.name for account in
                    Account.objects(enabled=True, type='cmkv2').order_by('name')]
        answer = {'accounts': accounts, 'plugins': [], 'from_site': []}
        account_name = request.args.get('account', '')
        if not account_name:
            return answer
        if account_name not in accounts:
            return {**answer, 'error': 'Unknown Checkmk account'}
        plugin = request.args.get('plugin', '')
        try:
            if plugin:
                answer.update(self._parameter_template(account_name, plugin))
                return answer
            from_site = self._plugins_in_use(account_name)
        except Exception as error:  # pylint: disable=broad-except
            return {**answer, 'error': str(error)}
        answer['from_site'] = sorted(from_site)
        answer['plugins'] = sorted(
            from_site | set(NOTIFICATION_METHOD_SUGGESTIONS))
        return answer

    @staticmethod
    def _parameter_template(account_name, plugin):
        """
        Parameters to offer for one plug-in, and where they come from.

        A rule cannot name an existing notification configuration — the
        API has no field for its id — it binds to the one whose
        parameters it repeats. So the parameters of a configuration
        that is already on the site win, and only when there is none
        does the empty skeleton from the plug-in's own form spec stand
        in.
        """
        # pylint: disable-next=import-outside-toplevel
        from .cmk2 import CMK2
        # pylint: disable-next=import-outside-toplevel
        from .notification_rules import (
            parameter_template, parameters_of_configuration)
        cmk = CMK2(account_name, probe_version=False)
        listing, _headers = cmk.request(
            f"/domain-types/notification_parameter/collections/{plugin}",
            method="GET")
        existing = (listing or {}).get('value') or []
        if existing:
            entity, _headers = cmk.request(
                f"/objects/notification_parameter/{existing[0]['id']}",
                method="GET", params={'entity_type_specifier': plugin})
            return {'template': parameters_of_configuration(entity),
                    'source': existing[0].get('title') or '',
                    'others': [entry.get('title') for entry in existing[1:]]}
        form_spec, _headers = cmk.request(
            "/domain-types/form_spec/collections/notification_parameter",
            method="GET", params={'entity_type_specifier': plugin})
        return {'template': parameter_template(form_spec),
                'source': '', 'others': []}

    @staticmethod
    def _plugins_in_use(account_name):
        """Notification plug-in names the rules of one site use."""
        # pylint: disable-next=import-outside-toplevel
        from .cmk2 import CMK2
        # pylint: disable-next=import-outside-toplevel
        from .notification_rules import CheckmkNotificationRuleSync
        cmk = CMK2(account_name, probe_version=False)
        data, _headers = cmk.request(
            "/domain-types/notification_rule/collections/all", method="GET")
        names = set()
        for entry in (data or {}).get('value', []) or []:
            config = (entry.get('extensions', {}) or {}).get('rule_config', {}) or {}
            name = CheckmkNotificationRuleSync.plugin_name(config)
            if name:
                names.add(name)
        return names


    column_labels = {
        'render_cmk_notification_rule': "Notification Rules",
        'render_full_conditions': "Conditions",
    }

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        self.column_formatters.update({
            'render_cmk_notification_rule': _render_notification_rule,
        })

        self.form_overrides.update({
            'render_cmk_notification_rule': HiddenField,
            'name': StringField,
        })

        base_config = dict(self.form_subdocuments)
        match_field_overrides = {
            field: StringField for field, _label in _NOTIFICATION_LIST_LABELS
        }
        match_field_overrides['contact_group_recipients'] = StringField
        match_field_overrides['multiply_list'] = StringField
        match_field_overrides['notification_parameters'] = StringField
        match_field_overrides['notification_method'] = _StringFieldWithDatalist
        match_field_overrides['match_service_levels'] = _ServiceLevelRangeField
        # Multi-select with human-readable labels for the event-type
        # ListFields. wtforms posts a plain list of API-flag strings.
        match_field_overrides['match_host_event_types'] = _host_event_select
        match_field_overrides['match_service_event_types'] = _service_event_select

        # Form labels — drop the noisy "Match" prefix; the section
        # context already says these are match conditions.
        form_args = {
            field: {'label': label}
            for field, label in _NOTIFICATION_LIST_LABELS
        }
        form_args['contact_group_recipients'] = {'label': 'Contact Group Recipients'}
        form_args['notification_method'] = {'label': 'Notification Method'}
        form_args['notification_parameters'] = {
            'label': 'Custom Plug-in Parameters',
            'description': 'Only for a method that is not one of the built-in '
                           'Checkmk plug-ins; those keep the parameters you '
                           'configured for them in Checkmk. A plug-in that '
                           'brings its own configuration takes its parameters '
                           'as a dict of the fields it declares, e.g. '
                           '{"api_host": "https://…"}. A plain notification '
                           'script takes the comma-separated list it is '
                           'called with, or [] for none. Jinja.',
        }
        form_args['multiply_by_list'] = {
            'label': 'One Rule per List Entry',
            'description': 'Build one rule per entry of the list below instead '
                           'of one rule per host. Every other field can use the '
                           'current entry as {{name}}.',
        }
        form_args['multiply_list'] = {
            'label': 'List to Loop Over',
            'description': 'Jinja rendering to a list, e.g. '
                           "{{get_list(anwendung_kontaktgruppe)|safe}}",
        }
        form_args['match_service_levels'] = {
            'label': 'Filter Service Levels (host or service)',
            'description': 'The numbers of the levels defined in Checkmk '
                           '(Global settings, Service Levels), e.g. 10 to 30. '
                           'Leave both empty for no condition.',
        }
        form_args['match_host_event_types'] = {'label': 'Filter Host Event Types'}
        form_args['match_service_event_types'] = {'label': 'Filter Service Event Types'}
        form_args['disable_rule'] = {'label': 'Disable Rule'}
        for field, label in _NOTIFICATION_RECIPIENT_FLAGS:
            form_args[field] = {'label': label}
        for field, (help_text, _example) in _NOTIFICATION_RECIPIENT_HELP.items():
            form_args[field]['description'] = f'{help_text} Comma-separated, Jinja.'
        base_config.update({
            'outcomes': {
                'form_subdocuments': {
                    '': {
                        'form_overrides': match_field_overrides,
                        'form_args': form_args,
                        'form_rules': _NOTIFICATION_OUTCOME_RULES,
                        'form_widget_args': {
                            **{
                                field: {'placeholder': hint + _NOTIFICATION_LOOP_HINT}
                                for field, hint in _NOTIFICATION_PLACEHOLDERS.items()
                            },
                            **{
                                field: {'placeholder': example}
                                for field, (_help, example)
                                in _NOTIFICATION_RECIPIENT_HELP.items()
                            },
                            'multiply_list': {
                                'placeholder': (
                                    '{{get_list(anwendung_kontaktgruppe)|safe}}'
                                )
                            },
                            'notification_parameters': {
                                'placeholder': (
                                    '{"api_host": "https://…"} or '
                                    'param1, param2'
                                )
                            },
                        },
                    },
                }
            }
        })
        self.form_subdocuments = base_config

        super().__init__(model, **kwargs)

    def rule_import_problems(self, model):
        """Jinja which does not compile, see ``validate_form``."""
        problems = super().rule_import_problems(model)
        for outcome in model.outcomes:
            values = {name: getattr(outcome, name, None) for name in JINJA_FIELDS}
            problems += [f"{name}: the Jinja is not valid, {error}"
                         for name, error in validate_outcome_jinja(values)]
        return problems

    def validate_form(self, form):
        """
        Reject a save whose outcome carries Jinja that does not compile.
        Such a field renders to an empty string at export time, and an
        outcome without recipients is dropped altogether — so the rule
        would silently produce nothing at all.
        """
        if not super().validate_form(form):
            return False
        outcomes = getattr(form, 'outcomes', None)
        for entry in getattr(outcomes, 'entries', None) or []:
            entry_form = getattr(entry, 'form', None)
            if entry_form is None:
                continue
            fields = {name: getattr(entry_form, name)
                      for name in JINJA_FIELDS if hasattr(entry_form, name)}
            values = {name: field.data for name, field in fields.items()}
            for name, error in validate_outcome_jinja(values):
                flash(f"{fields[name].label.text}: the Jinja is not valid "
                      f"— {error}", 'danger')
                return False
        return True

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


class CheckmkCacheView(DefaultModelView):
    """
    Checkmk Cache View
    """
    can_create = False
    can_edit = False
    show_details = True

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

class CheckmkDCDView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Custom DCD Rule View
    """

    create_template = 'admin/model/checkmk_dcd_create.html'
    edit_template = 'admin/model/checkmk_dcd_edit.html'

    column_editable_list = [
        'enabled',

    ]

    column_labels = {
        'render_cmk_dcd_rule': "DCD Rules",
        'render_full_conditions': "Conditions",
    }

    column_filters = (
        FilterLike('project', 'Project'),
    )

    list_source_creates = 'DCD connection'
    list_source_per_outcome = True
    list_source_main_fields = (
        rules.Field('name'),
        rules.Field('documentation'),
        rules.Field('project'),
        div_open,
        rules.NestedRule(('enabled', 'last_match', 'static_rule')),
        div_close,
        rules.Field('sort_field'),
    )
    list_source_help_items = (
        'A row whose DCD ID renders empty creates none; identical '
        'connections are created once.',
        '<code>{{ cmk_site }}</code> and <code>{{ account }}</code> are '
        'available in every row as well.',
    )
    list_source_outcome = ('DCD Rule', 'The DCD connection(s) to create in Checkmk.')

    # Rendered per row: the text fields of a DCD connection.
    list_source_template_fields = (
        ('dcd_id', 'DCD ID'),
        ('title', 'Title'),
        ('comment', 'Comment'),
        ('site', 'Site'),
        ('connector_type', 'Connector Type'),
    )
    list_source_known_names = ('cmk_site', 'account')

    jinja_help_fields = ('dcd_id', 'title', 'comment', 'site',
                         'connector_type', 'restricted_source_hosts',
                         'folder_path')
    jinja_help_note = ('Rendered per host, from a pasted list per row, as '
                       'Static Rule once.')
    jinja_help_variables = 'DCD_RULE_VARIABLES'
    list_source_placeholder = 'id;site\npiggyback_dc1;site_a\npiggyback_dc2;site_b'

    def __init__(self, model, **kwargs):
        """
        Update elements
        """

        self.column_formatters.update({
            'render_cmk_dcd_rule': _render_dcd_rule,
        })

        self.form_overrides.update({
            'render_cmk_dcd_rule': HiddenField,
            'project': ProjectSelectField,
        })

        self.form_descriptions = dict(getattr(self, 'form_descriptions', {}) or {})
        self.form_descriptions['project'] = (
            "Assign this DCD rule to a Project. It then shows up on the "
            "project overview and follows the project's account filter — the "
            "rule is exported only to the accounts the project allows (a "
            "project without an account filter still exports everywhere)."
        )
        self.form_descriptions['static_rule'] = (
            "Host-independent rule: render it once and always create it, "
            "ignoring the match conditions. A DCD connection rarely depends on "
            "host data, so this skips the per-host calculation and is much "
            "faster on large inventories. Use only when the outcome templates "
            "reference no host attributes."
        )

        # Hint HOST_SITE in the outcome's Site field: the host's own site,
        # the exporting account's site as fallback.
        base_subdocs = dict(getattr(self, 'form_subdocuments', None) or {})
        base_subdocs['outcomes'] = {
            'form_subdocuments': {
                '': {
                    'form_widget_args': {
                        'site': {
                            'placeholder':
                                '{{ HOST_SITE }}: the site of the host, '
                                'else the account\'s site',
                        },
                    },
                },
            },
        }
        self.form_subdocuments = base_subdocs

        super().__init__(model, **kwargs)

    def render(self, template, **kwargs):
        """Feed the host attribute suggestions to the creation rules."""
        kwargs.setdefault('host_attribute_suggestions', HOST_ATTRIBUTE_SUGGESTIONS)
        return super().render(template, **kwargs)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

class CheckmkInventorizeAttributesView(DefaultModelView):
    """
    Form rules for Inventorize Attributes
    """
    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["cmk_inventory_attributes"]}" '
                   f'target="_blank" class="badge badge-light" '
                   f'style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Attributes to Inventorize',
                    'Which host attributes to pull from Checkmk into '
                    'the syncer inventory. For source <code>HW/SW '
                    'Inventory</code> the full Checkmk inventory tree is '
                    'additionally stored under <em>Host → Inventory Tree</em>; '
                    'only the paths listed here are promoted to '
                    '<code>Host.inventory</code> for the rule engine.',
                    [rules.Field('attribute_names'),
                     rules.Field('attribute_source')]),
        ),
    ]

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')


def _get_custom_field(account, name):
    """Read a custom_fields value off an Account (empty string if unset)."""
    for entry in account.custom_fields:
        if entry.name == name:
            return entry.value or ''
    return ''


def _set_custom_field(account, name, value):
    """Set (or create) a custom_fields entry on an Account in place."""
    for entry in account.custom_fields:
        if entry.name == name:
            entry.value = value
            return
    entry = CustomEntry()
    entry.name = name
    entry.value = value
    account.custom_fields.append(entry)


class CheckmkTestFolderScopeView(BaseView):
    """
    Limit a single Checkmk account's host export to selected folders.

    The host export reads ``limit_by_folders`` off the exported account, so the
    account only receives the hosts of the chosen folders (subfolders included).
    This only ever touches the one account selected here — no other account
    (production or otherwise) is affected. Accounts without a folder scope keep
    exporting every host as before. Folders can be picked from those the
    configured rules produce, and additional custom folders can be typed in.
    """

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    def _render(self, selected_account):
        """Render the picker for the (optionally) chosen account."""
        # pylint: disable=import-outside-toplevel
        from .cmk_rules import iter_rule_folders, scope_folder
        # Carry each account's scope state so the dropdown makes clear which
        # accounts have the folder limit active and which export every host.
        accounts = []
        for account in Account.objects(enabled=True, type='cmkv2').order_by('name'):
            raw = _get_custom_field(account, 'limit_by_folders')
            accounts.append({
                'name': account.name,
                'scoped': bool([x for x in raw.split(',') if x.strip()]),
            })
        account = None
        chosen = []
        rule_folders = iter_rule_folders()
        if selected_account:
            account = Account.objects(name=selected_account, type='cmkv2').first()
        if account:
            raw = _get_custom_field(account, 'limit_by_folders')
            # Normalise the saved scope the same way as the rule folders so old
            # mixed-case entries line up with the (lowercase) rule folders in the
            # UI and stay de-duplicated.
            chosen = []
            for entry in raw.split(','):
                if not entry.strip():
                    continue
                folder = scope_folder(entry)
                if folder not in chosen:
                    chosen.append(folder)
        return self.render(
            'admin/checkmk_test_folder_scope.html',
            accounts=accounts,
            selected_account=account.name if account else '',
            scope_enabled=bool(chosen),
            rule_folders=rule_folders,
            chosen=chosen,
            lowercase_folders=app.config['CMK_LOWERCASE_FOLDERNAMES'])

    @expose('/', methods=['GET', 'POST'])
    def index(self):
        """Show the picker and save the folder scope of the chosen account."""
        if request.method == 'GET':
            return self._render(request.args.get('account'))

        from .cmk_rules import scope_folder  # pylint: disable=import-outside-toplevel
        account_name = request.form.get('account')
        account = Account.objects(name=account_name, type='cmkv2').first() \
            if account_name else None
        if account is None:
            flash('Select a Checkmk account first', 'error')
            return redirect(self.get_url('.index'))

        # The form submits the whole selection (rule folders + typed-in ones) as
        # a single ``folders`` list; normalise, lowercase and de-duplicate it.
        folders = []
        for entry in request.form.getlist('folders'):
            if not entry.strip():
                continue
            folder = scope_folder(entry)
            if folder not in folders:
                folders.append(folder)

        _set_custom_field(account, 'limit_by_folders', ','.join(folders))
        account.save()
        flash(f"Saved {len(folders)} folder(s) for account '{account.name}'. "
              f"Its host export is now limited to these folders.", 'success')
        return redirect(self.get_url('.index', account=account.name))


class CheckmkRuleOptimizationView(BaseView):
    """
    Setup Rules whose export ends up listing hundreds of hostnames in one
    condition, and the host attribute that could replace that list.

    The analysis walks every host twice, so it runs in the background and
    this page shows the stored result. Applying a finding rewrites the
    Setup Rule; nothing is ever sent to Checkmk from here.
    """

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    def is_visible(self):
        """
        Hidden from the menu: the page belongs to the Setup Rules and is
        linked from their list.
        """
        return False

    @staticmethod
    def _accounts():
        """Enabled Checkmk (cmkv2) accounts — optional scope for the run."""
        return [a.name for a in
                Account.objects(enabled=True, type='cmkv2').order_by('name')]

    def _render(self, account=''):
        # pylint: disable=import-outside-toplevel
        from .rule_analysis_runner import get_analysis, is_stale
        analysis = get_analysis(account)
        return self.render(
            'admin/checkmk_rule_optimization.html',
            accounts=self._accounts(),
            selected_account=account,
            analysis=analysis,
            stale=is_stale(analysis),
        )

    @expose('/', methods=['GET'])
    def index(self):
        """Show the stored analysis for the selected account."""
        return self._render(request.args.get('account', ''))

    @expose('/start', methods=['POST'])
    def start(self):
        """Kick off a background analysis."""
        # pylint: disable=import-outside-toplevel
        from .rule_analysis_runner import start_analysis
        account = request.form.get('account', '')
        try:
            min_hosts = max(2, int(request.form.get('min_hosts') or 10))
        except ValueError:
            min_hosts = 10
        if start_analysis(account, min_hosts=min_hosts):
            flash('Analysis started. It runs in the background — reload '
                  'this page to see the result.', 'success')
        else:
            flash('An analysis is already running for this scope.',
                  'warning')
        return redirect(self.get_url('.index', account=account))

    @expose('/apply', methods=['POST'])
    def apply_finding(self):
        """Rewrite the Setup Rule of one stored finding."""
        # pylint: disable=import-outside-toplevel
        from .cmk_rules import CheckmkRuleSync, finding_from_storage
        from .rule_analysis_runner import get_analysis
        account = request.form.get('account', '')
        analysis = get_analysis(account)
        try:
            index = int(request.form.get('finding', ''))
            finding = analysis.findings[index]
        except (AttributeError, ValueError, IndexError):
            flash('That finding is gone — run the analysis again.', 'error')
            return redirect(self.get_url('.index', account=account))

        syncer = CheckmkRuleSync(account or False, probe_version=False)
        status = syncer._apply_finding(  # pylint: disable=protected-access
            finding_from_storage(finding),
            hash_labels=bool(request.form.get('hash_labels')))
        if status is None:
            flash('Nothing to apply for that finding.', 'warning')
        else:
            # The outcomes computed from the old condition are cached on
            # every host — same as a rule edit in the web interface.
            Host.objects(cache__ne={}).update(set__cache={})
            flash(status, 'success')
            # The finding described the rule as it was; it no longer
            # applies. Drop it so nobody applies it twice.
            analysis.findings.pop(index)
            analysis.save()
        return redirect(self.get_url('.index', account=account))


class CheckmkUserGenerationPreviewView(BaseView):
    """
    What the user generation rules would make of the current hosts.

    The page runs the real thing with the writing left out: the same host
    attributes, the same LDAP lookup, the same Jinja. It answers the
    question a rule form cannot — which groups the hosts actually carry,
    what the directory returns for them, and which Checkmk user each one
    ends up as.
    """

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    @staticmethod
    def _rules():
        """The enabled generation rules, for the selector"""
        # pylint: disable=import-outside-toplevel
        from .user_models import CheckmkUserGenerationRule
        return [(str(rule.id), rule.name)
                for rule in CheckmkUserGenerationRule.objects(enabled=True)
                .order_by('name')]

    @expose('/', methods=['GET'])
    def index(self):
        """Show the selector and, when one was asked for, the preview"""
        # pylint: disable=import-outside-toplevel
        from .inits import preview_generated_users
        from application.plugins.ldap.ldap import LdapSearchError

        rules_available = self._rules()
        rule_id = request.args.get('rule_id', '')
        search_filter = request.args.get('search_filter', '').strip()
        rows, errors, error = None, [], None

        if request.args.get('preview'):
            try:
                with mask_account_secrets():
                    rows, errors = preview_generated_users(rule_id or None, search_filter)
            except LdapSearchError as exp:
                error = str(exp)
            except Exception as exp:  # pylint: disable=broad-exception-caught
                error = f"{type(exp).__name__}: {exp}"

        return self.render(
            'admin/checkmk_user_generation_preview.html',
            rules=rules_available,
            rule_id=rule_id,
            search_filter=search_filter,
            rows=rows,
            errors=errors,
            error=error,
            docu_link=docu_links['cmk_user_generation'],
        )


def visible_hostnames(user):
    """
    Hostnames ``user`` may see by their account and template scope, the
    same rule as the Host list. None for an unrestricted user.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.models.host_templates import scope_hosts_to_templates
    accounts = user.account_scope()
    templates = user.template_scope()
    if accounts is None and templates is None:
        return None
    query = Host.objects()
    if accounts is not None:
        query = query.filter(source_account_name__in=list(accounts))
    return set(scope_hosts_to_templates(query, templates).scalar('hostname'))


class CheckmkFolderView(BaseView):
    """
    The Checkmk folders the host export computes: which hosts land in a
    folder and which folder options (contact groups, title, ...) it gets.
    The debug of a folder shows which host and which Export Rule gave which
    value and how the values merge.

    Read only: the rules run without Checkmk, no pool seat is taken or
    freed and nothing is saved. A user with an account or template scope
    only sees the folders of their hosts, see ``scope_folders``.
    """

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    @staticmethod
    def _accounts():
        return [a.name for a in
                Account.objects(enabled=True, type='cmkv2').order_by('name')]

    def _calculate(self, account, shadow=False):
        """
        ``(calculation, folders, error)`` for ``account`` ('' = none). With
        ``shadow`` the calculation also holds ``changes``, see shadow_changes.
        """
        # pylint: disable=import-outside-toplevel
        from .folder_view import FolderCalculation, scope_folders, shadow_changes
        if account and account not in self._accounts():
            return None, None, f"Unknown Checkmk account: {account}"
        try:
            with mask_account_secrets():
                calculation = FolderCalculation(account, shadow=shadow)
                calculation.run()
                visible = visible_hostnames(current_user)
                folders = scope_folders(calculation.folders(), visible)
                calculation.changes = shadow_changes(
                    folders, scope_folders(calculation.shadow_folders(), visible)) \
                    if shadow else None
        except Exception as exp:  # pylint: disable=broad-exception-caught
            return None, None, f"{type(exp).__name__}: {exp}"
        return calculation, folders, None

    @expose('/', methods=['GET'])
    def index(self):
        """The folder list of the chosen account"""
        account = request.args.get('account', '').strip()
        shadow = bool(request.args.get('shadow'))
        folders, error, changes = None, None, None
        if request.args.get('calculate'):
            calculation, folders, error = self._calculate(account, shadow)
            changes = calculation.changes if calculation else None
        rows = []
        if folders:
            # pylint: disable-next=import-outside-toplevel
            from .folder_view import subtree_hosts
            for path in sorted(folders):
                folder = folders[path]
                rows.append(dict(folder,
                                 depth=0 if path == '/' else path.count('/'),
                                 name=path if path == '/' else path.rsplit('/', 1)[1],
                                 total_hosts=len(subtree_hosts(folders, path))))
        return self.render(
            'admin/checkmk_folders.html',
            accounts=self._accounts(), account=account,
            calculated=bool(request.args.get('calculate')),
            rows=rows, error=error, shadow=shadow, changes=changes,
            docu_link=docu_links['cmk_folders'])

    @expose('/debug', methods=['GET'])
    def debug(self):
        """Who gave a folder which option, and what the merge made of it"""
        account = request.args.get('account', '').strip()
        path = request.args.get('folder', '').strip() or '/'
        calculation, folders, error = self._calculate(account)
        folder = None
        if folders is not None:
            folder = folders.get(path)
            if folder is None:
                error = f"No folder {path} for this account and your scope"
            else:
                with mask_account_secrets():
                    calculation.attribute_rules(folder)
        rule_url = f"{app.config['BASE_PREFIX']}admin/checkmkrule/edit/?id="
        return self.render(
            'admin/checkmk_folder_debug.html',
            account=account, path=path, folder=folder, error=error,
            entries=list(zip(folder['contributions'], folder['trace']))
            if folder else [],
            rule_url=rule_url,
            docu_link=docu_links['cmk_folders'])


def data_quality_accounts():
    """
    Enabled Checkmk (cmkv2) accounts the current user may check:
    an account-restricted user only gets their own.
    """
    scope = current_user.account_scope() \
        if current_user.is_authenticated else None
    return [a.name for a in
            Account.objects(enabled=True, type='cmkv2').order_by('name')
            if scope is None or a.name in scope]


class _DataQualityAccess:  # pylint: disable=too-few-public-methods
    """
    Who may open the Checkmk data quality pages, and which accounts they
    may pick: the full ``checkmk`` right or the ``checkmk_data_quality``
    role, limited to the user's own accounts.
    """

    def is_accessible(self):
        """ Overwrite """
        if not current_user.is_authenticated:
            return False
        return current_user.has_right('checkmk') \
            or current_user.has_right('checkmk_data_quality')

    @staticmethod
    def _accounts():
        """ The accounts the current user may check """
        return data_quality_accounts()


class CheckmkDataQualityView(_DataQualityAccess, BaseView):
    """
    Data Quality area: upload a CSV of hostnames and check them against a
    Checkmk account's monitoring data. For every host the report shows whether
    it is present, whether its agent works (the ``Check_MK`` service state) and
    which contact groups are allowed to see it.

    The report itself never changes anything in Checkmk or the syncer; the
    two actions below it write to the syncer's own CMDB only.

    Its own ``checkmk_data_quality`` role opens exactly this page, so an
    operator can be given the Data Quality area without any other part of
    the Checkmk section.
    """

    # An account-wide scan of its own menu entry, None for the host list
    # compare: finder in data_quality, result key, title, intro, button
    scan = {}

    @staticmethod
    def _template_scope():
        """The current user's CMDB-template allowlist, None = unrestricted."""
        return current_user.template_scope() \
            if current_user.is_authenticated else None

    def _render(self, accounts, selected_account='', report=None, extra=None):
        """
        Render the Data Quality page in a single place. ``extra`` carries the
        optional account-scan result blocks (``uppercase`` / ``non_fqdn``);
        anything not passed is simply undefined (falsy) in the template.
        """
        # pylint: disable=import-outside-toplevel
        from .data_quality import cmdb_template_names
        return self.render(
            'admin/checkmk_data_quality.html',
            accounts=accounts,
            selected_account=selected_account,
            scan=self.scan,
            report=report,
            templates=cmdb_template_names(self._template_scope())
            if report or any((extra or {}).get(key) for key in
                             ('not_in_syncer', 'filtered_in_cmk', 'not_in_cmk',
                              'unreachable')) else [],
            **(extra or {}))

    @staticmethod
    def _hostnames_from_request():
        """
        Collect hostnames from either the pasted textarea or the uploaded CSV.
        The textarea wins when both are filled. Returns ``(hostnames, error)``.
        """
        # pylint: disable=import-outside-toplevel
        from .data_quality import parse_hostnames_from_text, parse_hostnames_from_csv

        pasted = (request.form.get('hostnames_text') or '').strip()
        if pasted:
            return parse_hostnames_from_text(pasted), None

        upload = request.files.get('csv_file')
        if upload is not None and upload.filename:
            try:
                text = upload.read().decode('utf-8-sig', 'replace')
            except (OSError, ValueError) as error:
                return [], f'Could not read the uploaded file: {error}'
            return parse_hostnames_from_csv(text), None

        return [], 'Paste hostnames or choose a CSV file first'

    @expose('/', methods=['GET', 'POST'])
    def index(self):
        """Show the input form and, on POST, the resulting report."""
        accounts = self._accounts()
        if request.method == 'GET':
            return self._render(accounts)
        return self._handle_check(accounts)

    def _handle_check(self, accounts):
        """Validate the POST, run the check and render (or redirect on error)."""
        # pylint: disable=import-outside-toplevel
        from .data_quality import run_data_quality_check
        from .cmk2 import CmkException

        account_name = request.form.get('account')
        if account_name not in accounts:
            flash('Select a Checkmk account first', 'error')
            return redirect(self.get_url('.index'))

        hostnames, error = self._hostnames_from_request()
        if error:
            flash(error, 'error')
            return redirect(self.get_url('.index'))
        if not hostnames:
            flash('No hostnames found in the input', 'warning')
            return self._render(accounts, account_name)

        try:
            report = run_data_quality_check(account_name, hostnames,
                                            self._template_scope())
        except CmkException as error:
            flash(f"Checkmk request failed: {error}", 'error')
            return self._render(accounts, account_name)

        return self._render(accounts, account_name, report)

    @expose('/scan', methods=['POST'])
    def run_scan(self):
        """Run the account-wide scan of this page and show its result."""
        # pylint: disable=import-outside-toplevel
        from . import data_quality
        from .cmk2 import CmkException

        accounts = self._accounts()
        account_name = request.form.get('account')
        if not self.scan:
            abort(404)
        if account_name not in accounts:
            flash('Select a Checkmk account first', 'error')
            return redirect(self.get_url('.index'))
        try:
            options = {name: bool(request.form.get(name))
                       for name in self.scan.get('options', {})}
            result = getattr(data_quality, self.scan['finder'])(account_name, **options)
        except CmkException as error:
            flash(f"Checkmk request failed: {error}", 'error')
            return self._render(accounts, account_name)
        return self._render(accounts, account_name,
                            extra={self.scan['key']: result,
                                   'scan_options': list(options.items())})

    @expose('/assign_template', methods=['POST'])
    def assign_template(self):
        """Give a CMDB template to hosts that already exist in the syncer."""
        # pylint: disable=import-outside-toplevel
        from .data_quality import assign_cmdb_templates

        hostnames = [h for h in request.form.getlist('existing_hosts') if h.strip()]
        template_name = (request.form.get('template') or '').strip()
        if not hostnames:
            flash('No hosts selected to assign a template to', 'warning')
            return redirect(self.get_url('.index'))
        if not template_name:
            flash('Pick a CMDB template first', 'error')
            return redirect(self.get_url('.index'))

        try:
            result = assign_cmdb_templates(hostnames, template_name,
                                           self._template_scope())
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(self.get_url('.index'))

        msg = (f"Template '{template_name}' assigned to "
               f"{len(result['assigned'])} host(s)")
        if result['already']:
            msg += f"; {len(result['already'])} already had it"
        if result['missing']:
            msg += f"; {len(result['missing'])} no longer in the CMDB"
        flash(msg + '.', 'success')
        return redirect(self.get_url('.index'))

    @expose('/restore_archived', methods=['POST'])
    def restore_archived(self):
        """Restore the selected hosts from the Archive, as the Archive does."""
        # pylint: disable-next=import-outside-toplevel
        from application.views.host import _scope_hosts_to_user, _restore_reason
        if not current_user.has_right('host'):
            flash('You need the Hosts right to restore hosts', 'error')
            return redirect(self.get_url('.index'))
        names = [h for h in request.form.getlist('archived_hosts') if h.strip()]
        restored = 0
        reason = _restore_reason()
        for host in _scope_hosts_to_user(
                Host.objects(hostname__in=names, deleted_at__exists=True)):
            if host.restore(reason=reason):
                host.save()
                restored += 1
        flash(f'Restored {restored} host(s) from the Archive. The next Checkmk '
              'export manages them again.', 'success')
        return redirect(self.get_url('.index'))

    @expose('/create_missing', methods=['POST'])
    def create_missing(self):
        """Create the selected missing hosts as internal-CMDB objects."""
        # pylint: disable=import-outside-toplevel
        from .data_quality import create_internal_cmdb_hosts

        hostnames = [h for h in request.form.getlist('missing_hosts') if h.strip()]
        template_names = [t.strip() for t in request.form.getlist('template')
                          if t.strip()]
        domain = (request.form.get('domain') or '').strip()
        lowercase = bool(request.form.get('lowercase'))
        if not hostnames:
            flash('No hosts selected to create', 'warning')
            return redirect(self.get_url('.index'))
        if not template_names and self._template_scope() is not None:
            # A template-restricted operator only sees hosts carrying one of
            # their templates — creating hosts without one would hide them
            # from their creator the moment they are saved.
            flash('Pick one of your CMDB templates first', 'error')
            return redirect(self.get_url('.index'))

        try:
            result = create_internal_cmdb_hosts(hostnames, template_names,
                                                domain or None,
                                                self._template_scope(),
                                                lowercase=lowercase)
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(self.get_url('.index'))

        msg = f"Created {len(result['created'])} host(s) in the internal CMDB"
        if domain:
            msg += f" in domain '{domain}'"
        if lowercase:
            msg += " with lowercased names"
        if template_names:
            msg += (f" with template(s) "
                    f"{', '.join(repr(t) for t in template_names)}")
        if result['skipped']:
            msg += f"; skipped {len(result['skipped'])} already-existing host(s)"
        flash(msg + '.', 'success')
        return redirect(self.get_url('.index'))


class CheckmkUppercaseScanView(CheckmkDataQualityView):
    """The monitored hosts of an account with uppercase letters"""
    scan = {'finder': 'find_uppercase_hosts', 'key': 'uppercase',
            'title': 'Uppercase Hostnames', 'icon': 'fa-font',
            'intro': 'Lists the hosts a Checkmk account monitors whose name '
                     'has uppercase letters. Changes nothing.'}

    @expose('/', methods=['GET'])
    def index(self):
        """The account picker"""
        return self._render(self._accounts())


class CheckmkNonFqdnScanView(CheckmkUppercaseScanView):
    """The monitored hosts of an account without a domain part"""
    scan = {'finder': 'find_non_fqdn_hosts', 'key': 'non_fqdn',
            'title': 'Hosts without FQDN', 'icon': 'fa-globe',
            'intro': 'Lists the hosts a Checkmk account monitors whose name '
                     'has no domain part. Changes nothing.'}


class CheckmkNotInSyncerScanView(CheckmkUppercaseScanView):
    """The monitored hosts of an account the Syncer has no host for"""
    scan = {'finder': 'find_hosts_not_in_syncer', 'key': 'not_in_syncer',
            'title': 'Hosts not in the Syncer', 'icon': 'fa-plus-square',
            'intro': 'Lists the hosts a Checkmk account monitors that the '
                     'Syncer has no host for. Selected ones can be taken '
                     'over into the Syncer.',
            'options': {'only_syncer_label':
                        'Only hosts the Syncer exported from this account '
                        '(label cmdb_syncer), which it no longer has'}}


class _HostTableScanView(CheckmkUppercaseScanView):
    """
    A scan that lists Syncer hosts in a table: an attribute can be written
    to the ticked hosts, and each can get the template picked in its row.
    """

    @expose('/write_attribute', methods=['POST'])
    def write_attribute(self):
        """Write an attribute, by default the Checkmk folder, to the hosts."""
        # pylint: disable=import-outside-toplevel
        from application.helpers.syncer_jinja import render_jinja
        from .data_quality import write_dq_attribute, DQ_ATTRIBUTE_KEY
        hostnames = [h for h in request.form.getlist('hosts') if h.strip()]
        name = (request.form.get('attribute_name') or '').strip()
        value = request.form.get('attribute_value') or ''
        if not hostnames or not name:
            flash('Select hosts and name the attribute first', 'warning')
            return redirect(self.get_url('.index'))
        values = {host: render_jinja(value, hostname=host,
                                     folder=request.form.get(f'folder:{host}') or '/')
                  for host in hostnames}
        try:
            changed = write_dq_attribute(values, name)
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(self.get_url('.index'))
        flash(f"Attribute {DQ_ATTRIBUTE_KEY}__{name} written to {changed} "
              f"host(s), {len(hostnames) - changed} unchanged.", 'success')
        return redirect(self.get_url('.index'))

    @expose('/assign_templates', methods=['POST'])
    def assign_templates(self):
        """
        Give each selected host the template picked in its row, or with
        ``all`` in the URL the one template picked to every host of the list.
        """
        # pylint: disable=import-outside-toplevel
        from .data_quality import assign_cmdb_templates
        per_template = {}
        for_all = (request.form.get('template_all') or '').strip() \
            if request.args.get('all') else None
        # Every row of the list has its template field, ticked or not
        hosts = [key.split(':', 1)[1] for key in request.form if key.startswith('template:')] \
            if for_all is not None else request.form.getlist('hosts')
        for host in hosts:
            template = for_all if for_all is not None \
                else (request.form.get(f'template:{host}') or '').strip()
            if template:
                per_template.setdefault(template, []).append(host)
        if not per_template:
            flash('Select hosts with a template first', 'warning')
            return redirect(self.get_url('.index'))
        assigned = already = 0
        try:
            for template, hosts in per_template.items():
                result = assign_cmdb_templates(hosts, template, self._template_scope())
                assigned += len(result['assigned'])
                already += len(result['already'])
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(self.get_url('.index'))
        flash(f"Template assigned to {assigned} host(s), {already} had it already.",
              'success')
        return redirect(self.get_url('.index'))


class CheckmkFilteredInCmkScanView(_HostTableScanView):
    """
    The hosts the Checkmk Filter rules leave out of the export that are
    still in Checkmk: write their folder to an attribute, give them a
    template.
    """
    scan = {'finder': 'find_filtered_in_checkmk', 'key': 'filtered_in_cmk',
            'title': 'Filtered Hosts in Checkmk', 'icon': 'fa-filter',
            'intro': 'Lists the hosts of the Syncer the Checkmk Filter rules '
                     'leave out of the export that are still in Checkmk. Their '
                     'Checkmk folder can be written to an attribute, and they can '
                     'get a template; a template is suggested from hosts with '
                     'similar names.'}


class CheckmkNotInCmkScanView(_HostTableScanView):
    """
    The Syncer hosts the Checkmk account has no host for: write an
    attribute to them, give them a template.
    """
    scan = {'finder': 'find_hosts_not_in_checkmk', 'key': 'not_in_cmk',
            'title': 'Hosts not in Checkmk', 'icon': 'fa-minus-square',
            'intro': 'Lists the hosts of the Syncer the Checkmk account has no '
                     'host for. An attribute can be written to them, and they can '
                     'get a template; a template is suggested from hosts with '
                     'similar names.',
            'options': {'include_filtered':
                        'Also hosts the Checkmk Filter rules leave out'}}


class CheckmkUnreachableScanView(_HostTableScanView):
    """
    The Syncer hosts Checkmk monitors as not reachable: write an attribute
    to them, give them a template.
    """
    scan = {'finder': 'find_unreachable_hosts', 'key': 'unreachable',
            'title': 'Unreachable Hosts', 'icon': 'fa-chain-broken',
            'intro': 'Lists the hosts of the Syncer the Checkmk Filter rules '
                     'let through that the Checkmk account monitors as DOWN or '
                     'UNREACHABLE. An attribute can be written to them, and they '
                     'can get a template; a template is suggested from hosts with '
                     'similar names.',
            'options': {'include_agent':
                        'Also hosts whose Check_MK service is not OK'}}


class CheckmkFolderPermissionsCleanupView(BaseView):
    """
    Cleanup: list the folders of a Checkmk account with explicitly set
    permissions (contact groups) and remove them for the selected folders,
    so the next Checkmk export sets the permissions of its rules again.
    Changes Checkmk, so it needs the full ``checkmk`` right.
    """

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('checkmk')

    def _render(self, selected_account='', result=None):
        return self.render('admin/checkmk_cleanup_folder_permissions.html',
                           accounts=_DataQualityAccess._accounts(),  # pylint: disable=protected-access
                           selected_account=selected_account,
                           result=result,
                           docu_link=docu_links['cmk_cleanups'])

    def _account(self):
        """The posted account, or None after flashing why not."""
        account_name = request.form.get('account')
        if account_name not in _DataQualityAccess._accounts():  # pylint: disable=protected-access
            flash('Select a Checkmk account first', 'error')
            return None
        return account_name

    @expose('/', methods=['GET', 'POST'])
    def index(self):
        """Pick the account and, on POST, list its folders with permissions."""
        # pylint: disable=import-outside-toplevel
        from .data_quality import find_folder_permissions
        from .cmk2 import CmkException
        if request.method == 'GET':
            return self._render()
        account_name = self._account()
        if not account_name:
            return redirect(self.get_url('.index'))
        try:
            result = find_folder_permissions(account_name)
        except CmkException as error:
            flash(f"Checkmk request failed: {error}", 'error')
            return self._render(account_name)
        return self._render(account_name, result)

    @expose('/remove', methods=['POST'])
    def remove(self):
        """
        Start removing the permissions of the selected folders. It runs in
        the background: on a site with many folders it takes longer than
        a gateway in front of the Syncer waits for an answer.
        """
        # pylint: disable=import-outside-toplevel
        from .data_quality import start_folder_permissions_cleanup

        account_name = self._account()
        if not account_name:
            return redirect(self.get_url('.index'))
        paths = [p for p in request.form.getlist('folders') if p.strip()]
        if not paths:
            flash('No folders selected', 'warning')
            return redirect(self.get_url('.index'))
        start_folder_permissions_cleanup(account_name, paths)
        flash(f"Removing the permissions of {len(paths)} folder(s) in {account_name} "
              "in the background, the result appears in the Log under "
              "'Checkmk Cleanup'. Activate the changes in Checkmk afterwards, the "
              "next Checkmk export sets the permissions of its rules again.",
              'success')
        return redirect(self.get_url('.index'))


class CheckmkConfigChecksView(_DataQualityAccess, BaseView):
    """
    Data Quality: Configuration Checks. Pick a Checkmk account and the
    checks to run (see ``config_checks``), read the problems they find and
    export them as a printable report. The checks only read from Checkmk.
    """

    def _selection(self):
        """``(account, check names, error)`` from the submitted form."""
        # pylint: disable=import-outside-toplevel
        from .config_checks import get_check
        account = request.form.get('account', '')
        names = [name for name in request.form.getlist('checks')
                 if get_check(name)]
        if account not in self._accounts():
            return account, names, 'Select a Checkmk account first'
        if not names:
            return account, names, 'Select at least one check'
        return account, names, None

    def _run(self):
        """
        Run the selected checks. Returns ``(account, names, reports, None)``,
        or a redirect back to the form as the last element when the
        selection is incomplete or Checkmk fails.
        """
        # pylint: disable=import-outside-toplevel
        from requests.exceptions import RequestException
        from .config_checks import run_checks
        from .cmk2 import CmkException
        account, names, error = self._selection()
        if not error:
            try:
                return account, names, run_checks(account, names), None
            except (CmkException, RequestException) as exc:
                error = f"Checkmk request failed: {exc}"
        flash(error, 'error')
        return account, names, None, redirect(self.get_url('.index'))

    @staticmethod
    def _pdf_state():
        """Whether the PDF export works, and the hint when it does not."""
        # pylint: disable=import-outside-toplevel
        from .config_checks import pdf_available, PDF_MISSING
        available = pdf_available()
        return {'pdf_available': available,
                'pdf_missing': '' if available else PDF_MISSING}

    @expose('/', methods=['GET'])
    def index(self):
        """The account and check selection."""
        # pylint: disable=import-outside-toplevel
        from .config_checks import get_checks
        checks = get_checks()
        return self.render('admin/checkmk_config_checks.html',
                           accounts=self._accounts(), checks=checks,
                           selected_account='',
                           selected_checks=[c.name for c in checks],
                           reports=None, **self._pdf_state())

    @expose('/run', methods=['POST'])
    def run(self):
        """Run the selected checks and show their problems."""
        # pylint: disable=import-outside-toplevel
        from .config_checks import get_checks
        account, names, reports, failed = self._run()
        if failed:
            return failed
        # pylint: disable-next=import-outside-toplevel
        from .config_checks.discovery import OPTIONS
        return self.render('admin/checkmk_config_checks.html',
                           accounts=self._accounts(), checks=get_checks(),
                           selected_account=account, selected_checks=names,
                           reports=reports, discovery_options=OPTIONS,
                           can_discover=current_user.has_right('checkmk'),
                           **self._pdf_state())

    def _pdf(self, reports, account, filename):
        """``reports`` as PDF download in the syncer design"""
        # pylint: disable=import-outside-toplevel
        import os
        from flask import Response
        from .config_checks import PDF_MISSING
        try:
            from .config_checks.pdf import render_pdf
        except ImportError:
            flash(PDF_MISSING, 'error')
            return redirect(self.get_url('.index'))
        pdf = render_pdf(
            reports, account,
            brand_color=app.config.get('STYLE_NAV_BACKGROUND_COLOR'),
            logo_path=os.path.join(app.root_path, 'static', 'logo_white.png'))
        return Response(pdf, mimetype='application/pdf', headers={
            'Content-Disposition': f'attachment; filename="{filename}"'})

    @expose('/report', methods=['POST'])
    def report(self):
        """The same checks as a PDF download in the syncer design."""
        # pylint: disable=import-outside-toplevel
        from .config_checks.base import export_filename
        account, _names, reports, failed = self._run()
        if failed:
            return failed
        return self._pdf(reports, account, export_filename(account))

    @expose('/export', methods=['POST'])
    def export(self):
        """
        One topic of one check as CSV or PDF. The check runs again, like
        the PDF export of the whole page.
        """
        # pylint: disable=import-outside-toplevel
        from flask import Response
        from .config_checks.base import export_filename, section_csv, topic_report
        account, _names, reports, failed = self._run()
        if failed:
            return failed
        topic = request.form.get('topic', '')
        report = topic_report(reports[0], topic) if reports else None
        if report is None:
            flash(f"Unknown topic {topic}", 'error')
            return redirect(self.get_url('.index'))
        name = f"{report['name']}-{topic}"
        if request.form.get('format') == 'csv':
            return Response(section_csv(report['sections'][0]),
                            mimetype='text/csv; charset=utf-8', headers={
                'Content-Disposition': 'attachment; filename="'
                f'{export_filename(account, name, "csv")}"'})
        return self._pdf([report], account, export_filename(account, name))

    @expose('/discovery', methods=['POST'])
    def discovery(self):
        """
        Start a service discovery on the hosts picked in a topic. Needs the
        full Checkmk right: unlike the checks, it changes the site.
        """
        # pylint: disable=import-outside-toplevel
        from requests.exceptions import RequestException
        from .cmk2 import CmkException
        from .config_checks import discovery
        if not current_user.has_right('checkmk'):
            return {'ok': False, 'message': 'A service discovery needs the Checkmk right'}
        account = request.form.get('account', '')
        if account not in self._accounts():
            return {'ok': False, 'message': 'Select a Checkmk account first'}
        hosts = list(dict.fromkeys(host.strip() for host in request.form.getlist('hosts')
                                   if host.strip()))
        if not hosts:
            return {'ok': False, 'message': 'Select at least one host'}
        options = [key for key, _label in discovery.OPTIONS if request.form.get(key)]
        try:
            job_id = discovery.run(account, hosts, options,
                                   bool(request.form.get('activate')),
                                   current_user.email)
        except (CmkException, RequestException) as exp:
            return {'ok': False, 'message': f"Checkmk did not start the discovery: {exp}"}
        return {'ok': True, 'message': (
            f"Service discovery started on {len(hosts)} host(s), Checkmk job "
            f"{job_id}. The result is logged under Settings, Log; the "
            "Check_MK Discovery service shows it on its next run.")}
