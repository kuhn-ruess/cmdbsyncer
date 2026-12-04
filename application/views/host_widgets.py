"""
WTForms widgets/fields used by the Host model views.

Extracted from `application.views.host` to keep the main module focused on
ModelView wiring; the widgets here are pure presentation and have no
dependency on Flask-Admin or the Host model itself, so they round-trip
cleanly into their own file.
"""
from markupsafe import Markup, escape
from wtforms import Field

from application.models.host_templates import (active_templates,
                                               merged_attribute_keys)


class StaticLabelWidget:  # pylint: disable=too-few-public-methods
    """
    Design for Lablels in Views
    """
    def __call__(self, field, **kwargs):
        html = '<div class="card"><div class="card-body">'
        entries = []
        for key, value in field.data.items():
            html_entry = ""
            html_entry += f'<span class="badge badge-primary">{escape(key)}</span>:'
            html_entry += f'<span class="badge badge-info">{escape(value)}</span>'
            entries.append(html_entry)
        html += ", ".join(entries)
        html += "</div></div>"
        return Markup(html)


class StaticLabelField(Field):
    """
    Helper for Widget
    """
    widget = StaticLabelWidget()

    def _value(self):
        return str(self.data) if self.data else ''


class StaticTemplateLabelWidget:  # pylint: disable=too-few-public-methods
    """
    Design for Template Labels in Views
    """
    _INTRO = (
        '<p class="text-muted small" style="margin-bottom:6px;">'
        '<i class="fa fa-info-circle"></i> '
        'These labels originate from the templates assigned above. They '
        'are read-only here and are merged into the host labels at export '
        'time — manual labels below win on conflicts, except for the '
        'attributes configured as merged: those are collected from every '
        'template, comma separated, and appended to the host value.'
        '</p>'
    )

    def __call__(self, field, **kwargs):
        model = field.object_data
        templates = active_templates(model) if model else []
        if not templates:
            return Markup(
                self._INTRO
                + '<div class="alert alert-info">'
                'No templates assigned — no template labels apply.'
                '</div>'
            )

        html = self._INTRO
        had_entries = False
        merge_keys = merged_attribute_keys()
        for template in templates:
            if not hasattr(template, 'labels') or not template.labels:
                continue
            had_entries = True
            entries = [
                f'<span class="badge badge-primary">{escape(key)}</span>'
                f':<span class="badge badge-info">{escape(value)}</span>'
                + ('<span class="badge badge-success" title="Merged '
                   'attribute: collected from every template, comma '
                   'separated">merge</span>'
                   if key in merge_keys else '')
                for key, value in template.labels.items()
            ]
            html += (
                f'<div class="card" style="margin-bottom:4px; '
                f'border-left: 3px solid #3498db;">'
                # Theme-aware header: the themes define --surface-* tokens,
                # the fallback keeps the light look on plain Bootstrap. A
                # hardcoded light background made the header unreadable on
                # the dark themes.
                f'<div class="card-header p-1" '
                f'style="background-color:var(--surface-subtle, #eef6fc); '
                f'color:var(--surface-text, inherit);">'
                f'<i class="fa fa-clone"></i> '
                f'<strong>{escape(template.hostname)}</strong>'
                f'</div>'
                f'<div class="card-body p-2">{" ".join(entries)}</div>'
                f'</div>'
            )
        if had_entries:
            return Markup(html)
        return Markup(
            self._INTRO
            + '<div class="alert alert-warning">'
            'Assigned templates carry no labels.'
            '</div>'
        )


class StaticTemplateLabelField(Field):
    """
    Helper for Widget
    """
    widget = StaticTemplateLabelWidget()

    def _value(self):
        return str(self.data) if self.data else ''


class StaticLogWidget:  # pylint: disable=too-few-public-methods
    """
    Design for Lists in Views
    """
    def __call__(self, field, **kwargs):
        html = '<div class="card"><div class="card-body">'
        html += "<table class='table'>"
        for line in field.data:
            html += f"<tr><td>{escape(line[:160])}</td></tr>"
        html += "</table>"
        html += "</div></div>"
        return Markup(html)


class StaticLogField(Field):
    """
    Helper for Widget
    """
    widget = StaticLogWidget()

    def _value(self):
        return str(self.data) if self.data else ''
