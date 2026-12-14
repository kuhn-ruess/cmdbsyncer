"""
Rule Model View
"""
# pylint: disable=line-too-long,trailing-whitespace,no-name-in-module
# pylint: disable=duplicate-code
# pylint: disable=wrong-import-order,ungrouped-imports,signature-differs
from datetime import datetime
from mongoengine.errors import NotUniqueError


from flask import flash

from wtforms import HiddenField, StringField, TextAreaField
from flask_login import current_user
from flask_admin.form import rules
from markupsafe import Markup, escape
from application.views.default import DefaultModelView
from application.views.rule_matches import RuleMatchesMixin
from application.modules.rule.models import filter_actions, rule_types, condition_types
from application.modules.rule.list_source import is_list_rule, parse_rule_list
from application.docu_links import docu_links
from application.helpers.sates import add_changes
from application.models.host import Host
from flask_admin.contrib.mongoengine.filters import BooleanEqualFilter, FilterLike



#   .-- Renderer
condition_types={
    'equal': "exact match",
    'in': "contains",
    'not_in': "not contains", 
    'in_list': "value in your list",
    'string_in_list': "string in Python list",
    'ewith': "ends with",
    'swith': "starts with",
    'regex': "regex match",
    'bool': "boolean match",
    'older_than': "older than",
    'newer_than': "newer than",
    'ignore': "always match",
}

div_open = rules.HTML('<div class="form-check form-check-inline">')
div_close = rules.HTML("</div>")

DIVIDER = '<div class="row"><div class="col"><hr></div>'\
          '<div class="col-auto">%s</div><div class="col"><hr></div></div>'


form_subdocuments_template = {
    'conditions': {
        'form_subdocuments' : {
            '': {
                'form_widget_args': {
                    'hostname_match': {
                        'style': (
                            'background-color: #2EFE9A; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'border: 1px solid #1abc9c; '
                            'width: 900px;'
                        )
                    },
                    'hostname': {
                        'style': (
                            'background-color: #2EFE9A; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'font-weight: bold; '
                            'border: 1px solid #1abc9c; '
                            'width: 300px;'
                        ),
                        'size': 35
                    },
                    'tag_match': {
                        'style': (
                            'background-color: #81DAF5; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'border: 1px solid #3498db; '
                            'width: 900px;'
                        )
                    },
                    'tag': {
                        'style': (
                            'background-color: #81DAF5; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'font-family: monospace; '
                            'border: 1px solid #3498db; '
                            'width: 300px;'
                        )
                    },
                    'value_match': {
                        'style': (
                            'background-color: #81DAF5; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'border: 1px solid #3498db; '
                            'width: 900px;'
                        )
                    },
                    'value': {
                        'style': (
                            'background-color: #81DAF5; '
                            'border-radius: 5px; '
                            'padding: 6px 10px; '
                            'font-family: monospace; '
                            'border: 1px solid #3498db; '
                            'width: 300px;'
                        )
                    },
                    'match_type': {'class': 'cond-match-type'},
                },
                'form_overrides' : {
                    'hostname': StringField,
                    'tag': StringField,
                    'value': StringField,
                },
                'form_rules' : [
                    rules.HTML("<div class='condition'>"),
                    rules.HTML('<button type="button" value="host" class="btn btn-info btnCondition">Match by Hostname</button>'),
                    rules.HTML('<button type="button" value="attr" class="btn btn-info btnCondition">Match by Attribute</button>'),
                    rules.HTML('<hr>'),
                    rules.HTML('<div class="hidden">'),
                    rules.Field('match_type',),
                    rules.HTML('</div>'),

                    rules.HTML("<div class='cond-host'>"),
                    rules.HTML("<div class='form-row mb-2'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('hostname'),
                    rules.HTML("</div>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('hostname_match'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("<div class='form-row mb-3'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('hostname_match_negate'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("</div><div class='cond-attr' style='display: none;'>"),

                    rules.HTML("<div class='form-row mb-2'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('tag'),
                    rules.HTML("</div>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('tag_match'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("<div class='form-row mb-3'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('tag_match_negate'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("<div class='form-row mb-2'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('value'),
                    rules.HTML("</div>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('value_match'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("<div class='form-row'>"),
                    rules.HTML("<div class='col-auto'>"),
                    rules.Field('value_match_negate'),
                    rules.HTML("</div>"),
                    rules.HTML("</div>"),
                    
                    rules.HTML("</div></div>"),
                ]
            }
        }
    }
}

def _render_jinja(_view, _context, model, name):
    """
    Render a field containing a Jinja template as a plain code block.
    The previous Pygments-based highlighter (1) had a typo in its
    `style=` kwarg so the colour scheme silently fell back to the
    default and (2) emitted CSS classes for which no stylesheet was
    actually loaded, producing colourless tokens wrapped in markup
    that picked up Pygments' built-in `<div class="highlight"><pre>`
    light background. Render the value as theme-aware preformatted
    text — readable in every theme — and skip the syntax highlight,
    which the rule-list overview doesn't need.
    """
    value = str(model[name] or '')
    return Markup(
        f'<pre class="syncer-code">{escape(value)}</pre>'
    )

def _render_condition_typ(_view, _context, model, _name):
    """
    Render Condition Typ
    """
    badges = {
            'all': 'success',
            'any': 'warning',
            'anyway': 'danger',
    }
    if is_list_rule(model):
        # Conditions left over from the per host source do not apply
        return Markup('<span class="badge badge-secondary">Pasted list</span>')
    typ = model.condition_typ
    if typ not in badges:
        # Unset / unknown condition type (e.g. rules imported from a Checkmk
        # folder without an explicit type) — render a neutral marker instead
        # of crashing the whole list with a KeyError.
        return Markup('<span class="text-muted">—</span>')

    rule_names = dict(rule_types)
    return Markup(f'<span class="badge badge-{escape(badges[typ])}">'
                  f'{escape(rule_names[typ])}</span>')

def _render_filter_outcomes(_view, _context, model, _name):
    """
    Render Filter outcomes
    """
    html = ""
    for entry in model.outcomes:
        action = escape(dict(filter_actions)[entry.action])
        value = ""
        if entry.attribute_name:
            value = f'<pre class="syncer-code">{escape(str(entry.attribute_name))}</pre>'
        html += f'''
            <div class="card">
              <div class="card-body">
                <h6 class="card-subtitle mb-2 text-muted">{action}</h6>
                <div class="card-text">
                 {value}
                </div>
              </div>
            </div>
            '''
    return Markup(html)


def _render_attribute_outcomes(_view, _context, model, _name):
    """
    Render attribute outcomes
    """
    html = ""
    for entry in model.outcomes:
        html += f'''
            <div class="card">
              <div class="card-body">
                <p class="card-text">
                 <span class="badge badge-primary">
                 {escape(entry.attribute_name)}</span><b>:</b><span class="badge badge-info">
                {escape(entry.attribute_value)}
                </span>
                </p>
              </div>
            </div>
            '''
    return Markup(html)


def invalidate_host_rule_caches():
    """
    Drop the per-host rule outcome caches after a rule was changed.

    ``db_host.cache`` is only reset when the host's own labels or inventory
    change — a rule edit alone never touches it. Exports would keep using
    the outcomes cached before the edit until every host happens to be
    re-imported (reported from the field: a corrected downtime rule
    exported nothing for most hosts). Outcome cache keys are heterogeneous
    (e.g. 'ExportDowntimes', qualname-based keys), so a prefix-scoped clear
    is not possible — drop the whole cache, the next run recomputes it.
    """
    Host.objects(cache__ne={}).update(set__cache={})


def _render_list_source(model):
    """What a rule from a pasted list is rendered from: its rows and columns."""
    parsed = parse_rule_list(model)
    if parsed.errors:
        text = f'<span class="badge badge-danger">List not valid</span> ' \
               f'{escape(parsed.errors[0])}'
    else:
        rows = len(parsed.rows)
        text = f'<span class="badge badge-info">{rows} row{"" if rows == 1 else "s"}</span> ' \
               f'{escape(", ".join(parsed.columns))}'
    return Markup(f'''
                <div class="card">
                  <div class="card-body">
                    <h6 class="card-subtitle mb-2 text-muted">Pasted list</h6>
                    <p class="card-text">{text}</p>
                  </div>
                </div>
                ''')


def _render_without_conditions(ignored):
    """A rule matching every host, with the number of conditions it ignores."""
    html = '<span class="badge badge-warning">All hosts</span>'
    if ignored:
        html += (f'<br><small class="text-muted text-nowrap">'
                 f'{ignored} condition{"" if ignored == 1 else "s"} ignored</small>')
    return Markup(html)


def _render_full_conditions(_view, _context, model, _name):
    """
    Render full condition set which contains host or labels
    """
    if is_list_rule(model):
        # Conditions left over from the per host source do not apply
        return _render_list_source(model)
    if getattr(model, 'condition_typ', None) == 'anyway':
        # The conditions are ignored, showing them would suggest they apply.
        return _render_without_conditions(len(model.conditions or []))
    # Rules created programmatically or via JSON import may carry None in
    # the negate booleans or match-type fields — render them like their
    # defaults instead of raising a KeyError that breaks the whole list view.
    negate = {
        True: 'not ',
        False: ' ',
    }
    html = ""
    for entry in model.conditions:
        if entry.match_type == 'host':
            html += f'''
                <div class="card">
                  <div class="card-body">
                    <h6 class="card-subtitle mb-2 text-muted">Hostname</h6>
                    <p class="card-text">
                     <span class="badge badge-primary">
                     {escape(negate[bool(entry.hostname_match_negate)])}
                     {escape(condition_types.get(entry.hostname_match, ''))}</span>
                    <span class="badge badge-info">{escape(entry.hostname or '')}</span>
                    </p>
                  </div>
                </div>
                '''
        else:
            html += f'''
                <div class="card">
                  <div class="card-body">
                    <h6 class="card-subtitle mb-2 text-muted">Key</h6>
                    <p class="card-text">
                     <span class="badge badge-primary">
                        {escape(negate[bool(entry.tag_match_negate)])}{escape(
                            condition_types.get(entry.tag_match, ''))}
                     </span>
                     <span class="badge badge-info">{escape(entry.tag or '')}</span>
                    </p>
                    <h6 class="card-subtitle mb-2 text-muted">Value</h6>
                    <p class="card-text">
                    <span class="badge badge-primary">
                        {escape(negate[bool(entry.value_match_negate)])} {escape(
                            condition_types.get(entry.value_match, ''))}
                    </span>
                    <span class="badge badge-info">{escape(entry.value or '')}</span>
                    </p>
                  </div>
                </div>
                '''
    return Markup(html)

#.
#   .-- Rule Model

def get_rule_json(_view, _context, model, _name):
    """
    Export Given Rulesets, Cant be imported from views
    So its duplicate
    """
    return model.to_json()


# --- Modern rule-form styling ---------------------------------------------
# Every rule form across all systems (Checkmk, Netbox, Ansible, Idoit,
# VMware, Custom Attributes, etc.) follows the same 3-step layout:
# Main Options → Conditions → Outcomes. The shared helpers now live in
# application/views/_form_sections so non-rule forms (Account, etc.)
# can reuse the same look.
from application.views._form_sections import section as _section, modern_form  # noqa: E402  # pylint: disable=wrong-import-position


def _modern_rule_form(main_fields, condition_fields, outcome_fields,
                      outcome_title='Outcomes',
                      outcome_desc='What happens when the conditions match.'):
    """Return a full `form_rules` list styled as three step-cards."""
    return modern_form(
        _section('1', 'main', 'Main Options',
                 'Name, description, activation and evaluation order.',
                 main_fields),
        _section('2', 'cond', 'Conditions',
                 'When does this rule apply? '
                 'Match hostname or any host attribute.',
                 condition_fields),
        _section('3', 'out', outcome_title, outcome_desc,
                 outcome_fields),
    )


class RuleModelView(DefaultModelView):
    """
    Rule Model
    """

    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }

    form_rules = _modern_rule_form(
        main_fields=[
            rules.Field('name'),
            rules.Field('documentation'),
            div_open,
            rules.NestedRule(('enabled', 'last_match')),
            div_close,
            rules.Field('sort_field'),
        ],
        condition_fields=[
            rules.Field('condition_typ'),
            rules.Field('conditions'),
        ],
        outcome_fields=[rules.Field('outcomes')],
        outcome_title='Outcomes',
        outcome_desc='What the rule does to matching hosts — e.g. set '
                     'folder, add attribute, create group.',
    )

    form_widget_args = {
        #'enabled' : {'class': 'form-check-input'}
    }

    column_descriptions = {
        "last_match": 'No more rules match for objects matching this rule',
        "condition_typ": 'Either all Conditions, '\
                         'one condition or no condition need to match'\
                         'in order that the rule apply',
    }


    column_sortable_list = (
        'name',
        'enabled',
        'sort_field',
    )

    column_default_sort = ("sort_field", False)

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

    column_editable_list = [
        'enabled',
    ]
    form_subdocuments = form_subdocuments_template

    column_formatters = {
        'render_full_conditions': _render_full_conditions,
        'render_attribute_outcomes': _render_attribute_outcomes,
        'condition_typ': _render_condition_typ,
    }

    form_overrides = {
        'name': StringField,
        'render_full_conditions': HiddenField,
        'render_attribute_outcomes': HiddenField,
    }

    column_labels = {
        'render_full_conditions': "Conditions",
        'render_attribute_outcomes': "New Attributes",
    }

    column_exclude_list = [
        'conditions', 'outcomes'
    ]   

    # Outcome fields that get the Jinja help panel next to them, and a note
    # the panel shows on top.
    jinja_help_fields = ()
    jinja_help_note = ''
    # Name of the variables catalog in helpers/jinja_help.py the rule hands
    # in (default: the one of the host attribute rules).
    jinja_help_variables = 'RULE_VARIABLES'
    # Further groups as (group title, name of the catalog in jinja_help).
    jinja_help_extra = ()

    def render(self, template, **kwargs):
        """
        Hand the Jinja help panel its content on the create and edit page.
        """
        if self.jinja_help_fields and template in (self.create_template,
                                                   self.edit_template):
            # Web only: the rule module is also imported without the helpers.
            from application.helpers import jinja_help  # pylint: disable=import-outside-toplevel
            kwargs['jinja_help'] = jinja_help.jinja_help(
                self.jinja_help_fields, self.jinja_help_note,
                getattr(jinja_help, self.jinja_help_variables),
                [(group, getattr(jinja_help, catalog))
                 for group, catalog in self.jinja_help_extra])
        return super().render(template, **kwargs)

    def create_model(self, form):
        """ 
        Create model
        """
        try:
            return super().create_model(form)
        except NotUniqueError:
            flash("Duplicate Entry Name", "error")
            return False

    def on_bulk_change(self):
        """
        A bulk action wrote rules past the form hooks — drop the outcomes
        computed from them, the same way an edit does.
        """
        invalidate_host_rule_caches()

    def on_model_change(self, form, model, is_created):
        """
        Overwrite Actions on Model Change
        """
        add_changes()
        invalidate_host_rule_caches()

        try:
            super().on_model_change(form, model, is_created)
        except NotUniqueError as exce:
            flash("Duplicate Entry Name", "error")
            raise ValueError("NotUniqueError: Object name not Unique") from exce

    def on_model_delete(self, model):
        """
        Overwrite Actions on Model Delete
        """
        add_changes()
        invalidate_host_rule_caches()

        return super().on_model_delete(model)

    def get_export_name(self, export_type):
        """
        Overwrite Filename
        """
        now = datetime.now()

        dt_str = now.strftime("%Y%m%d%H%M")
        return f"{self.model.__name__}_{dt_str}.syncer_json"


    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('rule')

#.
#   .-- Filter
class FiltereModelView(RuleMatchesMixin, DefaultModelView):
    """
    Filter
    """
    match_stage = 'filter'

    can_export = True

    export_types = ['syncer_rules', ]

    column_export_list = ('name', )

    column_formatters_export = {
        'name': get_rule_json
    }


    form_subdocuments = form_subdocuments_template

    form_rules = _modern_rule_form(
        main_fields=[
            rules.Field('name'),
            rules.Field('documentation'),
            div_open,
            rules.NestedRule(('enabled', 'last_match')),
            div_close,
            rules.Field('sort_field'),
        ],
        condition_fields=[
            rules.Field('condition_typ'),
            rules.Field('conditions'),
        ],
        outcome_fields=[rules.Field('outcomes')],
        outcome_title='Filter Actions',
        outcome_desc='Which labels / attributes pass through for matching hosts.',
    )

    column_exclude_list = [
        'conditions', 'outcomes',
    ]

    column_default_sort = ("sort_field", True), ("name", True)

    column_sortable_list = (
        'name',
        'sort_field',
        'enabled',
    )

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

    column_editable_list = [
        'enabled',
    ]

    column_formatters = {
        'render_full_conditions': _render_full_conditions,
        'render_filter_outcome': _render_filter_outcomes,
        'condition_typ': _render_condition_typ,
    }

    form_overrides = {
        'render_filter_outcome': HiddenField,
        'render_full_conditions': HiddenField,
    }

    column_labels = {
        'render_filter_outcome': "Filter Parameters",
        'render_full_conditions': "Conditions",
    }

    def get_export_name(self, export_type):
        """
        Overwrite Filename
        """
        now = datetime.now()

        dt_str = now.strftime("%Y%m%d%H%M")
        return f"{self.model.__name__}_{dt_str}.syncer_json"

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('rule')

    def create_model(self, form):
        """ 
        Create model
        """
        try:
            return super().create_model(form)
        except NotUniqueError:
            flash("Duplicate Entry Name", "error")
            return False

    def on_bulk_change(self):
        """
        A bulk action wrote rules past the form hooks — drop the outcomes
        computed from them, the same way an edit does.
        """
        invalidate_host_rule_caches()

    def on_model_change(self, form, model, is_created):
        """
        Overwrite Actions on Model Change
        """
        add_changes()
        invalidate_host_rule_caches()

        try:
            super().on_model_change(form, model, is_created)
        except NotUniqueError as exce:
            flash("Duplicate Entry Name", "error")
            raise ValueError("NotUniqueError: Object name not Unique") from exce

    def on_model_delete(self, model):
        """
        Overwrite Actions on Model Delete
        """
        add_changes()
        invalidate_host_rule_caches()

        return super().on_model_delete(model)

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        base_config = dict(self.form_subdocuments)
        # A subclass may bring its own outcome form. A Whitelist Attribute
        # takes one name or a whole list, pasted one per line.
        base_config.setdefault('outcomes', {'form_subdocuments': {'': {
            'form_overrides': {'attribute_name': TextAreaField},
            'form_widget_args': {'attribute_name': {'rows': 3}},
            'form_args': {'attribute_name': {'description': (
                'Whitelist Attribute: one name or a list, one per line or comma '
                'separated.')}},
        }}})
        self.form_subdocuments = base_config

        super().__init__(model, **kwargs)
#.
#   .-- Rewrite Attributes
def _render_attribute_rewrite(_view, _context, model, _name):
    """
    Render Attribute outcomes
    """
    html = ""
    for entry in model.outcomes:
        old_attr_name = entry.old_attribute_name
        new_attr_name  = entry.new_attribute_name

        value = (
            f'<pre class="syncer-code">{escape(str(entry.new_value or ""))}</pre>'
        )

        if old_attr_name and new_attr_name:
            attribute_name = f"Rewrite from {old_attr_name} to {new_attr_name}"
        elif old_attr_name:
            attribute_name = old_attr_name
        else:
            attribute_name = new_attr_name

        html += f'''
            <div class="card">
              <div class="card-body">
                <h6 class="card-subtitle mb-2 text-muted">New Attribute</h6>
                <p class="card-text">
                {escape(attribute_name)}
                </p>
                <h6 class="card-subtitle mb-2 text-muted">To new Value</h6>
                {value}
              </div>
            </div>
            '''
    return Markup(html)


class RewriteAttributeView(RuleMatchesMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Custom Attribute Model View
    """
    match_stage = 'rewrite'
    jinja_help_fields = ('new_attribute_name', 'new_value')
    jinja_help_note = 'Rendered as Jinja when the Operation is set to Jinja.'

    def __init__(self, model, **kwargs):
        """
        Update elements
        """
        self.column_formatters.update({
            'render_attribute_rewrite': _render_attribute_rewrite,
        })

        self.form_overrides.update({
            'render_attribute_rewrite': HiddenField,
        })

        self.column_labels.update({
            'render_attribute_rewrite': "Attribute Rewrites",
        })

        base_config = dict(self.form_subdocuments)
        base_config.update({
            'outcomes': {
                'form_subdocuments' : {
                    '': {
                        'form_args': {
                            'overwrite_name': {'label': 'Operation'},
                            'overwrite_value': {'label': 'Operation'},
                        },
                        'form_overrides' : {
                            'old_attribute_name': StringField,
                            'new_attribute_name': StringField,
                        },
                        'form_widget_args': {
                            'overwrite_name': {'style': 'background-color: #2EFE9A;' },
                            'old_attribute_name': {'style': 'background-color: #2EFE9A;' },
                            'new_attribute_name': {'style': 'background-color: #2EFE9A;' },
                            'overwrite_value': { 'style': 'background-color: #81DAF5;' },
                            'new_value': { 'style': 'background-color: #81DAF5;' },
                        },
                        'form_rules' : [
                            rules.HTML(f'<i class="fa fa-info"></i><a href="{docu_links["rewrite"]}"'\
                                        'target="_blank" class="badge badge-light">Documentation</a>'),
                            rules.HTML("<div class='form-row'><div class='col'>"),
                            rules.FieldSet(
                                ('overwrite_name', 'old_attribute_name','new_attribute_name'),
                                 "Attribute Name"),
                            rules.HTML("</div><div class='col tag'>"),
                            rules.FieldSet(
                                ( 'overwrite_value', 'new_value'
                                ), "Attribute Value"),
                            rules.HTML("</div></div>"),
                        ]
                    },
                },
            }
        })
        self.form_subdocuments = base_config

        super().__init__(model, **kwargs)
#.
