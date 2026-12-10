"""
Host relations in the host views: the detail grid, the count in the list
and the choice of a relation target in the form, each limited to the
hosts the current user may reach.
"""
from flask import url_for
from flask_login import current_user
from markupsafe import Markup, escape
from wtforms.validators import ValidationError

from application.helpers.secret_access import host_in_scope, is_scoped
from application.models.host_cleanup import relation_target


def _visible_relations(model):
    """
    The relations of a host as the current user may see them: outgoing
    ``(type, target)`` and inbound ``(type, source)`` pairs, related hosts
    outside the user's scope left out.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    from application.views.host import _scope_hosts_to_user
    outgoing = []
    for rel in model.relations or []:
        target = relation_target(rel)
        if target and host_in_scope(current_user, target):
            outgoing.append((rel, target))
    inbound = []
    pk = getattr(model, 'pk', None)
    if pk is not None:
        sources = _scope_hosts_to_user(Host.objects(
            __raw__={'relations.target_host': pk})).only(
                'hostname', 'relations', 'deleted_at')
        for src in sources:
            for rel in src.relations or []:
                target = relation_target(rel)
                if target and target.pk == pk:
                    inbound.append((rel.type, src))
    return outgoing, inbound


def _related_host_link(host):
    """Link to a related host, marked when it is archived."""
    href = url_for('host.details_view', id=str(host.pk))
    html = f'<a href="{escape(href)}">{escape(host.hostname)}</a>'
    if getattr(host, 'deleted_at', None):
        html += ' <span class="badge badge-secondary">archived</span>'
    return html


def _render_relations(_view, _context, model, _name):
    """
    Detail-view rendering for `Host.relations`. Lists outgoing edges as
    a small key/value grid, then appends inbound edges grouped by type
    so the Impact Chain (incoming `depends_on`) is visible at a glance.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import RELATION_TYPES, RELATION_INVERSE_LABEL
    type_label = dict(RELATION_TYPES)
    outgoing, inbound = _visible_relations(model)

    rows = [
        f'<tr><td><span class="badge badge-secondary">'
        f'{escape(type_label.get(rel.type, rel.type))}</span></td>'
        f'<td>{_related_host_link(target)}</td>'
        f'<td><small class="text-muted">{escape(rel.source or "")}</small></td>'
        f'</tr>'
        for rel, target in outgoing
    ]
    inbound_rows = [
        f'<tr><td><span class="badge badge-info">'
        f'{escape(RELATION_INVERSE_LABEL.get(rtype, rtype))}</span></td>'
        f'<td>{_related_host_link(src)}</td><td></td></tr>'
        for rtype, src in sorted(inbound, key=lambda pair: pair[0])
    ]

    if not rows and not inbound_rows:
        return Markup('<span class="text-muted">No relations</span>')

    html = ['<table class="table table-sm table-borderless mb-0">'
            '<thead><tr><th style="width:160px">Type</th>'
            '<th>Host</th><th>Source</th></tr></thead><tbody>']
    if rows:
        html.append('<tr><td colspan="3" class="bg-light"><strong>'
                    'Outgoing</strong></td></tr>')
        html.extend(rows)
    if inbound_rows:
        html.append('<tr><td colspan="3" class="bg-light"><strong>'
                    'Inbound (Impact Chain)</strong></td></tr>')
        html.extend(inbound_rows)
    html.append('</tbody></table>')
    return Markup(''.join(html))


def _render_relations_preview(_view, _context, model, _name):
    """List view: the number of outgoing and inbound edges the user may see."""
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    from application.views.host import _scope_hosts_to_user
    out = len(model.relations or [])
    if is_scoped(current_user):
        out = sum(1 for rel in model.relations or []
                  if (target := relation_target(rel))
                  and host_in_scope(current_user, target))
    inbound = 0
    pk = getattr(model, 'pk', None)
    if pk is not None:
        inbound = _scope_hosts_to_user(
            Host.objects(__raw__={'relations.target_host': pk})).count()
    if not out and not inbound:
        return Markup('<span class="text-muted">—</span>')
    return Markup(
        f'<span title="outgoing">→ {out}</span>'
        f' <span title="inbound" class="text-muted">← {inbound}</span>'
    )


def relations_form_config():
    """
    form_subdocuments entry for ``relations``: the target is a search, not
    a list of every host. The same item config sits under '' (the form
    looks a list item up by the inner field name) and None (Flask-Admin's
    AJAX setup looks it up there).
    """
    # pylint: disable=import-outside-toplevel
    # Imported here: the unit tests run without Flask-Admin
    from flask_admin.contrib.mongoengine import EmbeddedForm
    from flask_admin.contrib.mongoengine.ajax import QueryAjaxModelLoader

    class RelationTargetLoader(QueryAjaxModelLoader):
        """
        The search for a relation target in the host form: active hosts and
        objects the user may reach, no templates, found by part of the name.
        """

        def __init__(self, name):
            # pylint: disable=import-outside-toplevel
            from application.models.host import Host
            super().__init__(name, Host, fields=['hostname'])
            # The parent never calls the base constructor that sets these
            self.name = name
            self.options = {}

        def format(self, model):
            if not model:
                return None
            label = model.hostname
            if getattr(model, 'deleted_at', None):
                label += ' (archived)'
            return (str(model.pk), label)

        def get_list(self, query, offset=0, limit=20):
            # pylint: disable=import-outside-toplevel
            from application.models.host import Host
            from application.views.host import _scope_hosts_to_user
            hosts = _scope_hosts_to_user(Host.objects(
                deleted_at__exists=False, object_type__ne='template'))
            if query:
                hosts = hosts.filter(hostname__icontains=query)
            return list(hosts.order_by('hostname').skip(offset).limit(limit))

    item = EmbeddedForm(form_ajax_refs={'target_host': RelationTargetLoader(
        'relations-target_host')})
    return {'form_subdocuments': {'': item, None: item}}


def check_relation_targets(model):
    """
    Refuse relations the form must not make: to the host itself, to a
    template, or a new one to a host out of the user's scope. Relations
    the host had before the edit stay as they are.
    """
    before = set()
    if model.pk:
        stored = type(model)._get_collection().find_one(  # pylint: disable=protected-access
            {'_id': model.pk}, {'relations.target_host': 1}) or {}
        before = {rel.get('target_host') for rel in stored.get('relations') or []}
    for rel in model.relations or []:
        target = relation_target(rel)
        if not target:
            continue
        if model.pk and target.pk == model.pk:
            raise ValidationError('A host can not have a relation to itself')
        if target.object_type == 'template':
            raise ValidationError(f'{target.hostname} is a template, '
                                  'a relation needs a host or object')
        if target.pk not in before and not host_in_scope(current_user, target):
            raise ValidationError(f'{target.hostname} is not one of your hosts')
