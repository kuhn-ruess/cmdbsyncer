/*
 * Templates by column value: one CMDB template per value of a column,
 * a template with a similar name preselected. Used by the host import
 * preview and by Data Quality, Assign Templates.
 *
 * Markup inside one element with the class "template-value-map":
 *   select.tvm-column     the column
 *   input.tvm-split       checkbox, the column holds comma separated values
 *   input.tvm-map         hidden, receives the choices as JSON {value: template id}
 *   table.tvm-table       gets one row per value
 * The element names the select listing the templates in
 * data-templates-from, and carries the cell values of every column as
 * JSON in data-values, unless a page sets TemplateValueMap.valuesOf.
 */
(function () {
  var choices = {};

  function normName(text) {
    return (text || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  }

  function suggest(value, templates) {
    var key = normName(value);
    if (key.length < 2) { return ''; }
    var best = '', bestDiff = Infinity;
    templates.forEach(function (tpl) {
      var name = normName(tpl.name);
      if (name === key) { best = tpl.id; bestDiff = -1; return; }
      if (name.indexOf(key) !== -1 || key.indexOf(name) !== -1) {
        var diff = Math.abs(name.length - key.length);
        if (diff < bestDiff) { best = tpl.id; bestDiff = diff; }
      }
    });
    return best;
  }

  function cellsOf(group, column) {
    if (window.TemplateValueMap.valuesOf) {
      var cells = window.TemplateValueMap.valuesOf(group, column);
      if (cells) { return cells; }
    }
    var all = JSON.parse(group.getAttribute('data-values') || '{}');
    return all[column] || [];
  }

  function values(group, column) {
    var split = group.querySelector('.tvm-split').checked;
    var seen = {};
    cellsOf(group, column).forEach(function (cell) {
      (split ? String(cell).split(',') : [String(cell)]).forEach(function (part) {
        part = part.trim();
        if (part) { seen[part] = true; }
      });
    });
    return Object.keys(seen).sort();
  }

  function store(group) {
    var column = group.querySelector('.tvm-column').value;
    var map = {};
    if (column) {
      values(group, column).forEach(function (value) {
        if (choices[value]) { map[value] = choices[value]; }
      });
    }
    group.querySelector('.tvm-map').value = JSON.stringify(map);
  }

  function build(group) {
    if (!group) { return; }
    var mapTable = group.querySelector('.tvm-table');
    var body = mapTable.querySelector('tbody');
    body.innerHTML = '';
    var source = document.querySelector(group.getAttribute('data-templates-from'));
    var templates = Array.prototype.filter.call(source ? source.options : [],
      function (opt) { return opt.value; }).map(
      function (opt) { return { id: opt.value, name: opt.textContent.trim() }; });
    var column = group.querySelector('.tvm-column').value;
    var found = column ? values(group, column) : [];
    found.forEach(function (value) {
      if (!(value in choices)) { choices[value] = suggest(value, templates); }
      var row = document.createElement('tr');
      var label = document.createElement('td');
      label.textContent = value;
      var cell = document.createElement('td');
      var choice = document.createElement('select');
      choice.className = 'form-control form-control-sm tvm-choice';
      choice.setAttribute('data-value', value);
      var none = document.createElement('option');
      none.value = '';
      none.textContent = 'No template';
      choice.appendChild(none);
      templates.forEach(function (tpl) {
        var opt = document.createElement('option');
        opt.value = tpl.id;
        opt.textContent = tpl.name;
        choice.appendChild(opt);
      });
      choice.value = choices[value];
      cell.appendChild(choice);
      row.appendChild(label);
      row.appendChild(cell);
      body.appendChild(row);
    });
    mapTable.classList.toggle('d-none', found.length === 0);
    store(group);
  }

  // Delegated: the import preview is loaded into the page later.
  document.addEventListener('change', function (event) {
    var target = event.target;
    var group = target.closest && target.closest('.template-value-map');
    if (!group) { return; }
    if (target.classList.contains('tvm-column') || target.classList.contains('tvm-split')) {
      build(group);
    } else if (target.classList.contains('tvm-choice')) {
      choices[target.getAttribute('data-value')] = target.value;
      store(group);
    }
  });

  // A page rendered again with choices made before (Assign Templates after
  // its preview) starts from them instead of the suggestions.
  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('.template-value-map').forEach(function (group) {
      var stored = JSON.parse(group.querySelector('.tvm-map').value || '{}');
      Object.keys(stored).forEach(function (value) { choices[value] = stored[value]; });
      if (group.querySelector('.tvm-column').value) { build(group); }
    });
  });

  window.TemplateValueMap = { build: build, valuesOf: null };
}());
