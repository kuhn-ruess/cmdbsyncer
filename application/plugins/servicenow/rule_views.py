"""
ServiceNow export rule views
"""
from flask_login import current_user
from markupsafe import Markup, escape
from wtforms import HiddenField

from application.modules.rule.views import RuleModelView
from application.modules.rule.list_source_views import ListSourceViewMixin
from .models import servicenow_outcome_types


def _render_servicenow_outcome(_view, _context, model, _name):
    """
    Render ServiceNow outcome
    """
    labels = dict(servicenow_outcome_types)
    html = "<table width=100%>"
    for idx, entry in enumerate(model.outcomes):
        html += f"<tr><td>{idx}</td><td>{escape(labels.get(entry.action, entry.action))}</td>"
        if entry.param:
            html += f"<td><b>{escape(entry.param)}</b></td>"
        html += "</tr>"
    html += "</table>"
    return Markup(html)


class ServiceNowCustomAttributesView(ListSourceViewMixin, RuleModelView):  # pylint: disable=too-many-ancestors
    """
    Export rule model view
    """
    list_source_creates = 'ServiceNow CI'
    list_source_help_items = (
        'The column <code>hostname</code> (or <code>name</code>) is the '
        'name of the CI, a row without it creates none.',
    )
    list_source_outcome = ('ServiceNow Actions',
                           'Class, fields, correlation id and identifier fields of the CI.')
    list_source_template_fields = (('param', 'Parameter'),)

    def __init__(self, model, **kwargs):
        """
        Update elements
        """

        self.column_formatters.update({
            'render_servicenow_outcome': _render_servicenow_outcome,
        })

        self.form_overrides.update({
            'render_servicenow_outcome': HiddenField,
        })

        self.column_labels.update({
            'render_servicenow_outcome': "ServiceNow actions",
        })

        super().__init__(model, **kwargs)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('servicenow')
