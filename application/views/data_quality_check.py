"""
Data Quality Checks View
"""
from markupsafe import Markup, escape
from flask import abort, flash, redirect, request, url_for
from flask_admin.base import expose
from flask_admin.form import rules
from flask_admin.model.template import EndpointLinkRowAction
from flask_login import current_user
from wtforms import StringField

from application.docu_links import docu_links
from application.helpers.data_quality_checks import run_check
from application.modules.search_parser import SearchSyntaxError, parse_search
from application.views.default import DefaultModelView
from application.views._form_sections import modern_form, section

_STATE_CLASSES = {'ok': 'success', 'failed': 'danger', 'error': 'warning'}


def _render_state(_view, _context, model, _name):
    """List column: state and message of the last gate run."""
    if not model.last_state:
        return Markup('<span class="text-muted">not run yet</span>')
    badge = _STATE_CLASSES.get(model.last_state, 'secondary')
    return Markup(f'<span class="badge badge-{badge}">{escape(model.last_state)}</span> '
                  f'{escape(model.last_message or "")}')


def _render_limits(_view, _context, model, _name):
    """List column: the limits of the check in one line."""
    parts = []
    if model.minimum is not None:
        parts.append(f"min {model.minimum}")
    if model.maximum is not None:
        parts.append(f"max {model.maximum}")
    if model.max_change_percent is not None:
        parts.append(f"change {model.max_change_percent:g}%")
    return ', '.join(parts) or Markup('<span class="text-muted">none</span>')


class DataQualityCheckView(DefaultModelView):
    """
    Data Quality Checks, evaluated by the Data Quality Gate
    """
    list_template = 'admin/data_quality_check_list.html'
    docu_link = docu_links['data_quality_checks']

    column_extra_row_actions = [
        EndpointLinkRowAction("fa fa-play", ".test_view", title="Check now (not stored)"),
        *DefaultModelView.column_extra_row_actions,
    ]

    column_list = ('name', 'enabled', 'search', 'kind', 'limits',
                   'last_state', 'last_run')
    column_sortable_list = ('name', 'last_run')
    column_filters = ('name', 'enabled', 'last_state')
    column_editable_list = ['enabled']
    column_formatters = {
        'limits': _render_limits,
        'last_state': _render_state,
    }
    column_labels = {
        'last_state': 'Last result',
        'kind': 'Value',
    }

    form_excluded_columns = ('last_value', 'last_good_value', 'last_state',
                             'last_message', 'last_run')
    form_overrides = {
        'search': StringField,
        'attribute': StringField,
    }
    form_args = {
        'search': {
            'description': "Selects the hosts, same syntax as the host search, "
                           "e.g. l.country:HU or i.snow__groups:*. "
                           "Empty: all.",
        },
        'scope': {'label': 'Count'},
        'include_archived': {'label': 'Include archived hosts'},
        'kind': {'label': 'Value'},
        'attribute': {
            'description': "For Sum of the entries: the label or inventory "
                           "attribute. A list, or a text holding a JSON list, "
                           "counts each entry, any other value counts 1.",
        },
        'minimum': {'description': "Fail below this value. Empty: no minimum."},
        'maximum': {'description': "Fail above this value. Empty: no maximum."},
        'max_change_percent': {
            'label': 'Max change in percent',
            'description': "Fail when the value differs by more than this from "
                           "the last run the check passed. Empty: no limit.",
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["data_quality_checks"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Main Options',
                    'Name, notes and activation.',
                    [rules.Field('name'),
                     rules.Field('documentation'),
                     rules.Field('enabled')]),
            section('2', 'match', 'Hosts',
                    'Which hosts the check looks at.',
                    [rules.Field('search'),
                     rules.Field('scope'),
                     rules.Field('include_archived')]),
            section('3', 'out', 'Value and Limits',
                    'What is counted and when the gate fails.',
                    [rules.Field('kind'),
                     rules.Field('attribute'),
                     rules.Field('minimum'),
                     rules.Field('maximum'),
                     rules.Field('max_change_percent')]),
        ),
    ]

    def validate_form(self, form):
        """Refuse a search the gate could never run."""
        if not super().validate_form(form):
            return False
        search = getattr(form, 'search', None)
        if search is None:
            return True
        try:
            parse_search(search.data)
        except SearchSyntaxError as error:
            flash(f"Search: {error}", 'danger')
            return False
        kind = getattr(form, 'kind', None)
        attribute = getattr(form, 'attribute', None)
        if kind is not None and kind.data == 'entries' \
                and not (attribute.data or '').strip():
            flash("Sum of the entries needs an attribute.", 'danger')
            return False
        return True

    @expose('/test')
    def test_view(self):
        """Compute one check now and show the result, nothing is stored."""
        check = self.get_one(request.args.get('id', ''))
        if check is None:
            abort(404)
        state, _value, message = run_check(check, save=False)
        category = {'ok': 'success', 'failed': 'danger'}.get(state, 'warning')
        flash(f"{check.name}: {state}, {message}", category)
        return redirect(url_for('.index_view'))

    def is_visible(self):
        """Reached through the tabs of Data Quality, not a menu entry of its own."""
        return False

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('data_quality')
