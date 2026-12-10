"""
Assets: purchased software, licenses, contracts and hardware, the hosts
they are assigned to, and the compare with the software the inventory
sources find on the hosts.
"""
from datetime import date, timedelta

from flask import flash, redirect, request, url_for
from flask_admin.base import expose
from flask_admin.contrib.mongoengine.filters import FilterEqual, FilterLike
from flask_admin.form import rules
from flask_login import current_user
from markupsafe import Markup, escape
from wtforms import SelectMultipleField

from application.docu_links import docu_links
from application.enterprise import has_feature
from application.helpers.asset_sources import (asset_sources, collect_inventories,
                                               compare_asset, match_patterns)
from application.models.asset import ASSET_TYPES, Asset
from application.models.host import Host
from application.views.default import DefaultModelView
from application.views._form_sections import modern_form, section

EXPIRY_WARNING_DAYS = 30


def _visible_hostnames(names):
    """The hostnames out of ``names`` the current user may reach"""
    # pylint: disable=import-outside-toplevel
    from application.views.host import _scope_hosts_to_user
    return set(_scope_hosts_to_user(Host.objects(hostname__in=list(names)))
               .scalar('hostname'))


def _assigned_hostnames(asset):
    """Hostnames of the assigned hosts the user may reach"""
    names = {host.hostname for host in asset.hosts or [] if host}
    return _visible_hostnames(names)


def _render_usage(_view, _context, model, _name):
    """Assigned hosts against the seats, red when more are assigned"""
    used = len([host for host in model.hosts or [] if host])
    if not model.seats:
        return used
    css = 'badge-danger' if used > model.seats else 'badge-light'
    return Markup(f'<span class="badge {css}">{used} / {model.seats}</span>')


def _render_expires(_view, _context, model, _name):
    """The expiry date, marked when it is past or close"""
    if not model.expires:
        return ''
    today = date.today()
    text = escape(model.expires.isoformat())
    if model.expires < today:
        return Markup(f'<span class="badge badge-danger">{text} expired</span>')
    if model.expires <= today + timedelta(days=EXPIRY_WARNING_DAYS):
        return Markup(f'<span class="badge badge-warning">{text}</span>')
    return text


def _render_name(_view, _context, model, _name):
    url = url_for('.compare_view', id=model.id)
    return Markup(f'{escape(model.name)} <a href="{escape(url)}" class="ml-1" '
                  f'title="Compare with the inventory"><i class="fa fa-balance-scale"></i></a>')


class AssetView(DefaultModelView):
    """Assets with their hosts and the compare with the inventory"""
    docu_link = docu_links['assets']

    column_list = ('name', 'asset_type', 'vendor', 'product', 'version',
                   'usage', 'expires', 'owner')
    column_default_sort = 'name'
    column_filters = (
        FilterLike('name', 'Name'),
        FilterEqual('asset_type', 'Type', options=ASSET_TYPES),
        FilterLike('vendor', 'Vendor'),
        FilterLike('product', 'Product'),
        FilterLike('owner', 'Owner'),
    )
    column_labels = {
        'asset_type': 'Type',
        'usage': 'Hosts / Seats',
        'secret_key': 'License key (Secret Store)',
        'match': 'Software in the inventory',
        'match_sources': 'Inventory sources',
    }
    column_formatters = {
        'name': _render_name,
        'usage': _render_usage,
        'expires': _render_expires,
    }
    column_exclude_list = ('custom_fields',)

    form_overrides = {
        'match_sources': SelectMultipleField,
    }
    form_args = {
        'seats': {'description': 'Number of licenses. Empty: no limit.'},
        'secret_key': {'description': "Key of a Secret Store entry that holds the "
                                      "license key, so it is never stored here."},
        'match': {'description': "Package names the compare looks for, comma "
                                 "separated, * as wildcard, e.g. nessus*, "
                                 "Microsoft Visio*. Upper and lower case do not matter."},
        'match_sources': {'description': 'Empty: every source.'},
        'hosts': {'description': 'Type part of a hostname to find it.'},
    }

    form_rules = [
        rules.HTML(f'<a href="{docu_links["assets"]}" target="_blank" '
                   f'class="badge badge-light" style="margin-bottom: 8px;">'
                   f'<i class="fa fa-info-circle"></i> Documentation</a>'),
        *modern_form(
            section('1', 'main', 'Asset', 'What it is.',
                    [rules.Field('name'), rules.Field('asset_type'),
                     rules.Field('vendor'), rules.Field('product'),
                     rules.Field('version'), rules.Field('seats')]),
            section('2', 'cond', 'Purchase', 'Order, cost, term and who is responsible.',
                    [rules.Field('order_number'), rules.Field('purchase_date'),
                     rules.Field('cost'), rules.Field('expires'),
                     rules.Field('owner'), rules.Field('secret_key'),
                     rules.Field('notes'), rules.Field('custom_fields')]),
            section('3', 'out', 'Hosts', 'Where it is used, and what the '
                    'compare looks for in the inventory.',
                    [rules.Field('hosts'), rules.Field('match'),
                     rules.Field('match_sources')]),
        ),
    ]

    def __init__(self, model, **kwargs):
        # pylint: disable=import-outside-toplevel
        from application.views.host_search import host_search_loader
        self.form_ajax_refs = {'hosts': host_search_loader('hosts')}
        super().__init__(model, **kwargs)

    def is_accessible(self):
        """An enterprise feature: the license unlocks it, the role grants it"""
        return has_feature('assets') and current_user.is_authenticated \
            and current_user.has_right('asset')

    def _sources_choices(self, form):
        form.match_sources.choices = asset_sources()

    def create_form(self, obj=None):
        form = super().create_form(obj)
        self._sources_choices(form)
        return form

    def edit_form(self, obj=None):
        form = super().edit_form(obj)
        self._sources_choices(form)
        return form

    def on_model_change(self, form, model, is_created):
        """A user limited to accounts or templates keeps the hosts they can't see"""
        # pylint: disable=import-outside-toplevel
        from application.helpers.secret_access import host_in_scope, is_scoped
        if not is_scoped(current_user) or is_created:
            return
        stored = Asset.objects(pk=model.pk).first()
        hidden = [host for host in (stored.hosts if stored else []) or []
                  if host and not host_in_scope(current_user, host)]
        model.hosts = [host for host in model.hosts or []
                       if host and host_in_scope(current_user, host)] + hidden

    @expose('/compare/')
    def compare_view(self):
        """The assigned hosts against the hosts the inventory finds the software on"""
        asset = Asset.objects(id=request.args.get('id')).first()
        if not asset:
            flash('Asset not found.', 'error')
            return redirect(url_for('.index_view'))
        patterns = match_patterns(asset.match)
        result = None
        if patterns:
            inventories = collect_inventories(asset.match_sources)
            visible = _visible_hostnames(inventories)
            result = compare_asset(
                _assigned_hostnames(asset), patterns,
                {name: packages for name, packages in inventories.items()
                 if name in visible})
        titles = dict(asset_sources())
        return self.render('admin/asset_compare.html', asset=asset, result=result,
                           sources=[titles.get(key, key) for key in asset.match_sources]
                           or list(titles.values()),
                           docu_link=docu_links['assets'])

    @expose('/assign/', methods=['POST'])
    def assign_view(self):
        """Assign the ticked hosts the compare found the software on"""
        asset = Asset.objects(id=request.form.get('id')).first()
        if not asset:
            flash('Asset not found.', 'error')
            return redirect(url_for('.index_view'))
        names = _visible_hostnames(request.form.getlist('hostnames'))
        known = {host.pk for host in asset.hosts or [] if host}
        new = [host for host in Host.objects(hostname__in=list(names),
                                             deleted_at__exists=False,
                                             object_type__ne='template')
               if host.pk not in known]
        if new:
            asset.hosts = list(asset.hosts or []) + new
            asset.save()
        flash(f'{len(new)} host(s) assigned to {asset.name}.', 'success')
        return redirect(url_for('.compare_view', id=asset.id))
