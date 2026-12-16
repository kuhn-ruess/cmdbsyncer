"""
Lookup Table View
"""
from markupsafe import Markup, escape
from flask import flash, jsonify, request, url_for
from flask_admin import expose
from flask_admin.form import rules
from flask_login import current_user
from wtforms import StringField, TextAreaField

from application.docu_links import docu_links
from application.helpers.lookup_table import (
    MODE_TABLE, clear_cache, parse_lookup_table,
)
from application.helpers.sates import add_changes
from application.modules.rule.views import get_rule_json, invalidate_host_rule_caches
from application.views.default import DefaultModelView
from application.views._form_sections import modern_form, section


def _render_table_summary(_view, _context, model, _name):
    """List column: the columns of a table and how many keys it has."""
    columns, rows, errors = parse_lookup_table(model.entries, model.mode)
    if errors:
        return Markup('<span class="text-danger">invalid</span>')
    if not columns:
        return Markup('<em>empty</em>')
    unit = 'rows' if model.mode == MODE_TABLE else 'keys'
    return Markup(f'{len(rows)} {unit}, columns: '
                  f'<code>{escape(", ".join(columns))}</code>')


_HELP = Markup(
    '<div class="small" style="margin-bottom: 8px;"><ul style="padding-left: 18px;">'
    '<li><b>First line = column names</b>, every further line one entry. '
    '<b>Key / Value</b>: the first column is a unique key, the other columns '
    'are values. <b>Table</b>: any number of columns, also a single one, '
    'values may repeat.</li>'
    '<li>Separator (tab from a spreadsheet, <code>;</code>, <code>,</code> or '
    '<code>|</code>) is detected from the first line.</li>'
    "<li>Use it in any Jinja field: <code>{{ lookup('table_name', location) }}"
    "</code> gives the second column of the line whose key is the value of "
    "<code>location</code>, <code>{{ lookup('table_name', location, "
    "'datacenter') }}</code> the column <code>datacenter</code>, "
    "<code>{{ lookup('table_name', location, default='unknown') }}</code> "
    "a fallback.</li>"
    "<li><code>{% for row in lookup_rows('table_name') %}{{ row.location }}"
    "{% endfor %}</code> loops over every line, in both modes.</li>"
    '</ul></div>')


def lookup_preview(name, mode, entries, key):
    """
    What the templates get from a table as typed in the form: its
    columns, which one is the key and which one `lookup()` returns, the
    call to copy and, for `key`, the result.
    """
    columns, rows, errors = parse_lookup_table(entries or '', mode)
    name = (name or '').strip() or 'table_name'
    result = {'errors': errors, 'columns': columns, 'rows': len(rows),
              'mode': mode or ''}
    if errors or not columns:
        return result
    if mode == MODE_TABLE:
        result['call'] = (f"{{% for row in lookup_rows('{name}') %}}"
                          f"{{{{ row.{columns[0]} }}}}{{% endfor %}}")
        return result
    result['key_column'] = columns[0]
    result['value_column'] = columns[1]
    result['call'] = f"{{{{ lookup('{name}', <attribute>) }}}}"
    result['other_calls'] = [f"{{{{ lookup('{name}', <attribute>, '{column}') }}}}"
                             for column in columns[2:]]
    key = (key or '').strip()
    if key:
        row = next((row for row in rows if row[columns[0]] == key), None)
        result['key'] = key
        result['found'] = row is not None
        result['value'] = row[columns[1]] if row else ''
    return result


_PREVIEW = """
<div id="lookup-preview" class="app-card small" style="margin-top: 8px; padding: 10px;"
     data-url="%(url)s">
  <b>Preview</b>
  <div class="lookup-preview-body" style="margin-top: 6px;"></div>
  <div class="lookup-preview-test" style="margin-top: 8px; display: none;">
    Test a key: <input type="text" class="form-control form-control-sm lookup-preview-key"
      style="display: inline-block; width: 220px;" placeholder="value of the attribute">
    <span class="lookup-preview-result" style="margin-left: 8px;"></span>
  </div>
</div>
<script>
(function () {
  var box = document.getElementById('lookup-preview');
  var form = box.closest('form');
  var body = box.querySelector('.lookup-preview-body');
  var test = box.querySelector('.lookup-preview-test');
  var keyInput = box.querySelector('.lookup-preview-key');
  var result = box.querySelector('.lookup-preview-result');
  var timer = null;
  function esc(text) {
    var div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
  }
  function code(text) { return '<code>' + esc(text) + '</code>'; }
  function show(data) {
    if (data.errors && data.errors.length) {
      body.innerHTML = '<span class="text-danger">' + data.errors.map(esc).join('<br>')
        + '</span>';
      test.style.display = 'none';
      return;
    }
    if (!data.columns || !data.columns.length) {
      body.innerHTML = '<em>Paste the table: first line the column names.</em>';
      test.style.display = 'none';
      return;
    }
    var html = 'Header (not an entry): ' + data.columns.map(code).join(' ')
      + ', ' + data.rows + ' entries.<br>';
    if (data.key_column) {
      html += 'Searched in the first column ' + code(data.key_column)
        + ', the result is the column ' + code(data.value_column) + '.<br>'
        + 'Use: ' + code(data.call) + ', with the attribute of the host whose '
        + 'value is a key, without quotes.';
      if (data.other_calls.length) {
        html += '<br>Other columns: ' + data.other_calls.map(code).join(', ');
      }
      test.style.display = '';
      if (data.key !== undefined) {
        result.innerHTML = data.found ? '&rarr; ' + code(data.value)
          : '<span class="text-warning">not in the table, the default '
            + '(empty) is used</span>';
      } else {
        result.innerHTML = '';
      }
    } else {
      html += 'Mode Table: loop over the rows, e.g. ' + code(data.call);
      test.style.display = 'none';
    }
    body.innerHTML = html;
  }
  function refresh() {
    var data = new FormData();
    ['csrf_token', 'name', 'mode', 'entries'].forEach(function (field) {
      var input = form.querySelector('[name="' + field + '"]');
      data.append(field, input ? input.value : '');
    });
    data.append('key', keyInput.value);
    fetch(box.dataset.url, {method: 'POST', body: data, credentials: 'same-origin'})
      .then(function (response) { return response.json(); })
      .then(show)
      .catch(function () { body.innerHTML = '<em>No preview available.</em>'; });
  }
  function later() { clearTimeout(timer); timer = setTimeout(refresh, 400); }
  ['name', 'mode', 'entries'].forEach(function (field) {
    var input = form.querySelector('[name="' + field + '"]');
    if (input) { input.addEventListener('input', later); input.addEventListener('change', later); }
  });
  keyInput.addEventListener('input', later);
  refresh();
})();
</script>
"""


class _PreviewRule(rules.BaseRule):  # pylint: disable=too-few-public-methods
    """The preview box, with the URL of the view it belongs to."""

    def __call__(self, form, form_opts=None, field_args=None):
        return Markup(_PREVIEW % {'url': escape(url_for('.preview'))})


class LookupTableView(DefaultModelView):
    """
    Lookup Tables
    """
    can_export = True
    export_types = ['syncer_rules', ]
    column_export_list = ('name', )
    column_formatters_export = {
        'name': get_rule_json
    }

    column_list = ('name', 'mode', 'documentation', 'entries')
    column_sortable_list = ('name',)
    column_filters = ('name',)
    column_formatters = {
        'entries': _render_table_summary,
    }
    column_labels = {
        'entries': 'Table',
    }

    form_overrides = {
        'name': StringField,
        'entries': TextAreaField,
    }

    form_args = {
        'entries': {'label': 'Table'},
    }

    form_widget_args = {
        'entries': {
            'rows': 20,
            'style': 'font-family: monospace; white-space: pre;',
            'placeholder': 'location;datacenter\nsite-a;DC1\nsite-b;DC2',
        },
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["lookup_tables"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Main Options',
                    'Name the table the way templates refer to it.',
                    [rules.Field('name'),
                     rules.Field('mode'),
                     rules.Field('documentation')]),
            section('2', 'out', 'Table',
                    'First line names the columns, every further line is a row.',
                    [rules.HTML(_HELP),
                     rules.Field('entries'),
                     _PreviewRule()]),
        ),
    ]

    @expose('/preview/', methods=('POST',))
    def preview(self):
        """The preview of the table in the form, see `lookup_preview`."""
        return jsonify(lookup_preview(request.form.get('name'), request.form.get('mode'),
                                      request.form.get('entries'), request.form.get('key')))

    def validate_form(self, form):
        """
        Refuse a table that cannot be read: every lookup in it would
        silently fall back to its default.
        """
        if not super().validate_form(form):
            return False
        entries = getattr(form, 'entries', None)
        if entries is None:
            # Not the table form (e.g. the delete form).
            return True
        mode = getattr(form, 'mode', None)
        _columns, _rows, errors = parse_lookup_table(
            entries.data, mode.data if mode is not None else None)
        for message in errors:
            flash(f"Table: {message}", 'danger')
        return not errors

    def rule_import_problems(self, model):
        """A table that cannot be read, see ``validate_form``."""
        problems = super().rule_import_problems(model)
        return problems + [f"Table: {message}"
                           for message in parse_lookup_table(model.entries,
                                                             model.mode)[2]]

    def on_bulk_change(self):
        """An import wrote tables past the form hooks."""
        clear_cache()

    def on_model_change(self, form, model, is_created):
        """
        Host attributes computed with the old table are cached on the
        hosts: drop them, as a rule change does.
        """
        super().on_model_change(form, model, is_created)
        add_changes()
        clear_cache()
        invalidate_host_rule_caches()

    def on_model_delete(self, model):
        """
        Drop the caches, the lookups of the table now give their default.
        """
        add_changes()
        clear_cache()
        invalidate_host_rule_caches()
        return super().on_model_delete(model)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('rule')
