"""
Host Model View

Helpers (form widgets, Mongo filters) live in sibling modules:
  - `host_widgets`  — WTForms widgets/fields (StaticLabelField, ...)
  - `host_filters`  — BaseMongoEngineFilter subclasses (FilterHostnameRegex, ...)
"""
# pylint: disable=too-many-lines,duplicate-code
from datetime import datetime
from contextlib import nullcontext
import csv
import io
import json
from functools import partial
from urllib.parse import urlsplit
from flask_login import current_user
from flask import (abort, flash, jsonify, request, redirect, url_for, render_template,
                   Response)
from flask_admin.model.template import EndpointLinkRowAction, LinkRowAction
from flask_admin.form import rules
from flask_admin.actions import action
from flask_admin.base import expose
from flask_wtf.csrf import generate_csrf
from wtforms import HiddenField, StringField, BooleanField, SelectField
from wtforms.validators import Optional
from markupsafe import Markup, escape
from bson import ObjectId
from mongoengine.errors import DoesNotExist

# pylint: disable=import-error
from application.plugins.checkmk.models import CheckmkFolderPool
from application.models.project import Project
from application.plugins.checkmk import (
    get_host_debug_data as cmk_host_debug,
    get_rule_preview as cmk_rule_preview,
)
from application.plugins.checkmk.cmk_rules import get_preview_providers
from application.plugins.checkmk.sitepool import release_host_site
from application.plugins.netbox import get_device_debug_data as netbox_host_debug
from application.plugins.netbox import get_object_debug_data as netbox_object_debug
from application.plugins.ansible import get_ansible_debug_data as ansible_host_debug
from application.plugins.ansible.models import AnsibleProject
from application.plugins.idoit import get_idoit_debug_data as idoit_host_debug
from application.plugins.servicenow import get_servicenow_debug_data as servicenow_host_debug
from application.plugins.vmware import get_vmware_debug_data as vmware_host_debug
from application.plugins.jira_cloud import get_jira_cloud_debug_data as jira_cloud_host_debug
from application.plugins.eda import get_eda_debug_data as eda_host_debug
from application import app, logger
from application.views.host_inventory_grid import _render_inventory_grid
from application.models.account import Account
from application.helpers.timezone import format_local
from application.docu_links import docu_links
from application.helpers.get_account import mask_account_secrets
from application.helpers.shadow_data import shadow_view, shadow_diff
from application.helpers.sates import add_changes
from application.helpers.label_history import label_history_enabled
from application.helpers.host_import_file import (
    ROW_TEMPLATE_KEY, is_yaml_filename, key_value_rows, looks_like_yaml, rows_columns,
    set_column_templates, split_secrets, store_row_secrets,
    suggested_secret_columns, yaml_rows,
)
from application.views.host_secrets import render_host_secrets
from application.helpers.secret_access import (
    can_manage as can_manage_secrets, host_in_scope, is_scoped,
)
from application.views.default import DefaultModelView, row_action_target
from application.views.host_widgets import (
    StaticLabelField,
    StaticTemplateLabelField,
    StaticLogField,
)
from application.views.host_filters import (
    FilterAccountRegex,
    FilterHostnameRegex,
    FilterLifecycleState,
    FilterObjectType,
    FilterPoolFolder,
    FilterSitePool,
    FilterStale,
    FilterShadowData,
    FilterCmdbTemplate,
    negated,
    FilterHasCmdbTemplate,
    FilterAccountNot,
    FilterProject,
    FilterNoAutodelete,
    FilterLabelMissing,
    FilterLabelKeyAndValue,
    FilterInventoryKeyAndValue,
    FilterCheckmkAttributeKeyAndValue,
    HostnameAndLabelSearchMixin,
)
from application.views.host_renderers import (
    format_cache,
    format_inventory,
    format_labels,
    format_log,
    get_rule_json,
    _render_cmdb_fields,
    _render_cmdb_fields_preview,
    _render_cmdb_template,
    _render_cmdb_template_preview,
    _render_template_conditions,
    _render_datetime,
    _render_hostname_with_location,
    _render_labels,
    _render_labels_with_origin,
    _render_shadow_labels,
    _render_lifecycle_state,
    _render_log_grid,
    _render_object_type_icon,
)
from application.views.host_relations import (
    _render_relations,
    _render_relations_preview,
    check_relation_targets,
    relations_form_config,
)
from application.views.saved_search import SavedSearchRoutesMixin
from application.models.host import (
    Host, CmdbField, LIFECYCLE_STATES,
    CMDB_SOURCE_ACCOUNT_ID, CMDB_SOURCE_ACCOUNT_NAME,
    get_cmdb_model_fields,
)
from application.models.host_change_log import log_push
from application.models.host_templates import (
    assignable_templates,
    scope_hosts_to_templates,
    has_conditions,
)
from application.models.host_label_event import HostLabelEvent
from application.models.config import Config
# pylint: enable=import-error

div_open = rules.HTML('<div class="form-check form-check-inline">')
div_close = rules.HTML("</div>")


def _scope_hosts_to_user(queryset):
    """
    Restrict a Host queryset to the current user's account and template
    scope.

    When the logged-in user has ``restrict_to_accounts`` set, the Host and
    Objects lists only show hosts bound to one of those accounts; with
    ``restrict_to_templates`` set they only show hosts carrying one of
    those CMDB templates. Both are the same rules the REST API enforces
    and a user carrying both must satisfy each of them. Unrestricted users
    (and unauthenticated contexts) get the queryset unchanged.
    """
    scope = current_user.account_scope() if current_user.is_authenticated else None
    if scope is not None:
        queryset = queryset.filter(source_account_name__in=list(scope))
    return scope_hosts_to_templates(queryset, _allowed_template_names())


def _host_in_user_scope(host_id):
    """The host with this id, None when missing or out of the user's scope."""
    return _scope_hosts_to_user(Host.objects(id=host_id)).first() if host_id else None


def _allowed_template_names():
    """
    CMDB template names the current user is limited to, or ``None`` when
    they may see and assign every template.
    """
    return current_user.template_scope() if current_user.is_authenticated else None


def _template_field_queryset():
    """Queryset backing the host form's CMDB template picker."""
    return assignable_templates(_allowed_template_names())


def _allowed_account_names():
    """
    Account names the current user may assign to hosts. Restricted users
    (``restrict_to_accounts`` set) can only pick from their own accounts —
    the same scope that governs which hosts they can see.
    """
    scope = current_user.account_scope() if current_user.is_authenticated else None
    names = [a.name for a in Account.objects(enabled=True).order_by('name')]
    if scope is not None:
        names = [n for n in names if n in scope]
    return names


class HostAccountSelectField(SelectField):  # pylint: disable=too-few-public-methods
    """Single-select account picker for the host form. Ships an empty choice
    list so the form scaffolds; create_form/edit_form fill the real,
    per-user-scoped choices before the field is rendered or validated."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('choices', [])
        super().__init__(*args, **kwargs)


def _account_field_choices(current=None):
    """
    (value, label) choices for the host form's account dropdown: the user's
    allowed accounts, plus the host's current account when editing (so an
    existing value round-trips and passes SelectField validation even if it
    is out of the normal list, e.g. a native CMDB host).
    """
    choices = [(n, n) for n in _allowed_account_names()]
    known = {c[0] for c in choices}
    # Let an operator hand a host over to the CMDB: picking this in the
    # form sets the CMDB source sentinel, which locks the host from
    # imports and makes it manageable only in the GUI.
    if CMDB_SOURCE_ACCOUNT_NAME not in known:
        choices.insert(0, (CMDB_SOURCE_ACCOUNT_NAME, 'cmdb (CMDB managed)'))
        known.add(CMDB_SOURCE_ACCOUNT_NAME)
    if current and current not in known:
        choices.insert(0, (current, current))
    return choices


def _preview_error(message, return_to):
    """
    Report a failed import preview. The preview is fetched into a modal, so
    there the message comes back as a small fragment for the modal; a
    redirect would load the whole host list page into the dialog. A plain
    form post gets the usual flash and redirect.
    """
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return render_template('admin/host_import_error.html', message=message)
    flash(message, 'error')
    return redirect(return_to)


def _import_account_choices():
    """
    (value, label) choices for the account of a manual import (Add
    hosts): the accounts the user may assign. A user limited to
    accounts must pick one of theirs; everybody else may also keep the
    CMDB sentinel, which is the default.
    """
    choices = [(name, name) for name in _allowed_account_names()]
    scope = current_user.account_scope() if current_user.is_authenticated else None
    if scope is None:
        choices.insert(0, (CMDB_SOURCE_ACCOUNT_NAME, 'cmdb (CMDB managed)'))
    return choices


def _import_account(name):
    """
    ``(name, id)`` of the account a manual import assigns, or None when the
    user may not assign ``name`` (a forged form value included).
    """
    if name not in {value for value, _label in _import_account_choices()}:
        return None
    if name == CMDB_SOURCE_ACCOUNT_NAME:
        return CMDB_SOURCE_ACCOUNT_NAME, CMDB_SOURCE_ACCOUNT_ID
    account = Account.objects(name=name).first()
    return (name, str(account.id)) if account else None


# Rows up to this count are shown as an editable table in the import
# preview; a bigger import is previewed read only (first rows only).
EDITABLE_PREVIEW_ROWS = 500


# Fields that only make sense when the syncer is in CMDB mode. Stripped
# from list/detail/filter/form when CMDB_MODE is off so the syncer-only
# install gets a clean, minimal Host UI.
_CMDB_ONLY_FIELDS = ('lifecycle_state', 'relations', 'is_stale', 'stale_since')


def _strip_cmdb_form_rules(rule_list, drop_fields):
    """
    Walk a flask_admin form_rules tree and drop every `rules.Field`
    entry whose name is in `drop_fields`. Containers (FieldSet,
    NestedRule) are recursed into; empty containers are removed.
    """
    out = []
    for entry in rule_list:
        if isinstance(entry, rules.Field):
            if entry.field_name in drop_fields:
                continue
            out.append(entry)
            continue
        sub = getattr(entry, 'rules', None)
        if sub is None:
            out.append(entry)
            continue
        kept = _strip_cmdb_form_rules(sub, drop_fields)
        if not kept:
            continue
        entry.rules = kept
        out.append(entry)
    return out


def _labels_from_cmdb_form(rows):
    """
    Build the label dict out of the submitted cmdb_fields rows.

    A row only becomes a label when it carries both a name and a value.
    Emptying either one is how an operator deletes a label in the edit
    form, so a blanked row has to disappear instead of being stored as
    a label with an empty value. Configured CMDB model fields are
    rendered value-less on purpose — they are placeholders, not labels.
    Booleans are kept, only '' / None count as empty.
    """
    labels = {}
    for row in rows or []:
        key = (row.get('field_name') or '').strip()
        value = row.get('field_value')
        if isinstance(value, str):
            value = value.strip()
        if not key or value is None or value == '':
            continue
        labels[key] = value
    return labels


def _cmdb_field(key, value):
    """Build a single CmdbField row for the edit form."""
    field = CmdbField()
    field.field_name = key
    field.field_value = '' if value is None else str(value)
    return field


def _rebuild_cmdb_fields(model):
    """
    Rebuild `model.cmdb_fields` from what was actually stored: the
    labels the host now has, plus the configured CMDB model fields,
    which stay as value-less placeholders so they keep showing up in
    the form.

    Rebuilding (instead of appending to the rows the form populated) is
    what makes a deletion stick — a row the operator emptied is neither
    a label nor a configured field, so it disappears here too and can
    not come back as an empty label on the next save. Sorted
    alphabetically to match the order the edit view renders.
    """
    labels = model.labels or {}
    configured = get_cmdb_model_fields(model.object_type)
    model.cmdb_fields = [
        _cmdb_field(key, labels.get(key))
        for key in sorted(set(labels) | set(configured), key=str.lower)
    ]


# Per debug-mode permission role, checked before running the mode's
# debug function. Module-level so it stays a single source of truth.
DEBUG_MODE_ROLES = {
    'checkmk_host': 'checkmk',
    'netbox_device': 'netbox',
    'netbox_object': 'netbox',
    'ansible_host': 'ansible',
    'idoit_host': 'idoit',
    'servicenow_host': 'servicenow',
    'vmware_host': 'vmware',
    'jira_cloud_host': 'jira',
    'eda_host': 'ansible',
}


def _normalize_rule_log(data):
    """
    Bring one rule group's debug payload into the shape the page works
    with: `{'rules': [...], 'outcomes': {...}}`. A rule engine reports
    that already, but error paths (and custom plugins) may still hand
    over a plain list of rule lines.
    """
    if isinstance(data, dict):
        return {
            **data,
            'rules': data.get('rules') or [],
            'outcomes': data.get('outcomes') or {},
        }
    return {'rules': data or [], 'outcomes': {}}


def _run_debug(hostname, mode, ansible_project):
    """
    Evaluate the rules of debug `mode` for `hostname`.

    Returns the plugin's (attributes, actions, debug_log).
    """
    debug_funcs = {
        'checkmk_host': cmk_host_debug,
        'netbox_device': netbox_host_debug,
        'netbox_object': netbox_object_debug,
        'ansible_host': ansible_host_debug,
        'idoit_host': idoit_host_debug,
        'servicenow_host': servicenow_host_debug,
        'vmware_host': vmware_host_debug,
        'jira_cloud_host': jira_cloud_host_debug,
        'eda_host': eda_host_debug,
    }

    # The debug run renders every matching rule's outcome and shows the
    # result on the page. A rule outcome may contain the
    # {{ACCOUNT:<name>:password}} macro, so mask account secrets for the
    # whole run. Otherwise a plugin role alone would be enough to read
    # any account's password here.
    with mask_account_secrets() as masking:
        if mode == 'ansible_host':
            # Ansible rules live inside projects; let the caller pick which
            # project's rules to evaluate (defaults to the Default project).
            result = ansible_host_debug(hostname, ansible_project)
        else:
            result = debug_funcs[mode](hostname)
    if masking.used:
        # The debug run stores its outcomes in the host cache, where the
        # exports read them from (e.g. the Ansible inventory). With the
        # placeholder in them, the next export would send it instead of
        # the secret, so the host has to compute them again.
        Host.objects(hostname=hostname).update(set__cache={})
    return result


def get_debug(hostname, mode, ansible_project=None):
    """
    Get Output for Host Debug Page
    """

    # Check permissions based on debug mode
    required_role = DEBUG_MODE_ROLES.get(mode)
    if required_role and not current_user.has_right(required_role):
        return {'Error': f"You need the '{required_role}' role to access {mode} debug mode"}, {}

    try:
        Host.objects.get(hostname=hostname)

        output = {}
        output_rules = {}

        attributes, actions, debug_log = _run_debug(hostname, mode, ansible_project)

        for type_name, data in debug_log.items():
            output_rules[type_name] = _normalize_rule_log(data)

        if attributes:
            output["Full Attribute List"] = attributes['all']
            if attributes.get('filtered'):
                output["Filtered"] = attributes['filtered']
            output["Outcomes"] =  actions
            additional_attributes = {}
            additional_attributes =  actions.get('custom_attributes', {})

            for additional_attr in actions.get('attributes',[]):
                if attr_value := attributes['all'].get(additional_attr):
                    additional_attributes[additional_attr] = attr_value
            if additional_attributes:
                output["Custom Attributes"] = additional_attributes
        else:
            output["Info: Host disabled by Filter"] = None
        return output, output_rules
    except DoesNotExist:
        return {'Error': "Host not found in Database"}, {}


def render_debug_page(view, object_label='Host'):  # pylint: disable=too-many-locals,too-many-branches
    """
    The debug page of a host or CMDB object: its attributes, the rules
    matching it and their outcomes for the chosen target system. Shared by
    the host and the object list, ``object_label`` names what is debugged.
    """
    host = None
    if obj_id := request.args.get('obj_id'):
        host = _host_in_user_scope(obj_id)
        hostname = host.hostname if host else ''
    else:
        hostname = request.args.get('hostname', '').strip()
        if hostname:
            host = _scope_hosts_to_user(Host.objects(hostname=hostname)).first()
            # The debug below goes by the name: keep it from a foreign host
            if not host and is_scoped(current_user):
                hostname = ''
    mode = request.args.get('mode', 'checkmk_host')
    ansible_project = request.args.get('ansible_project', '').strip()

    has_shadow = bool(host and host.shadow_labels)
    data_source = _debug_data_source(has_shadow)
    output, output_rules, live = {}, {}, None

    if hostname:
        output, output_rules, live = _debug_for_data_source(
            hostname, mode, ansible_project, data_source)

    # Project picker for the Ansible mode — rules now live inside
    # projects, so the debug page must say which one it evaluated.
    # Built for every mode: the page shows it when the target switches.
    ansible_projects = []
    if current_user.has_right('ansible'):
        ansible_projects = [
            p.name for p in AnsibleProject.objects().order_by('sort_field', 'name')
        ]

    base_urls = _rule_base_urls(mode)
    new_rules = _link_rules(output_rules, base_urls)
    folder_options = _folder_options(mode, output)
    compare = _compare_context(live, output, new_rules, base_urls, mode)

    if "Error" in output:
        output = f"Error: {output['Error']}"

    # Optional rule preview: when an admin picks a rule from any
    # registered Checkmk rule-type, render its outcomes against
    # this host's attributes so the debug page shows what the
    # corresponding export would emit for this host. The dropdown
    # value is encoded as ``"<rule_type>:<id>"`` so a single
    # selector can offer rules from every registered provider.
    rule_preview = rule_preview_error = live_preview = None
    rule_preview_groups = []
    preview_rule_id = request.args.get('preview_rule_id', '').strip()
    # The picker is built for every mode, the page shows it for Checkmk
    if current_user.has_right('checkmk'):
        for rule_type, provider in get_preview_providers().items():
            entries = list(
                provider['model'].objects().only('id', 'name').order_by('name')
            )
            rule_preview_groups.append({
                'type': rule_type,
                'label': provider['label'],
                'entries': entries,
            })
    if mode == 'checkmk_host' and current_user.has_right('checkmk'):
        if preview_rule_id and hostname and ':' in preview_rule_id:
            rule_preview, rule_preview_error = _rule_preview(
                hostname, preview_rule_id, new_rules, data_source != 'live')
            if compare['live']:
                live_preview = _rule_preview(
                    hostname, preview_rule_id, compare['live']['rules'], False)

    return view.render('debug_host.html', hostname=hostname, output=output,
                       object_label=object_label,
                       host=host,
                       folder_options=folder_options,
                       cmdb_mode=app.config.get('CMDB_MODE', False),
                       rules=new_rules, mode=mode,
                       rule_preview=rule_preview,
                       rule_preview_error=rule_preview_error,
                       rule_preview_groups=rule_preview_groups,
                       preview_rule_id=preview_rule_id,
                       live_preview=live_preview,
                       ansible_projects=ansible_projects,
                       ansible_project=ansible_project,
                       has_shadow=has_shadow,
                       data_source=data_source,
                       **compare)


def _rule_preview(hostname, preview_rule_id, rule_groups, shadow):
    """
    Render the outcomes of the picked rule against the host, built from
    its shadow labels if `shadow` is set. Returns (preview, error).
    """
    preview_type, _, raw_id = preview_rule_id.partition(':')
    with shadow_view() if shadow else nullcontext():
        preview, error = cmk_rule_preview(hostname, preview_type, raw_id)
    # The preview itself only renders the outcome — it does not know
    # whether the rule's conditions match this host. Reuse the per-rule
    # hit info already computed for the Rules section so the preview can
    # show a "won't match" warning when relevant.
    if preview:
        preview['match'] = _find_rule_match(rule_groups, raw_id)
    return preview, error


def _rule_base_urls(mode):
    """
    The start of the edit link of a rule, per rule group of the debug
    run of ``mode``, the id goes behind it.

    Map each rule-group key (as set by the mode-specific debug
    function) to the Flask-Admin model endpoint. Flask-Admin's
    default endpoint is `model.__name__.lower()` since none of our
    add_view() calls override it. Shared across all modes first,
    then the per-mode specifics win.
    """
    bp = app.config['BASE_PREFIX']
    base_urls = {'CustomAttributes': f"{bp}admin/customattributerule/edit/?id="}
    per_mode = {
        'checkmk_host': {
            'filter':      'checkmkfilterrule',
            'rewrite':     'checkmkrewriteattributerule',
            'actions':     'checkmkrule',
            'Setup Rules': 'checkmkrulemngmt',
            'Service Label Rules': 'checkmkservicelabelrule',
        },
        'netbox_device': {
            'rewrite':            'netboxrewriteattributerule',
            'actions':            'netboxcustomattributes',
            'VM Attributes':      'netboxvirtualmachineattributes',
            'Cluster Attributes': 'netboxclusterattributes',
        },
        'netbox_object': {
            'rewrite':            'netboxrewriteattributerule',
            'IP Addresses':       'netboxipamipaddressattributes',
            'Prefixes':           'netboxipamprefixattributes',
            'Interfaces':         'netboxdciminterfaceattributes',
            'Virtual Interfaces': 'netboxvirtualizationinterfaceattributes',
            'Contacts':           'netboxcontactattributes',
            'Dataflow':           'netboxdataflowattributes',
        },
        'ansible_host': {
            'filter':  'ansiblefilterrule',
            'rewrite': 'ansiblerewriteattributesrule',
            'actions': 'ansiblecustomvariablesrule',
        },
        'idoit_host': {
            'rewrite': 'idoitrewriteattributerule',
            'actions': 'idoitcustomattributes',
        },
        'servicenow_host': {
            'rewrite': 'servicenowrewriteattributerule',
            'actions': 'servicenowcustomattributes',
        },
        'vmware_host': {
            'rewrite': 'vmwarerewriteattributes',
            'actions': 'vmwarecustomattributes',
        },
        'jira_cloud_host': {
            'filter':  'jiracloudfilterrule',
            'rewrite': 'jiracloudrewriteattributerule',
            'actions': 'jiraexportrule',
        },
        'eda_host': {
            'actions': 'edaeventrule',
        },
    }.get(mode, {})
    for group, endpoint in per_mode.items():
        base_urls[group] = f"{bp}admin/{endpoint}/edit/?id="
    return base_urls


def _link_rules(output_rules, base_urls):
    """
    The rule groups of a debug run, every rule with the link to its edit
    page (or an empty `rule_url` where there is none).
    """
    new_rules = {}
    for rule_group, rule_data in output_rules.items():
        group = new_rules.setdefault(rule_group, {**rule_data, 'rules': []})
        # "Setup Rules per Template: <name>" links like "Setup Rules"
        url_group = rule_group.partition(' per Template')[0]
        for rule in rule_data['rules']:
            rule_id = rule.get('id')
            if url_group in base_urls and rule_id:
                rule['rule_url'] = f"{base_urls[url_group]}{rule_id}"
            else:
                rule['rule_url'] = ''
            group['rules'].append(rule)
    return new_rules


def _folder_options(mode, output):
    """
    Folder options (contact groups, title, tags) are packed into the
    move_folder/create_folder outcome as a Python dict after a '|'. Show
    the resolved per-folder attributes on the debug page — or a clear
    error when the dict is malformed (what the export skips silently).
    """
    if mode == 'checkmk_host' and isinstance(output, dict):
        return _checkmk_folder_options_debug(output.get("Outcomes"))
    return None


def _compare_context(live, output, shadow_rules, base_urls, mode):
    """
    Template variables of the compare mode: the live evaluation, shown
    next to the shadow one, and what differs between both. Both None
    outside the compare mode.
    """
    if live is None:
        return {'live': None, 'shadow_compare': None}
    live_output, live_rules = live
    live_rules = _link_rules(live_rules, base_urls)
    shadow_compare = _shadow_compare(live_output, output, live_rules, shadow_rules)
    folder_options = _folder_options(mode, live_output)
    if 'Error' in live_output:
        live_output = f"Error: {live_output['Error']}"
    return {
        'live': {'output': live_output, 'rules': live_rules,
                 'folder_options': folder_options},
        'shadow_compare': shadow_compare,
    }


def _debug_data_source(has_shadow):
    """
    Which labels the debug page evaluates. A host with labels from a
    shadow source can be evaluated with those instead (shadow), or with
    both side by side (compare).
    """
    data_source = request.args.get('data', 'live')
    if not has_shadow or data_source not in ('shadow', 'compare'):
        return 'live'
    return data_source


def _debug_for_data_source(hostname, mode, ansible_project, data_source):
    """
    The debug result of the host built from its live labels, from its
    shadow labels, or from the shadow labels compared with the live ones.

    Returns (output, output_rules, live): `live` is the (output, rules)
    pair of the live labels, only set for `compare`.
    """
    live = None
    if data_source == 'compare':
        live_output, live_rules = get_debug(hostname, mode, ansible_project=ansible_project)
        live = (live_output, live_rules)
    with shadow_view() if data_source != 'live' else nullcontext():
        output, output_rules = get_debug(hostname, mode, ansible_project=ansible_project)
    return output, output_rules, live


def _shadow_compare(live_output, shadow_output, live_rules, shadow_rules):
    """
    What the shadow labels change in the debug result of a host: per
    section of the debug output the keys with a different value, and per
    rule group the rules that match on one side only or produce another
    outcome. Returns None when one side could not be computed.
    """
    if 'Error' in live_output or 'Error' in shadow_output:
        return None
    disabled = 'Info: Host disabled by Filter'
    result = []
    if (disabled in live_output) != (disabled in shadow_output):
        result.append({'section': 'Host disabled by Filter',
                       'rows': [('disabled', disabled in live_output,
                                 disabled in shadow_output)]})
    for section in ('Outcomes', 'Filtered', 'Custom Attributes'):
        if section in live_output or section in shadow_output:
            result.append({'section': section,
                           'rows': shadow_diff(live_output.get(section),
                                               shadow_output.get(section))})
    for group in sorted(set(live_rules) | set(shadow_rules)):
        result.append({'section': f"Rules: {group}",
                       'rows': shadow_diff(_rule_results(live_rules.get(group)),
                                           _rule_results(shadow_rules.get(group)))})
    result.append({'section': 'Full Attribute List',
                   'rows': shadow_diff(live_output.get('Full Attribute List'),
                                       shadow_output.get('Full Attribute List'))})
    return result


def _rule_results(group):
    """
    The matching rules of one rule group as {rule name: outcome}, the
    shape the compare table diffs. A rule that matches without changing
    the outcome counts as "match". Rules sharing a name get their id
    added, or one would hide the other.
    """
    group_rules = (group or {}).get('rules', [])
    names = [rule['name'] for rule in group_rules]
    return {
        rule['name'] if names.count(rule['name']) == 1
        else f"{rule['name']} ({rule.get('id')})": rule.get('outcome') or 'match'
        for rule in group_rules if rule.get('hit')
    }


def _checkmk_folder_options_debug(actions):
    """
    Build the Checkmk debug page's folder view: one row per folder level with
    the attributes set on it, so a nested path shows *where* each attribute
    lands instead of a flat ``{path: attrs}`` dump.

    Returns ``{'tree': [...], 'error': msg|None, 'source': str, 'kind': str,
    'target': str}``, or ``None`` when the host has no folder options at all.
    """
    if not isinstance(actions, dict):
        return None
    # pylint: disable-next=import-outside-toplevel
    from application.plugins.checkmk.rules import folder_options_tree
    source = actions.get('extra_folder_options')
    kind = 'move'
    if not source:
        source = actions.get('create_folder_extra_folder_options')
        kind = 'create'
    tree = folder_options_tree(source)
    error = next((f"{e['path']}: {e['error']}" for e in tree if e['error']), None)
    if not error and not any(e['attributes'] for e in tree):
        return None
    return {
        'tree': tree,
        'error': error,
        'source': source,
        'kind': kind,
        'target': actions.get('move_folder') if kind == 'move'
                  else actions.get('create_folder'),
    }


def _find_rule_match(rules_by_group, raw_id):
    """
    Look up a rule's hit/no-match info from the per-group rules dict
    that the debug page already builds. Returns a small dict with
    `hit`, `no_match_reason` and `condition_type`, or None if the rule
    is not present (e.g. a rule type that doesn't appear in this host's
    debug output). A rule evaluated per template is in one group per
    template; it counts as a hit when one of them is.
    """
    rows = [rule_row for group in rules_by_group.values()
            for rule_row in group['rules'] if str(rule_row.get('id')) == raw_id]
    if not rows:
        return None
    rule_row = next((row for row in rows if row.get('hit')), rows[0])
    return {
        'hit': bool(rule_row.get('hit')),
        'no_match_reason': rule_row.get('no_match_reason'),
        'condition_type': rule_row.get('condition_type'),
    }


def _safe_return_to(candidate, fallback_endpoint='.index_view'):
    """
    Validate a `return_to` URL coming from a query/form param and return
    it iff it points back at this server's admin (relative URL or same
    host). Used by the bulk-action processors so users land on the same
    list page (with their pagination/filters) instead of the first page
    of an unfiltered listing. Anything looking like an open redirect
    falls back to `fallback_endpoint`.
    """
    if not candidate:
        return url_for(fallback_endpoint)
    candidate = str(candidate).strip()
    # Reject scheme/netloc-bearing URLs and protocol-relative URLs —
    # only same-app relative paths are accepted.
    # Browsers read a backslash like a slash, so a path of /\ is another host.
    if candidate.startswith(('//', '/\\')) or '://' in candidate:
        return url_for(fallback_endpoint)
    if not candidate.startswith('/'):
        return url_for(fallback_endpoint)
    return candidate


def _referrer_path():
    """
    The referrer as a relative path with its query (the filters of the
    list), when it is this server; None otherwise.
    """
    referrer = urlsplit(request.referrer or '')
    if referrer.netloc != request.host:
        return None
    return referrer.path + (f'?{referrer.query}' if referrer.query else '')


def _render_copy_as_new_form(view, label):
    """
    Render the new-hostname modal for the copy-as-new row action.

    `label` is the user-facing noun ("Host" / "Object") that decides
    only the wording of the not-found flash. The HTML template is the
    same for every view.
    """
    source_id = request.args.get('source_id', '')
    source = _host_in_user_scope(source_id)
    if not source:
        flash(f'{label} not found.', 'error')
        return redirect(url_for('.index_view'))
    return view.render(
        'admin/copy_as_new_form.html',
        source=source,
        default_name=f'{source.hostname}-copy',
    )


def _process_copy_as_new(label):
    """
    Clone the source Host under the new hostname.

    Used by both HostModelView and ObjectModelView. `label` only varies
    the wording of flash messages — the cloning itself is identical
    because Object/Template/Host all live in the same Host collection.
    """
    source_id = request.form.get('source_id', '')
    new_name = (request.form.get('new_hostname') or '').strip()
    if not source_id or not new_name:
        flash('Missing source or new hostname.', 'error')
        return redirect(url_for('.index_view'))
    if Host.objects(hostname=new_name).first():
        flash(f'{label} {new_name!r} already exists.', 'error')
        return redirect(url_for('.index_view'))
    source = _host_in_user_scope(source_id)
    if not source:
        flash(f'{label} not found.', 'error')
        return redirect(url_for('.index_view'))

    clone = Host()
    clone.hostname = new_name
    clone.object_type = source.object_type
    clone.is_object = source.is_object
    clone.no_autodelete = source.no_autodelete
    clone.source_account_name = source.source_account_name or CMDB_SOURCE_ACCOUNT_NAME
    # A native clone gets the reserved CMDB sentinel id; clones of imported
    # hosts keep the previous empty-id behavior.
    clone.source_account_id = CMDB_SOURCE_ACCOUNT_ID \
        if clone.source_account_name == CMDB_SOURCE_ACCOUNT_NAME else ''
    clone.labels = dict(source.labels or {})
    clone.cmdb_fields = [
        CmdbField(field_name=f.field_name, field_value=f.field_value)
        for f in (source.cmdb_fields or [])
    ]
    clone.cmdb_templates = list(source.cmdb_templates or [])
    clone.cmdb_condition_typ = source.cmdb_condition_typ
    clone.cmdb_conditions = list(source.cmdb_conditions or [])
    clone.cmdb_condition_blocks = list(source.cmdb_condition_blocks or [])
    clone.cmdb_templates_by_condition = list(source.cmdb_templates_by_condition or [])
    clone.lifecycle_state = source.lifecycle_state or 'active'
    clone.last_import_sync = datetime.utcnow()
    clone.last_import_seen = datetime.utcnow()
    clone.save()

    flash(f'Copied to new {label.lower()} {new_name!r}.', 'success')
    return redirect(url_for('.edit_view', id=str(clone.pk)))


def _classify_tree_value(value):
    """
    Pick a render kind for one inventory-tree value. Lists of dicts are
    Checkmk's ``Table.Rows`` shape and deserve a real mini-table; flat
    lists collapse to a comma-separated line; nested dicts get a
    key/value table; everything else falls back to scalar text.
    """
    if isinstance(value, list) and value and all(isinstance(r, dict) for r in value):
        columns = []
        seen = set()
        for row in value:
            for key in row.keys():
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
        rows = [
            [row.get(col) for col in columns]
            for row in value
        ]
        return {'kind': 'table', 'columns': columns, 'rows': rows}
    if isinstance(value, list):
        return {'kind': 'list', 'items': value}
    if isinstance(value, dict):
        return {'kind': 'mapping', 'items': list(value.items())}
    return {'kind': 'scalar', 'text': '' if value is None else str(value)}


def _build_tree_view(tree):
    """
    Shape a HostInventoryTree document for the Inventory Tree template:
    sorted current paths (each tagged with a render kind), plus an
    added / removed / changed diff against the previous snapshot.
    Returns a plain dict so the template doesn't have to call methods
    on a mongoengine document.
    """
    current = {p.path: p.value for p in (tree.paths or [])}
    previous = {p.path: p.value for p in (tree.previous_paths or [])}

    added_keys = sorted(set(current) - set(previous))
    removed_keys = sorted(set(previous) - set(current))
    changed_keys = sorted(
        k for k in current.keys() & previous.keys()
        if current[k] != previous[k]
    )

    entries = sorted(
        (
            {'path': p, 'render': _classify_tree_value(v)}
            for p, v in current.items()
        ),
        key=lambda e: e['path'],
    )

    return {
        'source': tree.source,
        'last_update': tree.last_update,
        'previous_update': tree.previous_update,
        'entries': entries,
        'diff': {
            'added': [{'path': k, 'value': current[k]} for k in added_keys],
            'removed': [{'path': k, 'value': previous[k]} for k in removed_keys],
            'changed': [
                {'path': k, 'old': previous[k], 'new': current[k]}
                for k in changed_keys
            ],
        },
        'has_diff': bool(
            tree.previous_update and (added_keys or removed_keys or changed_keys)
        ),
    }


def _project_choices():
    """Blank + every Project — feeds the host's project picker."""
    names = [p.name for p in Project.objects().order_by('name')]
    return [('', '— none (export to all accounts) —'), *((n, n) for n in names)]


class HostProjectSelectField(SelectField):
    """SelectField populated from the Project collection."""
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('choices', _project_choices)
        # Tolerate a saved name whose project was since deleted.
        kwargs.setdefault('validate_choice', False)
        super().__init__(*args, **kwargs)


class _TimelineRowActionMixin:  # pylint: disable=too-few-public-methods
    """
    Drop the Timeline row action while label history is switched off.

    ``LABEL_HISTORY_ENABLED`` is off by default. With it off nothing is
    recorded, so the timeline page has nothing to show but a note saying
    the feature is disabled — an icon leading there is a dead end.
    """

    def get_list_row_actions(self):
        """Row actions, minus the timeline icon when history is off."""
        actions = super().get_list_row_actions()
        if label_history_enabled():
            return actions
        return [action for action in actions
                if 'timeline' not in row_action_target(action)]


def _render_template_priority(view, _context, model, _name):
    """The priority of a template with buttons to raise and lower it."""
    if not view.can_edit:
        return model.template_priority or 0
    url = escape(url_for(f'{view.endpoint}.change_priority'))
    token = escape(generate_csrf())
    buttons = ''.join(
        f'<form method="POST" action="{url}" style="display:inline;">'
        f'<input type="hidden" name="id" value="{escape(str(model.id))}">'
        f'<input type="hidden" name="step" value="{step}">'
        f'<input type="hidden" name="csrf_token" value="{token}">'
        f'<button type="submit" class="btn btn-sm btn-link p-0 px-1" title="{title}" '
        f'aria-label="{title}">{arrow}</button></form>'
        for step, arrow, title in (('1', '&#9650;', 'Raise priority'),
                                   ('-1', '&#9660;', 'Lower priority')))
    return Markup(f'<span style="white-space:nowrap;">'
                  f'<code class="mr-1">{model.template_priority or 0}</code>{buttons}</span>')


def release_folder_seat(host):
    """Give the Checkmk pool folder seat of a host back."""
    if host.folder:
        folder = CheckmkFolderPool.objects.get(folder_name__iexact=host.folder)
        if folder.folder_seats_taken > 0:
            folder.folder_seats_taken -= 1
            folder.save()


def _by_user():
    """' (by <user>)' for a host log entry of a change made in the GUI"""
    email = getattr(current_user, 'email', None)
    return f" (by {email})" if email else ''


def archive_hosts(hosts, reason):
    """
    Soft-delete ``hosts`` like the Delete of the host list: the pool seat
    goes back, the host is archived with ``reason`` and stays restorable.
    Returns the number archived.
    """
    archived = 0
    for host in hosts:
        try:
            release_folder_seat(host)
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        if host.soft_delete(reason=reason):
            host.save()
            archived += 1
    return archived


def _panel_text(value):
    """A label or inventory value as the side panel shows it"""
    return value if isinstance(value, str) else json.dumps(value, default=str)


class _SoftDeleteHostMixin:
    """
    Replace per-row / bulk Delete with `Host.soft_delete`. Hard delete
    stays reachable from the Archive view's admin-only action. Used by
    every Flask-Admin view that lists Host documents (Hosts, Objects,
    Templates) so their delete buttons all behave consistently. Also
    serves the side panel their View Record icon opens.
    """

    @expose('/panel')
    def panel(self):
        """
        The record for the side panel of the list: some facts, the labels
        and the inventory. Read through ``get_one`` like the details
        page, so the panel shows exactly what that page would.
        """
        obj_id = request.args.get('id', '').strip()
        model = self.get_one(obj_id) if ObjectId.is_valid(obj_id) else None
        if not model:
            abort(404)
        templates = [tpl.hostname for tpl in model.cmdb_templates or []
                     if isinstance(tpl, Host)]
        facts = [
            ('Type', model.object_type),
            ('Source account', model.source_account_name),
            ('Lifecycle', model.lifecycle_state),
            ('Templates', ', '.join(templates)),
            ('Last import', format_local(model.last_import_seen, '%Y-%m-%d %H:%M')
             if model.last_import_seen else ''),
        ]
        return jsonify({
            'title': model.hostname,
            'url': self.get_url('.details_view', id=str(model.id)),
            'facts': [fact for fact in facts if fact[1]],
            'attributes': [[key, _panel_text(value), 'Labels']
                           for key, value in sorted((model.labels or {}).items())]
                          + [[key, _panel_text(value), 'Inventory']
                             for key, value in sorted((model.inventory or {}).items())],
        })

    def _archive_model(self, model):
        """Soft-delete one host, the cleanup hooks of the view first."""
        # Best-effort hook chain for any subclass-specific cleanup
        # (e.g. Checkmk pool seat accounting in HostModelView).
        try:
            self.on_model_delete(model)
        except Exception:  # pylint: disable=broad-exception-caught
            pass

        actor = getattr(current_user, 'email', None) or 'web UI'
        model.soft_delete(reason=f"deleted via UI by {actor}")
        model.save()

    def delete_model(self, model):
        """Soft-delete the host instead of removing the document."""
        self._archive_model(model)
        flash(
            f'"{getattr(model, "hostname", "object")}" archived '
            '(soft-deleted). Restore or hard-delete from Objects → Archive.',
            'success',
        )
        return True

    @action('delete', 'Delete', 'Are you sure you want to delete selected records?')
    def action_delete(self, ids):
        """
        Bulk Delete: archive every selected host the list shows, then one
        message for all of them instead of one per host.
        """
        valid = [ObjectId(pk) for pk in ids if ObjectId.is_valid(pk)]
        hosts = list(self.get_query().filter(pk__in=valid))
        for host in hosts:
            self._archive_model(host)
        flash(f'{len(hosts)} archived (soft-deleted). Restore or hard-delete '
              'from Objects → Archive.', 'success')


class _LifecycleBulkActionsMixin:
    """
    Bulk actions and `lifecycle_state` form/filter/column wiring shared
    across HostModelView and ObjectModelView. Subclasses still own the
    rest of their layout — this mixin only owns lifecycle.
    """
    # pylint: disable=too-few-public-methods

    def on_bulk_lifecycle_change(self, changed):
        """
        Hook for subclasses, fired once when a bulk lifecycle action
        actually moved something. Default is a no-op.
        """

    def _bulk_set_lifecycle(self, ids, new_state):
        changed = 0
        for host in _scope_hosts_to_user(Host.objects(id__in=ids)):
            if host.set_lifecycle_state(new_state):
                host.save()
                changed += 1
        if changed:
            self.on_bulk_lifecycle_change(changed)
        flash(f'Lifecycle state set to "{new_state}" on {changed} object(s).',
              'success')
        return redirect(request.referrer or url_for('.index_view'))

    @action('lifecycle_planned', 'Lifecycle: Planned', None)
    def action_lifecycle_planned(self, ids):
        """Mark selection as planned."""
        return self._bulk_set_lifecycle(ids, 'planned')

    @action('lifecycle_staged', 'Lifecycle: Staged', None)
    def action_lifecycle_staged(self, ids):
        """Mark selection as staged."""
        return self._bulk_set_lifecycle(ids, 'staged')

    @action('lifecycle_active', 'Lifecycle: Active', None)
    def action_lifecycle_active(self, ids):
        """Mark selection as active."""
        return self._bulk_set_lifecycle(ids, 'active')

    @action('lifecycle_decommissioned', 'Lifecycle: Decommissioned', None)
    def action_lifecycle_decommissioned(self, ids):
        """Mark selection as decommissioned."""
        return self._bulk_set_lifecycle(ids, 'decommissioned')

    @action('lifecycle_archived', 'Lifecycle: Archived', None)
    def action_lifecycle_archived(self, ids):
        """Mark selection as archived."""
        return self._bulk_set_lifecycle(ids, 'archived')


# Compact layout for the `cmdb_fields` inline list on the object and
# template forms. Flask-Admin wraps every entry in a bootstrap card with
# its own legend, which turns a handful of attributes into a very tall
# form and leaves the value input squeezed between the card paddings.
# This flattens each entry to a single key/value line so the value can
# use the width of the form. Scoped to #cmdb_fields, so other inline
# lists keep the stock rendering.
#
# Flask-Admin DOM (bootstrap4 theme):
#   <label for="cmdb_fields">Cmdb Fields</label>
#   <div class="inline-field" id="cmdb_fields">
#     <div class="inline-field-list">
#       <div class="inline-field card card-body mb-3" id="cmdb_fields-N">
#         <legend><small>Cmdb Fields #N <div class="pull-right">[X]</div></small></legend>
#         <div class="clearfix"></div>
#         <div class="inline-form-field">
#           <div class="form-row">…key…  :  …value…</div>
#     …
#     <a id="cmdb_fields-button" class="btn btn-primary">Add</a>
# An OR between the condition blocks of a template, also for blocks
# added without a reload. currentColor keeps it readable in every theme.
TEMPLATE_BLOCKS_FORM_CSS = '''
<style>
#cmdb_condition_blocks > .inline-field-list > .inline-field { position: relative; }
#cmdb_condition_blocks > .inline-field-list > .inline-field + .inline-field {
    margin-top: 2.75rem;
}
#cmdb_condition_blocks > .inline-field-list > .inline-field + .inline-field::before {
    content: 'OR';
    position: absolute;
    top: -2.25rem;
    left: 50%;
    transform: translateX(-50%);
    padding: 0 .9rem;
    border: 1px solid currentColor;
    border-radius: 1rem;
    font-weight: bold;
    line-height: 1.6rem;
}
</style>
'''

CMDB_FIELDS_FORM_CSS = '''
<style>
/* The FieldSet already names the section. */
label[for="cmdb_fields"] { display: none !important; }

#cmdb_fields .inline-field { position: relative; }

/* Flatten the per-entry card to a plain padded line. Right padding
   leaves room for the JS-injected delete ✕ (master.html), left padding
   for the drag handle rendered into the legend. */
#cmdb_fields .inline-field.card {
    margin: 0 !important;
    padding: 3px 44px 3px 24px !important;
    border: none !important;
    box-shadow: none !important;
    background-color: transparent !important;
    border-radius: 0 !important;
}

/* Drag handle stays, its "Cmdb Fields #N" caption and the native
   delete link do not. */
#cmdb_fields .inline-field > legend {
    position: absolute !important;
    top: 7px !important;
    left: 2px !important;
    right: auto !important;
    width: auto !important;
    margin: 0 !important;
    padding: 0 !important;
    border: none !important;
    line-height: 1 !important;
    font-size: 0 !important;
}
#cmdb_fields .inline-field > legend small { font-size: 0 !important; }
#cmdb_fields .inline-field > legend .pull-right { display: none !important; }
#cmdb_fields .inline-field > .clearfix { display: none !important; }

/* One line per entry: key keeps its width, the value column takes
   everything that is left. */
#cmdb_fields .form-row {
    margin: 0 !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    width: 100%;
}
#cmdb_fields .form-row > .col,
#cmdb_fields .form-row > .col-auto {
    padding-left: 0 !important;
    padding-right: 0 !important;
    min-width: 0;
}
#cmdb_fields .form-group { margin: 0 !important; padding: 0 !important; }
#cmdb_fields .form-group > label { display: none !important; }
#cmdb_fields input { padding: 3px 8px !important; height: auto !important; }

#cmdb_fields .inline-field-list { display: grid; gap: 3px; }
#cmdb_fields > a.btn { margin-top: 10px; }
</style>
'''


class ObjectModelView(_SoftDeleteHostMixin,  # pylint: disable=too-many-ancestors,too-many-instance-attributes
                      _LifecycleBulkActionsMixin,
                      _TimelineRowActionMixin,
                      HostnameAndLabelSearchMixin, DefaultModelView):
    """
    Onlye show objects
    """

    can_export = True
    can_view_details = True

    column_details_list = [
        'hostname', 'no_autodelete', 'lifecycle_state',
        'inventory', 'labels', 'secrets', 'cache'
    ]

    column_exclude_list = [
        'source_account_id',
        'cmdb_templates',
        'sync_id',
        'template_priority',
        'cmdb_match',
        'cmdb_templates_by_condition',
        'last_import_id',
        'create_time',
        'labels',
        'inventory',
        'log',
        'folder',
        'raw',
        'cache',
        'is_object',
        'lifecycle_state_changed_at',
    ]

    column_export_list = ('hostname', )

    column_filters = (
       FilterHostnameRegex(
        Host,
        "Hostname",
       ),
       FilterObjectType(
        Host,
        "Object Type",
       ),
       FilterAccountRegex(
           Host,
           'Account',
       ),
       FilterLabelKeyAndValue(
        Host,
        "Label Key:Value"
       ),
       FilterInventoryKeyAndValue(
        Host,
        "Inventory Key:Value"
       ),
       FilterLifecycleState(
           Host,
           'Lifecycle State',
           options=LIFECYCLE_STATES,
       ),
    )

    column_formatters = {
        'log': format_log,
        'labels': format_labels,
        'inventory': format_inventory,
        'cache': format_cache,
        'cmdb_fields': _render_cmdb_fields_preview,
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
    }

    # Detail view uses the rich Key / Value / Type table; the list
    # view stays compact with the badge preview above.
    column_formatters_detail = {
        'log': _render_log_grid,
        'labels': _render_labels_with_origin,
        'secrets': render_host_secrets,
        'inventory': _render_inventory_grid,
        'cache': format_cache,
        'cmdb_fields': _render_cmdb_fields,
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
    }

    column_formatters_export = {
        'hostname': get_rule_json
    }

    column_labels = {
        'hostname': "Object Name",
        'source_account_name': "Account",
        'cmdb_fields': "CMDB Attributes",
        'lifecycle_state': "Lifecycle",
    }

    export_types = ['syncer_rules',]

    form_overrides = {
        'inventory': StaticLabelField,
        'log': StaticLogField,
        'hostname': StringField,
    }

    form_rules = [
        rules.HTML(CMDB_FIELDS_FORM_CSS),
        rules.Field('hostname'),
        rules.Field('object_type'),
        rules.Field('lifecycle_state'),
        rules.FieldSet(('cmdb_fields',), "CMDB Fields"),
    ]

    # Only templates are assigned by conditions, see TemplateModelView
    form_excluded_columns = ('cmdb_match', 'cmdb_condition_typ', 'cmdb_conditions',
                             'cmdb_condition_blocks', 'cmdb_templates_by_condition',
                             'template_priority')
    form_args = {
        "hostname": {
            "label": 'Object Name'
        },
        "object_type": {
            "label": 'Object Type'
        },
    }

    form_subdocuments = {
        'cmdb_fields': {
            'form_subdocuments': {
                '': {
                    'form_widget_args': {
                        'field_name': {
                            'style': (
                                'background-color: #2EFE9A; '
                                'border-radius: 5px; '
                                'padding: 6px 10px; '
                                'margin-right: 5px; '
                                'font-weight: bold; '
                                'border: 1px solid #1abc9c; '
                                'width: 300px;'
                            ),
                            'size': 20,
                            'placeholder': 'Key'
                        },
                        'field_value': {
                            # No fixed width: the value column grows with
                            # the form, and attribute values are long —
                            # a comma-separated service list does not fit
                            # into a 450px box.
                            'style': (
                                'background-color: #81DAF5; '
                                'border-radius: 5px; '
                                'padding: 6px 10px; '
                                'font-family: monospace; '
                                'margin-left: 5px; '
                                'border: 1px solid #3498db; '
                                'width: 100%; '
                                'box-sizing: border-box;'
                            ),
                            'size': 40,
                            'placeholder': 'Value'
                        },
                    },
                    'form_rules': [
                        rules.HTML(
                            '<div class="form-row '
                            'align-items-center" '
                            'style="margin-bottom: 5px; '
                            'margin-top: 0;">'
                        ),
                        rules.HTML('<div class="col-auto">'),
                        rules.Field('field_name'),
                        rules.HTML('</div>'),
                        rules.HTML(
                            '<div class="col-auto">'
                            '<span style="font-size: 16px;'
                            ' margin: 0 3px;">:</span>'
                            '</div>'
                        ),
                        rules.HTML('<div class="col">'),
                        rules.Field('field_value'),
                        rules.HTML('</div>'),
                        rules.HTML('</div>'),
                    ]
                }
            }
        }
    }

    # ``DefaultModelView`` publishes these three as properties so a
    # read-only user cannot write anywhere. They are data descriptors, so
    # ``self.can_edit = False`` in __init__ would raise — narrow them with
    # a property of our own instead.
    @property
    def can_create(self):
        """Objects are only made by hand when the syncer is a CMDB."""
        return bool(app.config['CMDB_MODE']) and super().can_create

    @property
    def can_edit(self):
        """Same for editing one."""
        return bool(app.config['CMDB_MODE']) and super().can_edit

    @property
    def can_delete(self):
        """Same for removing one."""
        return bool(app.config['CMDB_MODE']) and super().can_delete

    def __init__(self, model, **kwargs):
        """
        Overwrite based on status

        """

        if not app.config['CMDB_MODE']:
            self.column_exclude_list.append('CMDB Attributes')
            self.column_exclude_list.append('cmdb_fields')
            self._strip_cmdb_only_ui()

        super().__init__(model, **kwargs)

    def _strip_cmdb_only_ui(self):
        """
        Hide lifecycle/relations columns, filters and form rules.
        Copies class-level dicts/lists first so the mutation does not
        leak into other view instances of the same class.
        """
        self.column_formatters = dict(self.column_formatters)
        self.column_formatters_detail = dict(self.column_formatters_detail)
        self.column_labels = dict(self.column_labels)
        self.column_exclude_list = list(self.column_exclude_list)
        # Drop the Relations graph row icon — the route is CMDB-only.
        self.column_extra_row_actions = [
            a for a in (self.column_extra_row_actions or [])
            if 'relations_graph' not in getattr(a, 'url', '')
        ]
        for col in _CMDB_ONLY_FIELDS:
            self.column_formatters.pop(col, None)
            self.column_formatters_detail.pop(col, None)
            self.column_labels.pop(col, None)
            if col not in self.column_exclude_list:
                self.column_exclude_list.append(col)
        self.column_details_list = [
            c for c in self.column_details_list if c not in _CMDB_ONLY_FIELDS
        ]
        self.column_filters = tuple(
            f for f in self.column_filters
            if not isinstance(f, (FilterLifecycleState, FilterStale))
        )
        self.form_rules = _strip_cmdb_form_rules(
            list(self.form_rules), set(_CMDB_ONLY_FIELDS),
        )

    def is_action_allowed(self, name):
        # Both lifecycle changes and "Convert to Host" mutate data; the
        # Objects view is read-only outside CMDB mode, so hide them there.
        if (name.startswith('lifecycle_') or name == 'make_host') \
                and not app.config.get('CMDB_MODE'):
            return False
        return super().is_action_allowed(name)

    def get_export_name(self, _export_type):  # pylint: disable=signature-differs
        """
        Generates a filename for exporting data based on the model name and current timestamp.

        Args:
            export_type: The type of export being performed (currently unused).

        Returns:
            str: A string representing the export filename in the format
                 '<ModelName>_<YYYYMMDDHHMM>.syncer_json'.
        """
        now = datetime.now()

        dt_str = now.strftime("%Y%m%d%H%M")
        return f"{self.model.__name__}_{dt_str}.syncer_json"

    def get_query(self):
        """
        Limit Objects
        """
        return _scope_hosts_to_user(
            Host.objects(is_object=True, object_type__ne='template',
                         deleted_at__exists=False))

    def get_one(self, id):  # pylint: disable=redefined-builtin
        """Edit, details and delete only reach what the list shows."""
        return self.get_query().filter(pk=id).first()

    # Subclasses (e.g. TemplateModelView) set this so on_model_change
    # stamps the right object_type. None = "leave whatever the form had".
    _force_object_type = None

    def on_model_change(self, form, model, _is_created):
        """
        Model Changes when saved in GUI -> CMDB Mode
        """
        check_relation_targets(model)
        model.last_import_sync = datetime.utcnow()
        model.last_import_seen = datetime.utcnow()
        model.cache = {}
        model.is_object = True
        model.source_account_id = CMDB_SOURCE_ACCOUNT_ID
        model.source_account_name = CMDB_SOURCE_ACCOUNT_NAME
        model.no_autodelete = True
        if self._force_object_type is not None:
            model.object_type = self._force_object_type
        model.update_host(_labels_from_cmdb_form(form.cmdb_fields.data))
        model.set_inventory_attributes('cmdb')
        _rebuild_cmdb_fields(model)

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('objects')

    # Copy + Timeline row actions. EndpointLinkRowAction resolves the
    # current view's endpoint at render time, so the URL stays correct
    # regardless of how the view was registered ("Objects" vs.
    # "Objects Templates", with or without spaces). The hand-built URL
    # strings this replaced were case-mismatched against the registered
    # endpoint and broke whenever the front-end didn't case-fold paths.
    column_extra_row_actions = [
        EndpointLinkRowAction("fa fa-bug", ".debug",
                              title="Debug object",
                              id_arg="obj_id"),
        EndpointLinkRowAction("fa fa-history", ".timeline",
                              title="Show change timeline",
                              id_arg="obj_id"),
        LinkRowAction("fa fa-sitemap",
                      app.config['BASE_PREFIX'] +
                      "admin/host/relations_graph?obj_id={row_id}",
                      title="Relations graph"),
        EndpointLinkRowAction("fa fa-copy", ".copy_as_new_form",
                              title="Copy as new",
                              id_arg="source_id"),
    ]

    # Custom list template adds the Copy-as-new modal + a small JS
    # interceptor that hijacks the row icon's click. Without this the
    # icon would navigate to the bare form partial.
    list_template = 'admin/object_list.html'

    @expose('/debug')
    def debug(self):
        """
        Debug page of a CMDB object: the same page as for a host (rules,
        attributes, outcomes per target system), reachable with the
        objects right alone.
        """
        return render_debug_page(self, object_label='Object')

    @expose('/timeline')
    def timeline(self):
        """Reuse HostModelView's timeline renderer for CMDB objects."""
        obj_id = request.args.get('obj_id', '').strip()
        host = _host_in_user_scope(obj_id)
        if not host:
            flash('Object not found.', 'error')
            return redirect(url_for('.index_view'))
        events = list(HostLabelEvent.objects(host=host).order_by('-changed_at')[:200])
        return self.render(
            'admin/host_timeline.html', host=host, events=events,
            history_enabled=label_history_enabled(),
        )

    @expose('/copy_as_new_form')
    def copy_as_new_form(self):
        """Render the new-hostname modal for the copy-as-new row action."""
        return _render_copy_as_new_form(self, 'Object')

    @expose('/copy_as_new_process', methods=['POST'])
    def copy_as_new_process(self):
        """Clone the source object under the new hostname."""
        return _process_copy_as_new('Object')

    @action('make_host', 'Convert to Host',
            'Remove the object flag from the selected entries and turn them '
            'into regular hosts? They will move to the Hosts list.')
    def action_make_host(self, ids):
        """
        Bulk-convert CMDB objects into regular hosts: clear ``is_object`` and
        normalise ``object_type`` to ``host`` so they leave the Objects list
        and appear under Hosts. Source account and labels are kept.
        """
        query = _scope_hosts_to_user(
            Host.objects(id__in=ids, is_object=True, object_type__ne='template'))
        updated = query.update(set__is_object=False, set__object_type='host',
                               __raw__=log_push(f"Object: True -> False{_by_user()}"))
        flash(f'Converted {updated} object(s) to host(s).', 'success')
        return redirect(request.referrer or url_for('.index_view'))


class TemplateModelView(ObjectModelView):  # pylint: disable=too-many-ancestors
    """Template Model View for CMDB templates."""

    def on_model_delete(self, model):
        """Removing a template changes what its hosts export."""
        add_changes()
        return super().on_model_delete(model)

    def on_bulk_lifecycle_change(self, changed):
        """Archiving a template takes its values off the hosts."""
        add_changes()

    def is_accessible(self):
        # Templates only exist for CMDB users — hide menu and route
        # entirely when the install is in plain syncer mode.
        if not app.config.get('CMDB_MODE'):
            return False
        return super().is_accessible()

    def is_action_allowed(self, name):
        # A template is not a host — the inherited "Convert to Host" bulk
        # action makes no sense here.
        if name == 'make_host':
            return False
        return super().is_action_allowed(name)

    @action('resync_assignments', 'Re-apply conditions',
            'Re-run the conditions of the selected template(s)? Every host they '
            'match gets the template. A host they gave it to and that no longer '
            'matches loses it, hosts it was assigned to by hand keep it.')
    def action_resync_assignments(self, ids):
        """
        Re-apply the conditions of the selected templates to all hosts,
        for a template saved in another process or hosts changed directly
        in the database. Templates without conditions are skipped.
        """
        if is_scoped(current_user):
            # Goes over all hosts matching the template, not just their own
            flash('Not available for a user limited to accounts or templates.', 'error')
            return redirect(request.referrer or url_for('.index_view'))
        # pylint: disable-next=import-outside-toplevel
        from application.models import host_templates
        started = []
        skipped = []
        for template in Host.objects(id__in=ids, object_type='template',
                                     deleted_at__exists=False):
            (started if has_conditions(template) else skipped).append(template)
        if started:
            host_templates.start_condition_sync([tpl.id for tpl in started],
                                                'Re-apply conditions')
            add_changes()
            flash(f'Re-applying the conditions of {len(started)} template(s) in the '
                  'background, the result is in the Log.', 'success')
        if skipped:
            flash('No conditions, assignments left untouched: '
                  + ', '.join(tpl.hostname for tpl in skipped), 'warning')
        return redirect(request.referrer or url_for('.index_view'))

    form_rules = [
        rules.HTML(CMDB_FIELDS_FORM_CSS),
        rules.Field('hostname'),
        rules.Field('template_priority'),
        rules.FieldSet(('cmdb_fields',), "CMDB Fields"),
        rules.HTML(TEMPLATE_BLOCKS_FORM_CSS),
        rules.FieldSet(('cmdb_condition_blocks',), "Assign by Conditions"),
    ]
    # The conditions of a template are edited as blocks only, see edit_form
    form_excluded_columns = ('cmdb_match', 'cmdb_templates_by_condition',
                             'cmdb_condition_typ', 'cmdb_conditions')
    form_args = {
        **ObjectModelView.form_args,
        'template_priority': {
            'label': 'Priority',
            'description': "When templates of a host set the same attribute, "
                           "the one with the higher priority wins. With the same "
                           "priority the template assigned first wins. A value "
                           "the host has itself always wins.",
        },
        'cmdb_condition_blocks': {
            'label': 'Condition Block',
            'description': "The template goes to every host one of the blocks "
                           "matches, on every save of the host and of the "
                           "template, and comes off a host that stops matching. "
                           "A host it was assigned to by hand keeps it. The "
                           "conditions see the account, labels and inventory of "
                           "the host. Without a block the template is only "
                           "assigned by hand.",
        },
    }

    @expose('/change_priority', methods=['POST'])
    def change_priority(self):
        """Raise or lower the priority of a template by one."""
        if not self.can_edit:
            abort(403)
        template = self.get_query().filter(id=request.form.get('id', '')).first()
        step = request.form.get('step')
        if template and step in ('1', '-1'):
            template.template_priority = (template.template_priority or 0) + int(step)
            template.save()
            add_changes()
        return redirect(request.referrer or url_for('.index_view'))

    def edit_form(self, obj=None):
        """
        Conditions stored on the template itself (before blocks existed,
        or from the CMDB Match Rule) show as the first block, and are
        saved as one.
        """
        # pylint: disable-next=import-outside-toplevel
        from application.models.host import TemplateConditionBlock
        if obj is not None and obj.cmdb_condition_typ:
            obj.cmdb_condition_blocks = [TemplateConditionBlock(
                condition_typ=obj.cmdb_condition_typ,
                conditions=list(obj.cmdb_conditions or []))] \
                + list(obj.cmdb_condition_blocks or [])
            obj.cmdb_condition_typ = None
            obj.cmdb_conditions = []
        return self._with_merge_hint(super().edit_form(obj))

    def create_form(self, obj=None):
        """The form of a new template, see _with_merge_hint"""
        return self._with_merge_hint(super().create_form(obj))

    @staticmethod
    def _with_merge_hint(form):
        """
        Point from the priority to the System Config, where attributes are
        set to collect the values of every template instead.
        """
        if hasattr(form, 'template_priority'):
            form.template_priority.description = Markup(
                f"{escape(form.template_priority.description)} To collect the "
                f"values of every template, comma separated, add the attribute "
                f"to <a href=\"{url_for('config.index_view')}\">Merged "
                f"attributes in the System Config</a>.")
        return form

    column_exclude_list = [
        'source_account_id',
        'cmdb_templates',
        'sync_id',
        'object_type',
        'last_import_seen',
        'create_time',
        'last_import_id',
        'last_import_sync',
        'no_autodelete',
        'source_account_name',
        'labels',
        'inventory',
        'log',
        'folder',
        'raw',
        'cache',
        'is_object',
        # A template is neither imported nor exported on its own, so
        # everything a host carries for those two — staleness, the
        # Checkmk site pool, the project scope, relations — is empty
        # noise here. The list keeps name, attributes, conditions and
        # lifecycle; `deleted_at` is always empty because the query
        # filters archived templates out.
        'is_stale',
        'stale_since',
        'deleted_at',
        'delete_reason',
        'lifecycle_state_changed_at',
        'relations',
        'pool_site',
        'project',
        'cmdb_match',
        'cmdb_templates_by_condition',
        'cmdb_condition_typ',
        'cmdb_condition_blocks',
        'shadow_labels',
        'shadow_account_name',
        'checkmk_once_downtimes',
    ]
    column_formatters = {
        **ObjectModelView.column_formatters,
        'cmdb_conditions': _render_template_conditions,
        'template_priority': _render_template_priority,
    }
    column_formatters_detail = {
        **ObjectModelView.column_formatters_detail,
        'cmdb_conditions': _render_template_conditions,
    }
    column_labels = {
        **ObjectModelView.column_labels,
        'cmdb_conditions': 'Conditions',
        'template_priority': 'Priority',
    }

    _force_object_type = 'template'
    column_default_sort = 'hostname'

    def __init__(self, model, **kwargs):
        """The condition rows look like the ones of the rules."""
        # pylint: disable-next=import-outside-toplevel
        from application.modules.rule.views import form_subdocuments_template
        self.form_subdocuments = {
            **ObjectModelView.form_subdocuments,
            'cmdb_condition_blocks': {'form_subdocuments': {'': {
                'form_args': {
                    'condition_typ': {'label': 'Condition Type'},
                },
                'form_subdocuments': {
                    'conditions': form_subdocuments_template['conditions'],
                },
            }}},
        }
        super().__init__(model, **kwargs)

    def get_query(self):
        """
        Limit Objects — a template-restricted user only sees the templates
        their ``restrict_to_templates`` allowlist names.
        """
        query = Host.objects(is_object=True, object_type="template",
                             deleted_at__exists=False)
        names = _allowed_template_names()
        if names is not None:
            query = query.filter(hostname__in=list(names))
        return query

    def on_model_change(self, form, model, is_created):
        super().on_model_change(form, model, is_created)
        # A template feeds its values into every host carrying it, so
        # editing one is a configuration change like a rule edit and
        # counts for the open changes badge. Hosts and plain objects
        # deliberately do not — they only invalidate their own cache.
        add_changes()
        # The consumers' attribute cache is invalidated by the post_save
        # receiver in application.models.host_templates — which hosts
        # carry the template is a separate question, and re-matching is
        # never implicit.
        if not is_created and not has_conditions(model):
            flash('Template saved. Which hosts carry it stays as it is — '
                  'use "Re-apply to matching hosts" in the template list '
                  'to re-run the match.', 'info')

    def after_model_change(self, form, model, is_created):
        """A template with conditions goes to the hosts they match now."""
        super().after_model_change(form, model, is_created)
        if has_conditions(model):
            # pylint: disable-next=import-outside-toplevel
            from application.models import host_templates
            host_templates.start_condition_sync([model.id], 'Template saved')
            flash('The hosts matching the conditions get the template in the '
                  'background, the result is in the Log.', 'info')


def _project_options():
    """The choices of the Project filters"""
    return [('-', 'No project')] + [
        (project.name, project.name) for project in Project.objects.order_by('name')]


class HostModelView(_SoftDeleteHostMixin,  # pylint: disable=too-many-public-methods,too-many-ancestors,too-many-instance-attributes
                    _LifecycleBulkActionsMixin,
                    SavedSearchRoutesMixin,
                    _TimelineRowActionMixin,
                    HostnameAndLabelSearchMixin,
                    DefaultModelView):
    """
    Host Model
    """
    can_export = True
    can_set_page_size = True
    can_view_details = True

    page_size = app.config['HOST_PAGESIZE']
    page_size_options = (20, 50, 100, 250, 500)

    # `cmdb_templates` sits right under Labels and shows the badge row
    # plus, per template, the values it contributes — the same read-only
    # template content the edit form carries, in the compact row style
    # Labels uses. Labels answers "what does the host end up with", this
    # one "what does each template contribute".
    column_details_list = [
        'hostname', 'folder', 'no_autodelete', 'lifecycle_state',
        'relations',
        'labels', 'shadow_labels', 'secrets', 'cmdb_templates', 'inventory', 'log',
        'last_import_seen', 'last_import_sync', 'create_time', 'last_import_id',
        'source_account_name', 'raw', 'cache'
    ]

    column_exclude_list = [
        'source_account_id',
        'sync_id',
        'template_priority',
        'cmdb_fields',
        'inventory',
        'log',
        'folder',
        'raw',
        'cache',
        'is_object',
        'last_import_id',
        'last_import_sync',
        'cmdb_match',
        'cmdb_templates_by_condition',
        'lifecycle_state_changed_at',
        'is_stale',
        'stale_since',
        'deleted_at',
        'delete_reason',
        'shadow_labels',
        'shadow_account_name',
    ]


    column_export_list = ('hostname', )

    column_extra_row_actions = [
        LinkRowAction("fa fa-bug", app.config['BASE_PREFIX'] + \
                    "admin/host/debug?obj_id={row_id}",
                    title="Debug host"),
        LinkRowAction("fa fa-history", app.config['BASE_PREFIX'] + \
                    "admin/host/timeline?obj_id={row_id}",
                    title="Show change timeline"),
        LinkRowAction("fa fa-random", app.config['BASE_PREFIX'] + \
                    "admin/host/flow?obj_id={row_id}",
                    title="Flow: origin and the rules on the way to the export"),
        LinkRowAction("fa fa-copy", app.config['BASE_PREFIX'] + \
                    "admin/host/copy_as_new_form?source_id={row_id}",
                    title="Copy as new"),
    ]

    column_filters = (
       FilterHostnameRegex(
        Host,
        "Hostname",
       ),
       FilterAccountRegex(
           Host,
           'Account',
       ),
       FilterLabelKeyAndValue(
        Host,
        "Label Key:Value"
       ),
       FilterInventoryKeyAndValue(
        Host,
        "Inventory Key:Value"
       ),
       FilterCmdbTemplate(
           Host,
           'CMDB Template'
       ),
       FilterPoolFolder(
           Host,
           'CMK Folder Pool'
       ),
       FilterLifecycleState(
           Host,
           'Lifecycle State',
           options=LIFECYCLE_STATES,
       ),
       FilterStale(
           Host,
           'Stale',
           options=(('yes', 'Stale'), ('no', 'Fresh')),
       ),
       # Appended, not inserted: Flask-Admin encodes an active filter by
       # its POSITION in this tuple, so a new entry in the middle would
       # silently repoint every saved search that uses a later filter.
       FilterSitePool(
           Host,
           'CMK Site Pool'
       ),
       # An entry of its own: under the name of FilterCmdbTemplate it
       # was only an operation of that entry, and nobody found it
       FilterHasCmdbTemplate(
           Host,
           'Has CMDB Template',
           options=(('yes', 'Assigned'), ('no', 'Not assigned')),
       ),
       FilterCheckmkAttributeKeyAndValue(
        Host,
        "Checkmk Attribute Key:Value"
       ),
       FilterShadowData(
           Host,
           'Shadow Source Data',
           options=(('yes', 'Present'), ('no', 'Absent')),
       ),
       # Same name as FilterAccountRegex: "not contains" is an operation
       # of the Account entry. Appended, see FilterSitePool.
       FilterAccountNot(
           Host,
           'Account',
       ),
       # Appended, see FilterSitePool
       FilterProject(
           Host,
           'Project',
           options=_project_options,
       ),
       FilterNoAutodelete(
           Host,
           'No Autodelete',
           options=(('yes', 'Set'), ('no', 'Not set')),
       ),
       FilterLabelMissing(
           Host,
           'Label missing',
       ),
       # The opposites of the filters above, each an operation of the
       # entry of the same name. Appended, see FilterSitePool
       negated(FilterHostnameRegex, 'not regex')(Host, 'Hostname'),
       negated(FilterCmdbTemplate, 'not contains')(Host, 'CMDB Template'),
       negated(FilterLabelKeyAndValue, 'does not match')(Host, 'Label Key:Value'),
       negated(FilterInventoryKeyAndValue, 'does not match')(Host, 'Inventory Key:Value'),
       negated(FilterCheckmkAttributeKeyAndValue, 'does not match')(
           Host, 'Checkmk Attribute Key:Value'),
       negated(FilterLifecycleState, 'is not')(
           Host, 'Lifecycle State', options=LIFECYCLE_STATES),
       negated(FilterProject, 'is not')(Host, 'Project', options=_project_options),
       negated(FilterPoolFolder, 'not contains')(Host, 'CMK Folder Pool'),
       negated(FilterSitePool, 'is not')(Host, 'CMK Site Pool'),
    )

    column_formatters = {
        'hostname': _render_hostname_with_location,
        'log': format_log,
        'labels': _render_labels,
        'inventory': format_inventory,
        'cache': format_cache,
        'cmdb_templates': _render_cmdb_template_preview,
        'last_import_seen': _render_datetime,
        'last_import_sync': _render_datetime,
        'create_time': _render_datetime,
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
        'relations': _render_relations_preview,
    }

    # Detail view groups labels by origin (manual vs. each assigned
    # template) so admins can tell at a glance where each value is
    # coming from, and scans cleanly at 50+ labels via the compact
    # two-column grid. Inventory reuses the row style but stays
    # single-column so long values (UUIDs, firmware strings) aren't
    # truncated. Log rows get their own compact scrollable list.
    column_formatters_detail = {
        'log': _render_log_grid,
        'labels': _render_labels_with_origin,
        'shadow_labels': _render_shadow_labels,
        'secrets': render_host_secrets,
        'inventory': _render_inventory_grid,
        'cache': format_cache,
        'cmdb_templates': _render_cmdb_template,
        'last_import_seen': _render_datetime,
        'last_import_sync': _render_datetime,
        'create_time': _render_datetime,
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
        'relations': _render_relations,
    }

    column_formatters_export = {
        'hostname': get_rule_json
    }

    column_labels = {
        'source_account_name': "Account",
        'folder': "CMK Pool Folder",
        'cmdb_templates': "CMDB Templates",
        'lifecycle_state': "Lifecycle",
        'relations': "Relations",
        'shadow_labels': "Shadow Source Labels",
    }

    # Flask-Admin renders these as a "?" icon next to the column header
    # with the text as its tooltip. Used here to explain the green
    # "from-Checkmk-sync-cache" badges in the Labels column — customers
    # were reading their disappearance after an edit as data loss.
    column_descriptions = {
        'labels': (
            "Blue badges are stored on the host (from imports or manual "
            "edits). Green badges with a cloud icon come from the "
            "Checkmk sync cache and are repopulated on the next "
            "Checkmk sync — they disappear briefly after an edit, this "
            "is expected."
        ),
    }

    column_sortable_list = ('hostname',
                            'lifecycle_state',
                            'last_import_seen',
                            'last_import_sync')

    export_types = ['syncer_rules',]

    form_overrides = {
        'hostname': StringField,
        'last_import_seen': HiddenField,
        'last_import_sync': HiddenField,
        'last_import_id': HiddenField,
        'raw': HiddenField,
        'folder': HiddenField,
        'sync_id': HiddenField,
        'cache': HiddenField,
        # Account is a restricted dropdown (choices filled per-request in
        # create_form/edit_form, scoped to the user's accounts). The id is
        # derived from the chosen name in on_model_change.
        'source_account_name': HostAccountSelectField,
        'source_account_id': HiddenField,
        'inventory': StaticLabelField,
        'log': StaticLogField,
        'labels': HiddenField,
        # Hosts created/edited here are always of type 'host'. Keep the
        # field in the form as hidden so its value round-trips cleanly,
        # then pin it to 'host' in on_model_change.
        'object_type': HiddenField,
        'project': HostProjectSelectField,
    }

    # Only templates are assigned by conditions, see TemplateModelView
    form_excluded_columns = ('cmdb_match', 'cmdb_condition_typ', 'cmdb_conditions',
                             'cmdb_condition_blocks', 'cmdb_templates_by_condition',
                             'template_priority')
    form_args = {
        'cmdb_templates': {
            'label': 'Assigned Templates',
            'validators': [Optional()],
        },
        'labels_from_template': {
            'label': 'Labels from Templates',
        },
        'cmdb_fields': {
            'label': 'Manual Labels',
        },
        'project': {
            'label': 'Project',
            'description': "Exports that honour projects (currently the "
                           "Checkmk host export) only push this host to the "
                           "accounts the project's account filter allows. "
                           "Leave empty to export it everywhere.",
        },
    }

    form_rules = [
        rules.FieldSet(
            (
                rules.Field('hostname'),
                rules.Field('source_account_name'),
                rules.Field('lifecycle_state'),
                rules.Field('project'),
            ),
            "Object",
        ),
        rules.FieldSet(
            (
                rules.HTML('''
<style>
/* Flask-Admin inline-field-list DOM for cmdb_fields (bootstrap4 template):
     <label for="cmdb_fields">Manual Labels</label>
     <div class="inline-field" id="cmdb_fields">
       <div class="inline-field-list">
         <div class="inline-field card card-body bg-light mb-3" id="cmdb_fields-N">
           <legend><small>Manual Labels #N <div class="pull-right">[X]</div></small></legend>
           <div class="clearfix"></div>
           <div class="form-row">
             <div class="form-group"><label>…</label><input class="form-control"></div>
             <div class="form-group"><label>…</label><input class="form-control"></div>
           </div>
         </div>
         ...
       </div>
       <a id="cmdb_fields-button" class="btn btn-primary">Add Manual Labels</a>
     </div>
   Scoped so generic Flask-Admin forms are unaffected. */

/* Outer field label "Manual Labels" — the FieldSet already names the
   section; drop this redundant label. */
label[for="cmdb_fields"] { display: none !important; }

#cmdb_fields .inline-field { position: relative; }

/* Flatten each row card to a plain padded line. */
#cmdb_fields .inline-field.card {
    margin: 0 !important;
    padding: 2px 40px 2px 24px !important;
    /* right padding leaves room for the JS-injected delete X,
       left padding for the drag-handle in the legend. */
    border: none !important;
    box-shadow: none !important;
    background-color: transparent !important;
    border-radius: 0 !important;
}

/* Drag-handle (FA sort icon injected via legend small::before) on the
   LEFT, so it does not collide with the JS delete-X on the right. */
#cmdb_fields .inline-field > legend {
    position: absolute !important;
    top: 4px !important;
    left: 4px !important;
    right: auto !important;
    margin: 0 !important;
    padding: 0 !important;
    border: none !important;
    width: auto !important;
    line-height: 1 !important;
    font-size: 0 !important;  /* kills "Manual Labels #N" caption */
}
/* The JS-injected .cmdb-inline-remove handles the delete; hide the
   legend's native [X] so we don't show two delete affordances. */
#cmdb_fields .inline-field > legend .pull-right,
#cmdb_fields .inline-field > legend small .pull-right {
    display: none !important;
}
#cmdb_fields .inline-field > legend small { font-size: 0 !important; }
#cmdb_fields .inline-field > .clearfix { display: none !important; }

/* Form-row: horizontal, no wrap, no vertical gap. */
#cmdb_fields .form-row {
    margin: 0 !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    width: 100%;
}
#cmdb_fields .form-group { margin: 0 !important; padding: 0 !important; }
#cmdb_fields .form-group > label { display: none !important; }

/* Field name shrinks to its content width, field value consumes the
   remaining space. `:nth-of-type` instead of `:first/last-child` so the
   selector still binds if Flask-Admin adds a sibling node (error block
   etc.). */
#cmdb_fields .form-row > .form-group:nth-of-type(1) { flex: 0 0 auto; }
#cmdb_fields .form-row > .form-group:nth-of-type(2) {
    flex: 1 1 auto;
    min-width: 0;
    margin-left: 0 !important;
}
#cmdb_fields .form-row > .form-group:nth-of-type(2) input {
    width: 100% !important;
    box-sizing: border-box !important;
}
#cmdb_fields input { padding: 2px 7px !important; height: auto !important; }

/* Two-column grid on wide screens, single column on narrow. */
#cmdb_fields .inline-field-list {
    display: grid !important;
    grid-template-columns: 1fr 1fr !important;
    gap: 2px 16px !important;
}
@media (max-width: 992px) {
    #cmdb_fields .inline-field-list { grid-template-columns: 1fr !important; }
}
#cmdb_fields > a.btn { margin-top: 8px; }
</style>
<p class="text-muted small" style="margin: -6px 0 6px 0;">
<i class="fa fa-pencil"></i>
Labels you maintain by hand, plus labels that were seeded from an import
(e.g. CSV). Edit or remove any entry — this list is the single source of
truth for this host. Template-derived labels live in their own section
below and do not appear here.
</p>
'''),
                rules.Field('cmdb_fields'),
            ),
            "Manual Labels (editable)",
        ),
        rules.FieldSet(
            (
                rules.Field('cmdb_templates'),
                rules.Field('labels_from_template'),
            ),
            "Template Labels (read-only)",
        ),
        rules.FieldSet(
            (
                rules.HTML('''
<style>
/* Compact, table-ish layout for the typed Host relations list. Same
   pattern as cmdb_fields above: scope to #relations so generic
   Flask-Admin forms stay untouched. */
label[for="relations"] { display: none !important; }
#relations .inline-field { position: relative; }
#relations .inline-field.card {
    margin: 0 0 4px 0 !important;
    padding: 6px 44px 6px 28px !important;
    /* right pad: JS delete-X; left pad: drag-handle in legend */
    border: 1px solid var(--surface-border, #e3e6ea) !important;
    box-shadow: none !important;
    background-color: var(--surface-subtle, #fbfbfc) !important;
    color: var(--surface-text, inherit) !important;
    border-radius: 4px !important;
}
#relations .inline-field > legend {
    position: absolute !important;
    top: 8px !important;
    left: 6px !important;
    right: auto !important;
    margin: 0 !important; padding: 0 !important; border: none !important;
    width: auto !important; line-height: 1 !important;
    font-size: 0 !important;
}
#relations .inline-field > legend .pull-right,
#relations .inline-field > legend small .pull-right {
    display: none !important;
}
#relations .inline-field > legend small { font-size: 0 !important; }
#relations .inline-field > .clearfix { display: none !important; }
#relations .form-row {
    margin: 0 !important;
    flex-wrap: nowrap !important;
    align-items: center !important;
    gap: 8px;
    width: 100%;
}
#relations .form-group { margin: 0 !important; padding: 0 !important; }
#relations .form-group > label {
    font-size: 0.7rem !important;
    color: var(--surface-muted, #6c757d) !important;
    text-transform: uppercase !important;
    letter-spacing: 0.04em !important;
    margin: 0 0 1px 0 !important;
    font-weight: 600 !important;
}
#relations .form-row > .form-group:nth-of-type(1) { flex: 0 0 180px; }
#relations .form-row > .form-group:nth-of-type(2) { flex: 1 1 auto; min-width: 0; }
#relations .form-row > .form-group:nth-of-type(3) { flex: 0 0 120px; }
#relations select, #relations input {
    padding: 2px 7px !important;
    height: auto !important;
    font-size: 0.9rem !important;
    background-color: var(--surface-bg, #fff) !important;
    color: var(--surface-text, #2c3e50) !important;
    border: 1px solid var(--surface-border, #ced4da) !important;
}
#relations > a.btn { margin-top: 8px; }
</style>
<p class="text-muted small" style="margin: -6px 0 6px 0;">
<i class="fa fa-link"></i>
Typed links from this host to other CMDB objects (depends on, runs on,
member of, ...). Inverse direction is shown on the target host's
Impact Chain.
</p>
'''),
                rules.Field('relations'),
            ),
            "Relations",
        ),
    ]

    form_subdocuments = {
        'cmdb_fields': {
            'form_subdocuments': {
                '': {
                    'form_widget_args': {
                        'field_name': {
                            'style': (
                                'background-color: #2EFE9A; '
                                'border-radius: 4px; '
                                'padding: 2px 7px; '
                                'margin-right: 4px; '
                                'font-weight: bold; '
                                'border: 1px solid #1abc9c;'
                            ),
                            'size': 15,
                        },
                        'field_value': {
                            'style': (
                                'background-color: #81DAF5; '
                                'border-radius: 4px; '
                                'padding: 2px 7px; '
                                'font-family: monospace; '
                                'margin-left: 4px; '
                                'border: 1px solid #3498db; '
                                'width: 100%; '
                                'box-sizing: border-box;'
                            ),
                        },
                    },
                    'form_rules': [
                        rules.HTML(
                            '<div class="form-row align-items-center" '
                            'style="margin: 0; flex-wrap: nowrap;">'
                        ),
                        rules.NestedRule(('field_name', 'field_value')),
                        rules.HTML('</div>'),
                    ],
                },
            },
        },
    }

    @expose('/timeline')
    def timeline(self):
        """
        Render a standalone Timeline page for a single host:
        every recorded label-change event, newest first, grouped by day.
        """
        obj_id = request.args.get('obj_id', '').strip()
        host = _host_in_user_scope(obj_id)
        if not host:
            flash('Host not found.', 'error')
            return redirect(url_for('.index_view'))
        events = list(HostLabelEvent.objects(host=host).order_by('-changed_at')[:200])
        return self.render(
            'admin/host_timeline.html',
            host=host,
            events=events,
            history_enabled=label_history_enabled(),
            cmdb_mode=app.config.get('CMDB_MODE', False),
        )

    @expose('/flow')
    def flow(self):
        """
        The Flow of a host: where it comes from and, for the picked
        module, the rules that change something on its way and what.
        """
        # pylint: disable-next=import-outside-toplevel
        from application.views.host_flow import FLOW_MODES, host_origin, module_flow
        host = _host_in_user_scope(request.args.get('obj_id', '').strip())
        if not host:
            flash('Host not found.', 'error')
            return redirect(url_for('.index_view'))
        modes = [(mode, label) for mode, label in FLOW_MODES
                 if current_user.has_right(DEBUG_MODE_ROLES[mode])]
        mode = request.args.get('mode') or (modes[0][0] if modes else '')
        if mode not in dict(modes):
            mode = ''
        ansible_projects, ansible_project = [], ''
        if mode == 'ansible_host':
            ansible_projects = [p.name for p in
                                AnsibleProject.objects().order_by('sort_field', 'name')]
            ansible_project = request.args.get('ansible_project', '').strip()
        return self.render(
            'admin/host_flow.html',
            host=host,
            origin=host_origin(host),
            modes=modes, mode=mode,
            ansible_projects=ansible_projects, ansible_project=ansible_project,
            flow=module_flow(host.hostname, mode, ansible_project or None) if mode else None,
            docu_link=docu_links['host_flow'],
            cmdb_mode=app.config.get('CMDB_MODE', False),
        )

    @expose('/inventory_tree')
    def inventory_tree(self):
        """
        Render the full inventory tree(s) for a host. Each
        ``HostInventoryTree`` document attached to the host is rendered
        as one collapsible source section listing every ``path: value``
        pair. The promoted subset stays on the host's regular Inventory
        view; this page is the un-curated raw tree.

        For each tree, computes a diff against the previous snapshot
        (``previous_paths``) so the page can highlight what was added,
        removed or changed in the last import.
        """
        # pylint: disable=import-outside-toplevel
        from application.models.host_inventory_tree import HostInventoryTree
        obj_id = request.args.get('obj_id', '').strip()
        host = _host_in_user_scope(obj_id)
        if not host:
            flash('Host not found.', 'error')
            return redirect(url_for('.index_view'))
        trees = list(
            HostInventoryTree.objects(hostname=host.hostname).order_by('source')
        )
        tree_views = [_build_tree_view(tree) for tree in trees]
        return self.render(
            'admin/host_inventory_tree.html',
            host=host,
            tree_views=tree_views,
            cmdb_mode=app.config.get('CMDB_MODE', False),
        )

    @staticmethod
    def assets_of(host):
        """The assets a host is assigned to, for its details"""
        # pylint: disable=import-outside-toplevel
        from application.enterprise import has_feature
        from application.models.asset import Asset
        if not host.pk or not has_feature('assets'):
            return []
        return list(Asset.objects(hosts=host.pk).only(
            'name', 'asset_type', 'vendor', 'version', 'expires').order_by('name'))

    @expose('/relations_graph')
    def relations_graph(self):
        """Render the interactive Relations graph page for one host."""
        if not app.config.get('CMDB_MODE'):
            flash('Relations graph is only available in CMDB mode.', 'error')
            return redirect(url_for('.index_view'))
        obj_id = request.args.get('obj_id', '').strip()
        host = _host_in_user_scope(obj_id)
        if not host:
            flash('Host not found.', 'error')
            return redirect(url_for('.index_view'))
        return self.render(
            'admin/host_relations_graph.html',
            host=host,
            cmdb_mode=True,
        )

    @expose('/relations_graph_data')
    def relations_graph_data(self):  # pylint: disable=too-many-locals,too-many-branches
        """
        Return nodes/edges around `obj_id` as JSON for vis-network.

        Single hop in both directions: outgoing edges from the focus
        host plus inbound edges that point at it. The frontend can call
        this endpoint again with a neighbour id to expand the graph.
        """
        # pylint: disable=import-outside-toplevel
        from application.models.host import RELATION_TYPES, RELATION_INVERSE_LABEL
        from application.models.host_cleanup import relation_target
        if not app.config.get('CMDB_MODE'):
            return jsonify({'nodes': [], 'edges': []}), 403
        obj_id = request.args.get('obj_id', '').strip()
        focus = _host_in_user_scope(obj_id)
        if not focus:
            return jsonify({'nodes': [], 'edges': []})
        type_label = dict(RELATION_TYPES)

        def _node(h, is_focus=False):
            return {
                'id': str(h.pk),
                'label': h.hostname,
                'group': h.object_type or 'host',
                'is_focus': is_focus,
            }

        nodes = {str(focus.pk): _node(focus, is_focus=True)}
        edges = []
        for rel in (focus.relations or []):
            tgt = relation_target(rel)
            if not tgt or not host_in_scope(current_user, tgt):
                continue
            tgt_id = str(tgt.pk)
            nodes.setdefault(tgt_id, _node(tgt))
            edges.append({
                'from': str(focus.pk), 'to': tgt_id,
                'label': type_label.get(rel.type, rel.type),
                'arrows': 'to',
            })
        inbound = _scope_hosts_to_user(Host.objects(
            __raw__={'relations.target_host': focus.pk}
        )).only('hostname', 'object_type', 'relations')
        for src in inbound:
            src_id = str(src.pk)
            if src_id == str(focus.pk):
                continue
            nodes.setdefault(src_id, _node(src))
            for rel in (src.relations or []):
                rel_target = relation_target(rel)
                if rel_target and rel_target.pk == focus.pk:
                    edges.append({
                        'from': src_id, 'to': str(focus.pk),
                        'label': RELATION_INVERSE_LABEL.get(rel.type, rel.type),
                        'arrows': 'to',
                        'dashes': True,
                    })

        # Template links — opt-in via query param so the graph stays
        # uncluttered for users who don't care about template
        # provenance. A host points at the templates it uses; a
        # template points back at the hosts that consume it.
        if request.args.get('include_templates') == '1':
            if focus.object_type == 'template':
                consumers = _scope_hosts_to_user(
                    Host.objects(cmdb_templates=focus.pk)
                ).only('hostname', 'object_type')
                for c in consumers:
                    cid = str(c.pk)
                    nodes.setdefault(cid, _node(c))
                    edges.append({
                        'from': cid, 'to': str(focus.pk),
                        'label': 'template',
                        'arrows': 'to',
                        'kind': 'template',
                    })
            else:
                for tpl in (focus.cmdb_templates or []):
                    if not tpl:
                        continue
                    tid = str(tpl.pk)
                    nodes.setdefault(tid, _node(tpl))
                    edges.append({
                        'from': str(focus.pk), 'to': tid,
                        'label': 'template',
                        'arrows': 'to',
                        'kind': 'template',
                    })
        return jsonify({'nodes': list(nodes.values()), 'edges': edges})

    @expose('/debug')
    def debug(self):
        """Debug page of a host, see ``render_debug_page``."""
        return render_debug_page(self)


    # Bulk actions that only make sense when the syncer is in CMDB mode
    # (the host list is the primary place an admin mutates hosts by hand).
    # Filtered out via is_action_allowed() when CMDB_MODE is off so the
    # "With selected..." dropdown stays clean for import-only installs.
    _CMDB_ONLY_ACTIONS = frozenset({
        'copy_as_new', 'bulk_label_edit', 'set_template',
    })

    # ``DefaultModelView`` publishes these as properties so a read-only
    # user cannot write anywhere. They are data descriptors, so assigning
    # them per instance would raise — narrow them with a property here.
    # can_delete stays untouched: the host list's delete is a soft-delete
    # (archive via _SoftDeleteHostMixin), which is safe to allow even for
    # import-only installs.
    @property
    def can_create(self):
        """Hosts are only made by hand when the syncer is a CMDB."""
        return bool(app.config['CMDB_MODE']) and super().can_create

    @property
    def can_edit(self):
        """Same for editing one."""
        return bool(app.config['CMDB_MODE']) and super().can_edit

    def __init__(self, model, **kwargs):
        """
        Overwrite based on status
        """
        # Built here, not in the class body: it needs Flask-Admin's
        # mongoengine forms, which the unit tests stub out
        self.form_subdocuments = {**self.form_subdocuments,
                                  'relations': relations_form_config()}

        if not app.config['CMDB_MODE']:
            self.column_exclude_list = list(self.column_exclude_list) + [
                'cmdb_fields', 'cmdb_templates',
            ]
            self.column_details_list = [
                c for c in self.column_details_list if c != 'cmdb_templates'
            ]
            # The copy-row icon only makes sense when the user is
            # expected to create hosts by hand.
            self.column_extra_row_actions = [
                a for a in (self.column_extra_row_actions or [])
                if 'copy_as_new_form' not in getattr(a, 'url', '')
            ]
            self.column_formatters = dict(self.column_formatters)
            self.column_formatters_detail = dict(self.column_formatters_detail)
            self.column_labels = dict(self.column_labels)
            for col in _CMDB_ONLY_FIELDS:
                self.column_formatters.pop(col, None)
                self.column_formatters_detail.pop(col, None)
                self.column_labels.pop(col, None)
                if col not in self.column_exclude_list:
                    self.column_exclude_list.append(col)
            self.column_details_list = [
                c for c in self.column_details_list if c not in _CMDB_ONLY_FIELDS
            ]
            self.column_sortable_list = tuple(
                c for c in self.column_sortable_list if c not in _CMDB_ONLY_FIELDS
            )
            self.column_filters = tuple(
                f for f in self.column_filters
                if not isinstance(f, (FilterLifecycleState, FilterStale))
            )
            self.form_rules = _strip_cmdb_form_rules(
                list(self.form_rules), set(_CMDB_ONLY_FIELDS),
            )

        if app.config['LABEL_PREVIEW_DISABLED']:
            self.column_exclude_list.append('labels')

        super().__init__(model, **kwargs)

    def is_action_allowed(self, name):
        if name == 'checkmk_data_quality':
            # Writes nothing, so a read-only user with the right gets it too
            return current_user.has_right('checkmk') \
                or current_user.has_right('checkmk_data_quality')
        if (name in self._CMDB_ONLY_ACTIONS
                and not app.config.get('CMDB_MODE')):
            return False
        if name.startswith('lifecycle_') and not app.config.get('CMDB_MODE'):
            return False
        return super().is_action_allowed(name)

    def get_export_name(self, _export_type):  # pylint: disable=signature-differs
        """
        Generates a filename for exporting data based on the model name and current timestamp.

        Args:
            export_type: The type of export being performed (currently unused).

        Returns:
            str: A string representing the export filename in the format
                 '<ModelName>_<YYYYMMDDHHMM>.syncer_json'.
        """
        now = datetime.now()

        dt_str = now.strftime("%Y%m%d%H%M")
        return f"{self.model.__name__}_{dt_str}.syncer_json"

    @staticmethod
    def _search_scope_flags():
        """
        Read the two quick-search scope toggles. They only take effect
        while the search box is actually in use — an empty search keeps
        the host list a plain hosts-only list. Returns
        (include_objects, include_archive).
        """
        if not (request.args.get('search') or '').strip():
            return (False, False)
        return (
            request.args.get('inc_objects') == '1',
            request.args.get('inc_archive') == '1',
        )

    def get_query(self):
        """
        Limit to plain, non-archived hosts. When the quick-search scope
        toggles are active, widen to also include Objects and/or the
        Archive so a single search spans all of them; the per-row badge
        (see `_render_hostname_with_location`) then marks where each hit
        lies.
        """
        include_objects, include_archive = self._search_scope_flags()
        filters = {}
        if not include_objects:
            filters['is_object__ne'] = True
        if not include_archive:
            filters['deleted_at__exists'] = False
        return _scope_hosts_to_user(Host.objects(**filters))

    def get_one(self, id):  # pylint: disable=redefined-builtin
        """
        Resolve a single row across the full (user-scoped) Host set,
        independent of the list scope. Detail/edit links carry no search
        args, so an Object or archived row opened from a widened search
        would otherwise fall outside `get_query()` and 404.
        """
        return _scope_hosts_to_user(Host.objects).filter(pk=id).first()

    def scaffold_form(self):
        """Scaffold form with extra CMDB fields."""
        form_class = super().scaffold_form()
        form_class.labels_from_template = StaticTemplateLabelField()

        # Filter cmdb_templates to show only template objects
        if hasattr(form_class, 'cmdb_templates'):
            form_class.cmdb_templates.kwargs['queryset'] = assignable_templates()

        return form_class

    def edit_form(self, obj=None):
        """Build edit form with template labels and CMDB fields."""
        # Merge existing cmdb_fields with labels not yet in the list, then
        # sort alphabetically by name so the form renders in a predictable
        # order. The reorder is in-memory only — on_model_change persists
        # it along with any user edits.
        if obj is not None:
            merged = {
                entry.field_name: (entry.field_value or '')
                for entry in (obj.cmdb_fields or [])
                if getattr(entry, 'field_name', None)
            }
            for label_key, label_value in (obj.labels or {}).items():
                if label_key not in merged:
                    merged[label_key] = (
                        str(label_value) if label_value is not None else ''
                    )
            sorted_fields = []
            for key in sorted(merged.keys(), key=str.lower):
                field = CmdbField()
                field.field_name = key
                field.field_value = merged[key]
                sorted_fields.append(field)
            obj.cmdb_fields = sorted_fields

        form = super().edit_form(obj)
        if obj and hasattr(form, 'labels_from_template'):
            form.labels_from_template.object_data = obj

        if hasattr(form, 'cmdb_templates'):
            form.cmdb_templates.queryset = _template_field_queryset()

        if hasattr(form, 'source_account_name'):
            form.source_account_name.choices = _account_field_choices(
                getattr(obj, 'source_account_name', None) if obj else None)

        return form

    def get_form_field_type(self, field_name):
        """
        Dynamically determine the WTForms field type for a given field_name
        based on your configuration (e.g., app.config['CMDB_MODELS']).
        Returns a WTForms Field class.
        """
        field_type = get_cmdb_model_fields().get(field_name, {'type': 'string'})
        field_type = field_type.get('type', 'string')
        if field_type == 'boolean':
            return BooleanField
        return StringField

    def create_form(self, obj=None):
        """Build create form with template labels and CMDB fields."""
        form = super().create_form(obj)
        if hasattr(form, 'labels_from_template'):
            form.labels_from_template.object_data = obj
        if hasattr(form, 'cmdb_templates'):
            form.cmdb_templates.queryset = _template_field_queryset()
        if hasattr(form, 'source_account_name'):
            form.source_account_name.choices = _account_field_choices()
        return form

    def is_accessible(self):
        """ Overwrite """
        return current_user.is_authenticated and current_user.has_right('host')

    def on_model_delete(self, model):
        """
        Housekeeping on host deletion (called by the soft-delete mixin
        before the host transitions to archived).
        """
        release_folder_seat(model)


    def on_model_change(self, form, model, _is_created):
        """
        Model Changes when saved in GUI -> CMDB Mode
        """
        check_relation_targets(model)
        model.last_import_sync = datetime.utcnow()
        model.last_import_seen = datetime.utcnow()
        model.cache = {}
        # Account comes from the form's dropdown now (no longer forced to the
        # CMDB sentinel). Derive the id from the chosen name; keep the CMDB
        # sentinel id only when the CMDB account itself was picked.
        chosen_account = (model.source_account_name or '').strip()
        if chosen_account == CMDB_SOURCE_ACCOUNT_NAME:
            model.source_account_id = CMDB_SOURCE_ACCOUNT_ID
            # A CMDB-managed host (source sentinel) is authoritative: the lock
            # in Host.set_account makes it un-overwritable by any import. It is
            # curated in the CMDB, so keep it protected from autodelete too.
            model.no_autodelete = True
        elif chosen_account:
            account = Account.objects(name=chosen_account).first()
            model.source_account_id = str(account.id) if account else ''
            model.no_autodelete = True
        else:
            model.source_account_id = ''
            model.no_autodelete = True
        # Tag this label mutation as a manual edit so the history
        # rows carry the right origin + acting user in the Timeline.
        # pylint: disable=protected-access
        model._label_change_source = 'manual'
        model._label_change_user = getattr(current_user, 'email', None)
        # Hosts created/edited here are always of type 'host' — the form
        # field is hidden so the choice can't be accidentally changed.
        model.object_type = 'host'
        # Normalise the blank "no project" choice to an unset field.
        model.project = model.project or None
        model.cmdb_templates = form.cmdb_templates.data or []
        # The edit form renders every existing label (own + imported) into
        # cmdb_fields, so the submitted rows are the complete, authoritative
        # label set. Whatever the operator removed from the form is meant to
        # be deleted — do NOT merge the old labels back in here, or removed
        # rows would resurrect and labels could never be deleted in the UI.
        new_labels = _labels_from_cmdb_form(form.cmdb_fields.data)

        existing_labels = model.labels or {}

        # Hold back changes to APPROVAL_REQUIRED_LABELS until a second
        # operator approves them. enqueue_critical_label_changes() rolls
        # each contested key back to its old value inside `new_labels`,
        # so update_host below persists the safe subset only.
        # pylint: disable=import-outside-toplevel
        from application.views.field_approval import enqueue_critical_label_changes
        queued = enqueue_critical_label_changes(model, new_labels, existing_labels)
        if queued:
            flash(f'{queued} change(s) on protected fields are pending '
                  'approval and were not applied yet.', 'warning')

        model.update_host(new_labels)
        model.set_inventory_attributes('cmdb')

        _rebuild_cmdb_fields(model)

    list_template = 'admin/host_list.html'
    details_template = 'admin/host_details.html'
    edit_template = 'admin/host_edit.html'

    def render(self, template, **kwargs):
        """
        Supply the template choice list to the list view so the
        "Set Template" modal can render its <select> inline. Also
        pre-load the user's Saved Searches for this list path so the
        preset bar renders without a follow-up DB round-trip.
        """
        if template.endswith('host_list.html') or template.endswith('list.html'):
            kwargs.setdefault('set_template_choices', self.get_template_list())
            kwargs.setdefault('import_template_choices', list(_template_field_queryset()))
            kwargs.setdefault('assign_project_choices',
                              [p.name for p in Project.objects().order_by('name')])
            kwargs.setdefault('set_account_choices', _allowed_account_names())
            kwargs.setdefault('cmdb_account_name', CMDB_SOURCE_ACCOUNT_NAME)
            kwargs.setdefault('cmdb_mode', app.config.get('CMDB_MODE', False))
            # pylint: disable=import-outside-toplevel
            from application.views.saved_search import list_for_path
            kwargs.setdefault(
                'saved_searches', list_for_path(request.path),
            )
        return super().render(template, **kwargs)

    # `action_set_template` stays as a server-side fallback. The
    # modernized list view intercepts the action client-side and opens
    # a modal instead of redirecting to a separate page — see
    # admin/host_list.html. If JS is disabled the redirect path still
    # works.
    @action('set_template', 'Set Template', None)
    def action_set_template(self, ids):
        """
        Action to set CMDB template
        """
        url = url_for('.set_template_form', ids=','.join(ids),
                      return_to=request.referrer or '')
        return redirect(url)

    # Handled client-side like `set_template`: admin/host_list.html opens
    # the "Remove Template" modal, which posts to `process_template_removal`.
    @action('remove_template', 'Remove Template', None)
    def action_remove_template(self, ids):
        """
        Action to remove a CMDB template (modal only, needs JS)
        """
        del ids
        flash('Remove Template needs JavaScript enabled', 'error')
        return redirect(_safe_return_to(request.referrer))

    def _bulk_no_autodelete(self, ids, protect):
        """Set or clear No Autodelete on the selected hosts the user may see."""
        changed = 0
        for host in _scope_hosts_to_user(Host.objects(id__in=ids)):
            if bool(host.no_autodelete) != protect:
                host.no_autodelete = protect
                host.save()
                changed += 1
        state = 'set' if protect else 'cleared'
        flash(f'No Autodelete {state} on {changed} host(s).', 'success')
        return redirect(_safe_return_to(request.referrer))

    @action('autodelete_protect', 'Protect from Autodelete', None)
    def action_autodelete_protect(self, ids):
        """Set No Autodelete: an import never archives these hosts."""
        return self._bulk_no_autodelete(ids, True)

    @action('autodelete_allow', 'Allow Autodelete', None)
    def action_autodelete_allow(self, ids):
        """Clear No Autodelete."""
        return self._bulk_no_autodelete(ids, False)

    @action('assign_project', 'Assign Project', None)
    def action_assign_project(self, ids):
        """
        Assign (or clear) the Project of the selected hosts. This is a
        plain field update — the hosts stay untouched otherwise (no CMDB
        conversion). Exports that honour projects (currently the Checkmk
        host export) only push a project-assigned host to the accounts
        the project's account filter allows.
        """
        return redirect(url_for('.assign_project_form', ids=','.join(ids),
                                return_to=request.referrer or ''))

    @expose('/assign_project_form')
    def assign_project_form(self):
        """Render the project picker for the ids passed in the URL."""
        ids = [str(escape(i)) for i in request.args.get('ids', '').split(',') if i]
        projects = [p.name for p in Project.objects().order_by('name')]
        return render_template('admin/assign_project_form.html', ids=ids,
                               projects=projects,
                               return_to=_safe_return_to(request.args.get('return_to')))

    @expose('/process_project_assignment', methods=['POST'])
    def process_project_assignment(self):
        """
        Apply the picked project (or none) to every selected host.
        Deliberately a raw queryset update: assigning a project must not
        convert an imported host into a CMDB object (no source_account,
        no_autodelete or label side effects).
        """
        host_ids = [x for x in request.form.get('host_ids', '').split(',') if x.strip()]
        project_name = (request.form.get('project') or '').strip()
        return_to = _safe_return_to(request.form.get('return_to'))

        if project_name and \
                not Project.objects(name=project_name).first():
            flash(f"Project '{project_name}' not found", 'error')
            return redirect(return_to)

        updated = _scope_hosts_to_user(Host.objects(id__in=host_ids)).update(
            project=project_name or None)
        if project_name:
            flash(f"Assigned project '{project_name}' to {updated} host(s)",
                  'success')
        else:
            flash(f"Removed the project assignment from {updated} host(s)",
                  'success')
        return redirect(return_to)

    @action('redistribute_site_pool', 'Redistribute Site Pool',
            'Clear the Site Pool assignment on the selected hosts so they get '
            'a fresh, least-loaded site on the next export?')
    def action_redistribute_site_pool(self, ids):
        """
        Drop the sticky Checkmk Site Pool seat of the selected hosts. The
        seat is freed on its pool, the host's ``pool_site`` lock and its rule
        cache are cleared, so the next export reassigns the host to the currently least-loaded
        site of its pool. Hosts without a Site Pool assignment are skipped.
        """
        changed = 0
        for host in _scope_hosts_to_user(Host.objects(id__in=ids)):
            if release_host_site(host):
                changed += 1
        flash(f'Cleared the Site Pool assignment on {changed} host(s); they '
              f'will be reassigned to the least-loaded site on the next '
              f'export.', 'success')
        return redirect(request.referrer or url_for('.index_view'))

    @action('clear_shadow', 'Clear Shadow Source Data',
            'Remove the labels of the shadow source from the selected hosts?')
    def action_clear_shadow(self, ids):
        """Remove the shadow source labels of the selected hosts."""
        cleared = Host.clear_shadow_data(
            id__in=list(_scope_hosts_to_user(Host.objects(id__in=ids)).scalar('id')))
        flash(f'Shadow source data removed from {cleared} host(s).', 'success')
        return redirect(request.referrer or url_for('.index_view'))

    @action('checkmk_data_quality', 'Checkmk Data Quality', None)
    def action_checkmk_data_quality(self, ids):
        """
        Open the Checkmk Data Quality check with the selected hosts filled
        in: whether they exist in Checkmk, their host state and the state
        of their Check_MK service.
        """
        if not self.is_action_allowed('checkmk_data_quality'):
            abort(403)
        # pylint: disable-next=import-outside-toplevel
        from application.plugins.checkmk.views import data_quality_accounts
        hostnames = sorted(_scope_hosts_to_user(
            Host.objects(id__in=ids)).scalar('hostname'))
        return self.render('admin/checkmk_data_quality_hosts.html',
                           hostnames=hostnames,
                           accounts=data_quality_accounts(),
                           return_to=_safe_return_to(_referrer_path()))

    @action('set_account', 'Set Account', None)
    def action_set_account(self, ids):
        """
        Bulk-set the source account of the selected hosts. Users with a
        restricted account scope can only assign one of their own accounts.
        """
        return redirect(url_for('.set_account_form', ids=','.join(ids),
                                return_to=request.referrer or ''))

    @expose('/set_account_form')
    def set_account_form(self):
        """Render the account picker (scoped to the user's allowed accounts)."""
        ids = [str(escape(i)) for i in request.args.get('ids', '').split(',') if i]
        return self.render('admin/set_account_form.html', ids=ids,
                           accounts=_allowed_account_names(),
                           cmdb_account_name=CMDB_SOURCE_ACCOUNT_NAME,
                           return_to=_safe_return_to(request.args.get('return_to')))

    @expose('/process_set_account', methods=['POST'])
    def process_set_account(self):
        """
        Apply the picked account to every selected host. The chosen account
        must be within the user's allowed accounts, and — defence in depth —
        only hosts inside the user's scope are updated.
        """
        host_ids = [x for x in request.form.get('host_ids', '').split(',') if x.strip()]
        account_name = (request.form.get('account') or '').strip()
        return_to = _safe_return_to(request.form.get('return_to'))

        if not account_name:
            flash("No account selected", 'error')
            return redirect(return_to)
        # CMDB managed: hand the selected hosts over to the CMDB. The source
        # sentinel makes them authoritative — the lock in Host.set_account
        # keeps any import from overwriting them — and they are always
        # protected from autodelete, same as picking "cmdb" in the edit form.
        if account_name == CMDB_SOURCE_ACCOUNT_NAME:
            query = _scope_hosts_to_user(Host.objects(id__in=host_ids))
            # `SOURCE_ACCOUNT` is part of the cached export attributes,
            # so the cache has to go with the account change.
            updated = query.update(
                set__source_account_name=CMDB_SOURCE_ACCOUNT_NAME,
                set__source_account_id=CMDB_SOURCE_ACCOUNT_ID,
                set__no_autodelete=True,
                set__cache={},
                __raw__=log_push(f"Account: set to {CMDB_SOURCE_ACCOUNT_NAME}{_by_user()}"))
            flash(f"Set {updated} host(s) to CMDB managed", 'success')
            return redirect(return_to)
        if account_name not in _allowed_account_names():
            flash(f"Account '{account_name}' is not available to you", 'error')
            return redirect(return_to)
        # Look the account up directly — we only need its id and name, so we
        # must NOT go through get_account_by_name(), which also decrypts the
        # account password (and would blow up on an account whose secret was
        # encrypted with a different key).
        account = Account.objects(name=account_name, enabled=True).first()
        if not account:
            flash(f"Account '{account_name}' not found", 'error')
            return redirect(return_to)

        query = _scope_hosts_to_user(Host.objects(id__in=host_ids))
        updated = query.update(
            set__source_account_name=account.name,
            set__source_account_id=str(account.id),
            set__cache={},
            __raw__=log_push(f"Account: set to {account.name}{_by_user()}"))
        flash(f"Set account '{account_name}' on {updated} host(s)", 'success')
        return redirect(return_to)

    @action('bulk_label_edit', 'Bulk Edit Labels', None)
    def action_bulk_label_edit(self, ids):
        """
        Open the bulk label editor (add/remove/rename) for the
        selected hosts. The actual change is applied in bulk_label_process.
        """
        return redirect(url_for('.bulk_label_form', ids=','.join(ids),
                                return_to=request.referrer or ''))

    @action('copy_as_new', 'Copy as new', None)
    def action_copy_as_new(self, ids):
        """
        Clone one Host/Template into a new row. The user is prompted for
        the new hostname in a small modal — labels, cmdb_fields and
        cmdb_templates round-trip, timestamps and sync state are reset
        so the clone doesn't look like a recently-imported object.
        """
        if len(ids) != 1:
            flash('Copy as new requires exactly one selected row.', 'error')
            return redirect(url_for('.index_view'))
        return redirect(url_for('.copy_as_new_form', source_id=ids[0]))

    @expose('/copy_as_new_form')
    def copy_as_new_form(self):
        """Render the new-hostname modal for the copy-as-new action."""
        return _render_copy_as_new_form(self, 'Host')

    @expose('/copy_as_new_process', methods=['POST'])
    def copy_as_new_process(self):
        """Clone the source Host under the new hostname."""
        return _process_copy_as_new('Host')

    @expose('/bulk_label_form')
    def bulk_label_form(self):
        """Render the bulk label editor for the ids passed in the URL."""
        ids = [str(escape(i)) for i in request.args.get('ids', '').split(',') if i]
        return render_template('admin/bulk_label_form.html', ids=ids,
                               return_to=_safe_return_to(request.args.get('return_to')))

    @expose('/bulk_label_process', methods=['POST'])
    # pylint: disable-next=too-many-branches,too-many-locals,too-many-statements
    def bulk_label_process(self):
        """
        Apply an add / remove / rename label operation to every host in
        `host_ids`. Uses `update_host` so existing side-effects (log entry,
        last_import_sync bump, cache invalidation) still fire per host.
        """
        host_ids = [x for x in request.form.get('host_ids', '').split(',') if x]
        mode = request.form.get('mode', '')
        key = (request.form.get('label_key') or '').strip()
        value = (request.form.get('label_value') or '').strip()
        new_key = (request.form.get('new_key') or '').strip()

        if mode not in ('add', 'remove', 'rename') or not key:
            flash('Invalid bulk label request', 'error')
            return redirect(url_for('.index_view'))
        if mode == 'rename' and not new_key:
            flash('Rename needs a new key', 'error')
            return redirect(url_for('.index_view'))
        # Empty value in add-mode would silently overwrite an existing
        # value — the operator has to either type a value or pick remove.
        if mode == 'add' and not value:
            flash('Add mode requires a non-empty value '
                  '(use Remove mode to drop a label).', 'error')
            return redirect(url_for('.index_view'))

        changed = 0
        skipped = 0
        queued = 0
        user_email = getattr(current_user, 'email', None)
        # Fetch all selected hosts in one query instead of one round-trip
        # per id. Per-doc .save() stays — label-history signal handling
        # and update_host's import_seen/sync bumps need it.
        hosts = _scope_hosts_to_user(Host.objects(id__in=host_ids))
        for host in hosts:
            labels = dict(host.labels or {})
            before = dict(labels)
            if mode == 'add':
                labels[key] = value
            elif mode == 'remove':
                labels.pop(key, None)
            elif mode == 'rename':
                if key in labels:
                    labels[new_key] = labels.pop(key)
                else:
                    skipped += 1
                    continue

            # Defensive check: a bulk action must only touch the one key
            # the operator named. If anything else moved (e.g. an upstream
            # config quietly flattened a nested label), bail out instead
            # of writing the truncated dict back.
            expected_keys = set(before.keys())
            if mode == 'add':
                expected_keys.add(key)
            elif mode == 'remove':
                expected_keys.discard(key)
            elif mode == 'rename':
                expected_keys.discard(key)
                expected_keys.add(new_key)
            if set(labels.keys()) != expected_keys:
                logger.error(
                    "bulk_label_process aborted for %s: key drift "
                    "(before=%s, after=%s, mode=%s, key=%s)",
                    host.hostname, sorted(before.keys()),
                    sorted(labels.keys()), mode, key,
                )
                skipped += 1
                continue

            # Protected labels wait for a second operator, as in the form
            # pylint: disable-next=import-outside-toplevel
            from application.views.field_approval import enqueue_critical_label_changes
            queued += enqueue_critical_label_changes(host, labels, before)

            if labels != before:
                # Tag the change so the history shows "manual"
                # + the acting user in the Timeline, not "import".
                # pylint: disable=protected-access
                host._label_change_source = 'manual'
                host._label_change_user = user_email
                host.update_host(labels)
                host.save()
                changed += 1

        flash(
            f'Bulk label {mode}: updated {changed} host(s)'
            + (f', {skipped} skipped (key not present)' if skipped else ''),
            'success' if changed else 'warning',
        )
        if queued:
            flash(f'{queued} change(s) on protected fields are pending '
                  'approval and were not applied yet.', 'warning')
        return redirect(_safe_return_to(request.form.get('return_to')))


    @expose('/set_template_form')
    def set_template_form(self):
        """
        Custom form for template selection
        """
        ids = [str(escape(i)) for i in request.args.get('ids', '').split(',')]
        templates = self.get_template_list()

        return render_template('admin/set_template_form.html', ids=ids,
                               templates=templates,
                               return_to=_safe_return_to(request.args.get('return_to')))

    @expose('/process_template_assignment', methods=['POST'])
    def process_template_assignment(self):  # pylint: disable=too-many-locals
        """
        Process the template assignment
        """
        host_ids = request.form.get('host_ids', '').split(',')
        template_ids = [x for x in request.form.getlist('template_id') if x]

        return_to = _safe_return_to(request.form.get('return_to'))
        if not template_ids:
            flash('Please select a template', 'error')
            return redirect(return_to)

        try:
            # The ticked templates, in the order of the list
            found = {str(tpl.id): tpl for tpl in
                     _template_field_queryset().filter(id__in=template_ids)}
            templates = [found[x] for x in template_ids if x in found]
            if not templates:
                flash('Template not found', 'error')
                return redirect(return_to)

            # Single id__in fetch instead of one query per host. Per-doc
            # .save() is kept because mongoengine signals + update_host
            # side-effects need it.
            valid_ids = [hid for hid in host_ids if hid.strip()]
            hosts = list(_scope_hosts_to_user(Host.objects(id__in=valid_ids)))
            updated_count = 0
            actor_email = getattr(current_user, 'email', None)
            for host in hosts:
                # Append the templates the host does not have yet
                existing_ids = {t.id for t in host.cmdb_templates}
                for template in templates:
                    if template.id not in existing_ids:
                        host.cmdb_templates.append(template)
                        existing_ids.add(template.id)

                # The attributes depend on the templates. The host stays with
                # its source: an import has to keep updating it.
                host.cache = {}
                # Tag the label mutation so the history shows
                # who triggered the bulk action.
                host._label_change_source = 'manual'  # pylint: disable=protected-access
                host._label_change_user = actor_email  # pylint: disable=protected-access

                # Set Extra Fields from CMDB config
                cmdb_fields = get_cmdb_model_fields(host.object_type)

                # Start from any cmdb_fields the host already has, then
                # MERGE the host's existing labels back in — `update_host`
                # is a wholesale replacement and would otherwise drop
                # every imported (non-CMDB) label on the host.
                new_labels = {
                    x.field_name: x.field_value
                    for x in host.cmdb_fields
                    if x.field_value
                }
                for label_key, label_value in (host.labels or {}).items():
                    if label_key not in new_labels:
                        new_labels[label_key] = label_value

                # update_host counts as a sighting, but no import saw the host:
                # it must not look fresh to the stale detection.
                seen, synced = host.last_import_seen, host.last_import_sync
                host.update_host(new_labels)
                host.last_import_seen, host.last_import_sync = seen, synced
                host.set_inventory_attributes('cmdb')

                # Add missing CMDB fields based on configuration
                existing_field_names = {x.field_name for x in host.cmdb_fields}
                for cfg_key in cmdb_fields:
                    if cfg_key not in existing_field_names:
                        new_field = CmdbField()
                        new_field.field_name = cfg_key
                        host.cmdb_fields.append(new_field)

                host.save()
                updated_count += 1

            names = ', '.join(tpl.hostname for tpl in templates)
            flash(f'{names} applied to {updated_count} hosts', 'success')

        except Exception as e:  # pylint: disable=broad-exception-caught
            flash(f'Error applying template: {str(e)}', 'error')

        return redirect(return_to)

    @expose('/process_template_removal', methods=['POST'])
    def process_template_removal(self):
        """
        Take the ticked templates off every selected host. The other
        templates of a host stay; a host without them is left alone.
        """
        host_ids = [x for x in request.form.get('host_ids', '').split(',') if x.strip()]
        template_ids = [x for x in request.form.getlist('template_id') if x]
        return_to = _safe_return_to(request.form.get('return_to'))

        templates = list(_template_field_queryset().filter(id__in=template_ids)) \
            if template_ids else []
        if not templates:
            flash('Please select a template', 'error')
            return redirect(return_to)

        # Template values are merged into the cached export attributes,
        # so the cache has to go together with the assignment.
        changed = set()
        for template in sorted(templates, key=lambda tpl: tpl.hostname):
            hosts = _scope_hosts_to_user(
                Host.objects(id__in=host_ids, cmdb_templates=template.id))
            changed.update(hosts.scalar('id'))
            hosts.update(pull__cmdb_templates=template.id, set__cache={},
                         __raw__=log_push(f"Templates: -{template.hostname}{_by_user()}"))
        names = ', '.join(sorted(tpl.hostname for tpl in templates))
        flash(f"Removed {names} from {len(changed)} host(s)", 'success')
        return redirect(return_to)

    def get_template_list(self):
        """Get available CMDB templates for the action form"""
        try:
            return list(_template_field_queryset().order_by('hostname'))
        except Exception:  # pylint: disable=broad-exception-caught
            return []

    @expose('/csv')
    def export_csv(self):  # pylint: disable=too-many-locals
        """
        Export all hosts as CSV
        """
        if not current_user.is_authenticated or not current_user.has_right('host'):
            return Response("Unauthorized", status=401)


        try:
            config = Config.objects().first()
            export_labels = (
                config.export_labels_list
                if config and config.export_labels_list
                else []
            )
            export_inventory = (
                config.export_inventory_list
                if config and config.export_inventory_list
                else []
            )
        except Exception:  # pylint: disable=broad-exception-caught
            export_labels = []
            export_inventory = []

        # Create CSV string in memory
        output = io.StringIO()
        writer = csv.writer(output)

        # Write CSV header
        headers = [
            'hostname',
            'object_type',
            'lifecycle_state',
            'source_account_name',
            'folder',
            'last_import_seen',
            'last_import_sync',
            'no_autodelete'
        ]

        # Add configured label fields
        for label_field in export_labels:
            headers.append(f'label_{label_field}')

        # Add configured inventory fields
        for inventory_field in export_inventory:
            headers.append(f'inventory_{inventory_field}')

        writer.writerow(headers)

        # Honour the current list view's filters + search so the
        # exported CSV matches what the user sees on screen. We lean
        # on flask-admin's own filter parser (`_get_list_extra_args`)
        # and then apply filters + search via `get_query`, mirroring
        # the no-pagination branch of `get_list`.
        view_args = self._get_list_extra_args()
        hosts = self.get_query()
        if view_args.filters and self._filters:
            for flt, _flt_name, value in view_args.filters:
                flt_obj = self._filters[flt]
                hosts = flt_obj.apply(hosts, flt_obj.clean(value))
        if view_args.search:
            hosts = self._search(hosts, view_args.search)
        hosts = hosts.order_by('hostname')

        # Write host data
        for host in hosts:
            row = [
                host.hostname or '',
                host.object_type or '',
                host.lifecycle_state or 'active',
                host.source_account_name or '',
                host.folder or '',
                host.last_import_seen.strftime(
                    '%Y-%m-%d %H:%M:%S'
                ) if host.last_import_seen else '',
                host.last_import_sync.strftime(
                    '%Y-%m-%d %H:%M:%S'
                ) if host.last_import_sync else '',
                host.no_autodelete if host.no_autodelete is not None else ''
            ]

            # Add configured label values
            for label_field in export_labels:
                value = host.labels.get(label_field, '') if host.labels else ''
                row.append(value)

            # Add configured inventory values
            for inventory_field in export_inventory:
                value = host.inventory.get(inventory_field, '') if host.inventory else ''
                row.append(value)

            writer.writerow(row)

        # Create response with CSV content
        csv_content = output.getvalue()
        output.close()

        # Generate filename with timestamp
        now = datetime.now()
        filename = f"hosts_export_{now.strftime('%Y%m%d_%H%M%S')}.csv"

        response = Response(
            csv_content,
            mimetype='text/csv',
            headers={
                'Content-Disposition': f'attachment; filename="{filename}"'
            }
        )

        return response

    @staticmethod
    def _sniff_csv_dialect(text):
        """
        Guess the CSV delimiter (comma/semicolon/tab) from the first 4 KB
        so the various Export CSV flavours all parse; falls back to comma.
        """
        try:
            return csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
        except csv.Error:
            return csv.excel

    @staticmethod
    def _looks_like_csv(text):
        """
        A pasted blob is treated as CSV when its first non-empty line
        carries a delimiter (comma/semicolon/tab); otherwise it is a plain
        list of hostnames, one per line.
        """
        for line in text.splitlines():
            if line.strip():
                return any(sep in line for sep in (',', ';', '\t'))
        return False

    @classmethod
    def _csv_columns_and_rows(cls, text, has_header=True):
        """
        Parse CSV text into ``(columns, data_rows)`` where ``data_rows`` is
        a list of raw value lists. With ``has_header`` the first non-empty
        row supplies the column names; without it synthetic ``Column N``
        names are generated and every row counts as data — this is the
        "I forgot the header" escape hatch, so the first host is not eaten
        as column names.
        """
        dialect = cls._sniff_csv_dialect(text)
        raw_rows = [
            row for row in csv.reader(io.StringIO(text), dialect=dialect)
            if any((cell or '').strip() for cell in row)
        ]
        if not raw_rows:
            return [], []
        if has_header:
            columns = [(cell or '').strip() for cell in raw_rows[0]]
            data_rows = raw_rows[1:]
        else:
            width = max(len(row) for row in raw_rows)
            columns = [f'Column {i + 1}' for i in range(width)]
            data_rows = raw_rows
        return columns, data_rows

    @classmethod
    def _import_columns_and_rows(cls, text, has_header, import_format):
        """
        ``(columns, data_rows)`` of the previewed import text: CSV, or the
        rows of uploaded YAML files carried as JSON (``import_format``
        ``json``), where every key is a column.
        """
        if import_format == 'json':
            try:
                rows = json.loads(text or '[]')
            except ValueError:
                return [], []
            return rows_columns([row for row in rows if isinstance(row, dict)])
        return cls._csv_columns_and_rows(text, has_header)

    @staticmethod
    def _rows_as_dicts(columns, data_rows):
        """Zip each raw value row against ``columns`` into a row dict."""
        return [
            {columns[i]: (row[i] if i < len(row) else '')
             for i in range(len(columns))}
            for row in data_rows
        ]

    def _render_csv_preview(self, text, has_header, template_ids, return_to,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                            import_format='csv'):
        """
        Render the CSV import preview: parse the text into columns + sample
        rows and let the user pick which column holds the hostname before
        anything is created. Used for pasted text and uploaded files of "Add hosts".
        Up to EDITABLE_PREVIEW_ROWS rows the table is editable: values per
        host, added columns and a template per host. The account picker
        offers the accounts the user may assign. Flashes and redirects when
        the text is empty.
        """
        columns, data_rows = self._import_columns_and_rows(
            text, has_header, import_format)
        if not columns:
            return _preview_error('The import file is empty.', return_to)
        # Preselect a column literally named "hostname", else the first.
        hostname_column = next(
            (col for col in columns if col.strip().lower() == 'hostname'),
            columns[0],
        )
        editable = len(data_rows) <= EDITABLE_PREVIEW_ROWS
        # A read only preview shows only the first rows: the template per
        # column value needs the values of all of them.
        all_values = {} if editable else {
            col: sorted({row[idx] for row in data_rows if idx < len(row) and row[idx]})
            for idx, col in enumerate(columns)
        }
        return render_template(
            'admin/host_csv_import_preview.html',
            columns=columns,
            preview_rows=self._rows_as_dicts(
                columns, data_rows if editable else data_rows[:10]),
            row_count=len(data_rows),
            editable=editable,
            accounts=_import_account_choices(),
            hostname_column=hostname_column,
            has_header=has_header,
            csv_text=text,
            import_format=import_format,
            can_store_secrets=can_manage_secrets(current_user),
            secret_columns=suggested_secret_columns(columns, hostname_column),
            templates=list(_template_field_queryset()),
            template_ids=[str(tid) for tid in template_ids or []],
            take_over=request.form.get('take_over') == '1',
            return_to=return_to,
            all_values=all_values,
        )

    @staticmethod
    def _row_overlays(row, hostname_key):
        """
        Split a CSV/list row into ``(label_overlay, inventory_overlay)``.

        Every column that is not the hostname, ``folder``,
        ``lifecycle_state`` or an ``inventory_<name>`` column becomes a
        label: a ``label_<name>`` prefix is stripped (Export-CSV
        round-trip), any other header (``os``, ``env``, ...) keeps its own
        name so extra fields land as host labels. ``inventory_<name>``
        columns feed the inventory (``syncer_`` keys are protected).
        """
        reserved = {hostname_key.lower(), 'folder', 'lifecycle_state'}
        labels, inventory = {}, {}
        for col, value in row.items():
            if not col or value in (None, ''):
                continue
            low = col.lower()
            if low.startswith('inventory_'):
                key = col[len('inventory_'):]
                if not key.startswith('syncer_'):
                    inventory[key] = value
            elif low in reserved:
                continue
            elif low.startswith('label_'):
                labels[col[len('label_'):]] = value
            else:
                labels[col] = value
        return labels, inventory

    def _bulk_upsert_host(self, row, templates, actor_email,  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
                          hostname_key='hostname', on_saved=None, account=None,
                          take_over=False):
        """
        Create (or update) a single host from a CSV/list row using the
        same CMDB recipe as `on_model_change`. Returns True if a new host
        was created, False if an existing one was updated, None if the row
        carried no hostname. `hostname_key` names the column that holds the
        hostname (the user picks it on the CSV import preview). `label_<x>`
        / `inventory_<x>` columns map back onto labels/inventory; `folder`
        and a valid `lifecycle_state` pass through. `templates` are added
        to the host, its own templates stay. An existing host of another
        account only gets the templates, unless `take_over` moves it into
        `account`. Raises on a bad hostname/label key — the caller counts it.
        """
        lower = {key.lower(): value for key, value in row.items() if key}
        hostname = (lower.get(hostname_key.lower()) or '').strip()
        if not hostname:
            return None

        host = Host.get_host(hostname)
        is_new = host.id is None
        # An existing host outside the user's scope is not theirs to
        # overwrite (or to move into one of their accounts).
        if not is_new and not host_in_scope(current_user, host):
            raise ValueError(f'{hostname}: host is outside your scope')

        account_name, account_id = account or (CMDB_SOURCE_ACCOUNT_NAME,
                                               CMDB_SOURCE_ACCOUNT_ID)
        own_ids = [tmpl.id for tmpl in host.cmdb_templates]
        new_templates = [tmpl for tmpl in templates if tmpl.id not in own_ids]
        host.cmdb_templates.extend(new_templates)
        if not is_new and not take_over and host.source_account_name != account_name:
            # The host stays with its source: an import has to keep updating it.
            self._save_templates_only(host, bool(new_templates), on_saved)
            return False

        host.object_type = 'host'
        host.is_object = False
        host.source_account_id = account_id
        host.source_account_name = account_name
        host.no_autodelete = True
        host.cache = {}
        host.last_import_sync = datetime.utcnow()
        host.last_import_seen = datetime.utcnow()
        # Tag the label mutation so the Timeline shows who ran the import.
        host._label_change_source = 'manual'  # pylint: disable=protected-access
        host._label_change_user = actor_email  # pylint: disable=protected-access

        folder = (lower.get('folder') or '').strip()
        if folder:
            host.folder = folder
        state = (lower.get('lifecycle_state') or '').strip()
        if state in {choice[0] for choice in LIFECYCLE_STATES}:
            host.lifecycle_state = state

        # Merge existing cmdb_fields + labels, then overlay the row's
        # columns — update_host is a wholesale replacement.
        new_labels = {
            field.field_name: field.field_value
            for field in (host.cmdb_fields or [])
            if field.field_value
        }
        for label_key, label_value in (host.labels or {}).items():
            new_labels.setdefault(label_key, label_value)
        label_overlay, inventory_overlay = self._row_overlays(row, hostname_key)
        new_labels.update(label_overlay)

        host.update_host(new_labels)
        host.set_inventory_attributes('cmdb')
        host.inventory.update(inventory_overlay)

        # Mirror labels into editable cmdb_fields + add configured defaults,
        # matching on_model_change so the host stays fully editable.
        existing_field_names = {
            field.field_name for field in (host.cmdb_fields or [])
            if getattr(field, 'field_name', None)
        }
        for label_key, label_value in new_labels.items():
            if label_key not in existing_field_names:
                new_field = CmdbField()
                new_field.field_name = label_key
                new_field.field_value = str(label_value) if label_value is not None else ''
                host.cmdb_fields.append(new_field)
                existing_field_names.add(label_key)
        host.ensure_cmdb_default_fields()
        host.cmdb_fields = sorted(
            host.cmdb_fields or [],
            key=lambda f: (getattr(f, 'field_name', '') or '').lower(),
        )

        host.save()
        if on_saved is not None:
            on_saved(host)
        return is_new

    @staticmethod
    def _save_templates_only(host, changed, on_saved):
        """Save the added templates of an existing host, nothing else."""
        if changed:
            host.cache = {}
            host.save()
        if on_saved is not None:
            on_saved(host)

    @staticmethod
    def _row_templates(row, templates, default_templates):
        """
        The templates of a row: the ids under ROW_TEMPLATE_KEY (taken out of
        the row), else `default_templates`. Raises on an id the user may not
        assign.
        """
        row_ids = row.pop(ROW_TEMPLATE_KEY, None) or []
        if not isinstance(row_ids, list):
            row_ids = [row_ids]
        row_ids = [str(tid) for tid in row_ids if tid]
        for tid in row_ids:
            if tid not in templates:
                raise ValueError(f'template {tid} not allowed')
        return [templates[tid] for tid in row_ids] or default_templates

    @staticmethod
    def _store_row_secrets(host, secrets, counts):
        """Store a row's secrets for ``host``; counts ``[stored, refused]``."""
        stored, refused = store_row_secrets(current_user, host, secrets, 'GUI import')
        counts[0] += stored
        counts[1] += refused

    def _run_bulk_host_create(self, rows, template_ids, hostname_key='hostname',  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
                              secret_columns=(), account=None, take_over=False):
        """
        Apply `_bulk_upsert_host` to every row and flash a summary. A bad
        row is counted as skipped instead of aborting the whole batch.
        `hostname_key` names the column carrying the hostname, `account`
        the ``(name, id)`` every host gets. A row may name its own templates
        (a list of ids) under ROW_TEMPLATE_KEY, they replace `template_ids`
        for that row; only templates the user may assign count.
        """
        templates = {str(tmpl.id): tmpl for tmpl in _template_field_queryset()}
        template_ids = [str(tid) for tid in template_ids or [] if tid]
        default_templates = [templates[tid] for tid in template_ids if tid in templates]
        if len(default_templates) < len(template_ids):
            flash('A selected template was not found: hosts get only the others.',
                  'warning')

        created = updated = skipped = 0
        secret_counts = [0, 0]  # stored, refused
        errors = []
        actor_email = getattr(current_user, 'email', None)
        for row in rows:
            # Secret columns never become labels: they are taken out of the
            # row and land in the Secret Store once the host is saved.
            store_secrets = partial(self._store_row_secrets,
                                    secrets=split_secrets(row, secret_columns),
                                    counts=secret_counts)
            try:
                result = self._bulk_upsert_host(
                    row, self._row_templates(row, templates, default_templates),
                    actor_email, hostname_key,
                    on_saved=store_secrets, account=account, take_over=take_over)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                skipped += 1
                if len(errors) < 5:
                    errors.append(str(exc))
                continue
            if result is None:
                skipped += 1
            elif result:
                created += 1
            else:
                updated += 1

        summary = f'Import: {created} created, {updated} updated'
        if skipped:
            summary += f', {skipped} skipped'
        if secret_columns:
            summary += f', {secret_counts[0]} secret(s) stored'
        flash(summary, 'success' if (created or updated) else 'warning')
        if secret_counts[1]:
            flash(f'{secret_counts[1]} secret(s) not stored: the host is outside '
                  f'your scope.', 'error')
        for err in errors:
            flash(f'Row error: {err}', 'error')

    @classmethod
    def _pasted_import_text(cls, raw, paste_format='auto'):
        """
        ``(text, import_format)`` of pasted text for the preview. The format
        is picked on the Add hosts form: ``hosts`` (one hostname per line),
        ``csv``, ``yaml``, ``kv`` (a key/value list: ``key: value``,
        ``key=value`` or tab separated, hosts split by an empty line or
        ``---``) or ``auto``, which tells YAML, CSV and a host list apart.
        Raises ValueError with the message for the user.
        """
        if paste_format == 'auto':
            if looks_like_yaml(raw):
                paste_format = 'yaml'
            elif cls._looks_like_csv(raw):
                paste_format = 'csv'
            else:
                paste_format = 'hosts'
        if paste_format == 'yaml':
            return json.dumps(yaml_rows([('pasted text', raw)])), 'json'
        if paste_format == 'kv':
            return json.dumps(key_value_rows(raw)), 'json'
        if paste_format == 'csv':
            return raw, 'csv'
        rows = [{'hostname': line.strip()} for line in raw.splitlines() if line.strip()]
        return json.dumps(rows), 'json'

    @expose('/bulk_add', methods=['POST'])
    def bulk_add_process(self):
        """
        "Add hosts": pasted text (host list, CSV, YAML or key/value list)
        or uploaded CSV / YAML files. All of them go through the editable
        import preview, where values, templates and account are set before
        anything is created. CMDB mode only.
        """
        return_to = _safe_return_to(request.form.get('return_to'))
        if not app.config.get('CMDB_MODE'):
            flash('Adding hosts is only available in CMDB mode.', 'error')
            return redirect(return_to)
        if not current_user.is_authenticated or not current_user.has_right('host'):
            return Response("Unauthorized", status=401)

        raw = request.form.get('hosts_text', '') or ''
        uploads = [upload for upload in request.files.getlist('csv_file')
                   if upload and upload.filename]
        if raw.strip() and uploads:
            return _preview_error('Paste text or choose files, not both.', return_to)
        if not raw.strip() and not uploads:
            return _preview_error('Please paste hosts or choose a file.', return_to)

        # Everything goes through the preview: the user picks the hostname
        # column, the Secret Store columns and the account, and edits the
        # values per host before anything is created.
        try:
            if uploads:
                text, import_format = self._read_import_uploads(uploads)
            else:
                text, import_format = self._pasted_import_text(
                    raw, request.form.get('paste_format') or 'auto')
        except ValueError as exc:
            return _preview_error(str(exc), return_to)
        return self._render_csv_preview(
            text, True, request.form.getlist('template_id'), return_to,
            import_format=import_format)

    @staticmethod
    def _read_import_uploads(uploads):
        """
        ``(text, import_format)`` of the uploaded files: one CSV as it is,
        or one or more YAML files as JSON rows. Raises ValueError with the
        message for the user.
        """
        uploads = [upload for upload in uploads if upload and upload.filename]
        if not uploads:
            raise ValueError('Please choose a CSV or YAML file to import.')
        try:
            texts = [(upload.filename, upload.read().decode('utf-8-sig'))
                     for upload in uploads]
        except UnicodeDecodeError as exc:
            raise ValueError('Could not read the file: expected UTF-8 encoded text.') from exc
        if all(is_yaml_filename(name) for name, _text in texts):
            return json.dumps(yaml_rows(texts)), 'json'
        if len(texts) == 1:
            return texts[0][1], 'csv'
        raise ValueError('Several files can only be imported as YAML.')

    @expose('/csv_import', methods=['POST'])
    def csv_import(self):
        """
        Re-render the import preview when its header toggle changed: the
        already-read text comes back in a hidden field. Nothing is written
        here. CMDB mode only.
        """
        return_to = _safe_return_to(request.form.get('return_to'))
        if not app.config.get('CMDB_MODE'):
            flash('CSV import is only available in CMDB mode.', 'error')
            return redirect(return_to)
        if not current_user.is_authenticated or not current_user.has_right('host'):
            return Response("Unauthorized", status=401)

        return self._render_csv_preview(
            request.form.get('csv_text') or '', request.form.get('has_header') == '1',
            request.form.getlist('template_id'), return_to,
            import_format=request.form.get('import_format') or 'csv')

    @expose('/csv_import_run', methods=['POST'])
    def csv_import_run(self):
        """
        Step 2 of CSV import: create/update hosts from the previewed CSV,
        using the hostname column the user picked. CMDB mode only.
        """
        return_to = _safe_return_to(request.form.get('return_to'))
        if not app.config.get('CMDB_MODE'):
            flash('CSV import is only available in CMDB mode.', 'error')
            return redirect(return_to)
        if not current_user.is_authenticated or not current_user.has_right('host'):
            return Response("Unauthorized", status=401)

        text = request.form.get('csv_text') or ''
        has_header = request.form.get('has_header') == '1'
        hostname_column = request.form.get('hostname_column') or ''
        columns, data_rows = self._import_columns_and_rows(
            text, has_header, request.form.get('import_format') or 'csv')
        if not hostname_column or hostname_column not in columns:
            flash('Please choose which column holds the hostname.', 'error')
            return redirect(return_to)
        secret_columns = [col for col in request.form.getlist('secret_columns')
                          if col in columns and col != hostname_column]
        if secret_columns and not can_manage_secrets(current_user):
            flash('Storing secrets needs the Secret Store role.', 'error')
            return redirect(return_to)
        account = _import_account(request.form.get('account') or CMDB_SOURCE_ACCOUNT_NAME)
        if account is None:
            flash('You may not import into this account.', 'error')
            return redirect(return_to)

        rows = self._rows_as_dicts(columns, data_rows)
        try:
            template_map = json.loads(request.form.get('template_map') or '{}')
        except ValueError:
            template_map = {}
        if isinstance(template_map, dict):
            set_column_templates(
                rows, request.form.get('template_column') or '',
                request.form.get('template_split') == '1', template_map,
                request.form.getlist('template_id'))
        self._run_bulk_host_create(
            rows, request.form.getlist('template_id'),
            hostname_key=hostname_column,
            secret_columns=secret_columns,
            account=account,
            take_over=request.form.get('take_over') == '1',
        )
        return redirect(return_to)


class _PostRowAction(EndpointLinkRowAction):
    """A row action that changes data: a form with CSRF token, not a link."""

    def render(self, context, row_id, row):
        url = self._resolve_symbol(context, 'get_url')(self.endpoint)
        return Markup(
            f'<form class="icon" method="POST" action="{escape(url)}">'
            f'<input type="hidden" name="id" value="{escape(row_id)}">'
            f'<input type="hidden" name="csrf_token" value="{escape(generate_csrf())}">'
            f'<button type="submit" title="{escape(self.title or "")}">'
            f'<span class="{escape(self.icon_class)}"></span></button></form>')


def _restore_reason():
    """Who restores an archived host, for its log"""
    actor = getattr(current_user, 'email', None) or 'web UI'
    return f"restored via UI by {actor}"


class HostArchiveView(HostnameAndLabelSearchMixin, DefaultModelView):
    # pylint: disable=too-many-ancestors
    """
    Archive of soft-deleted hosts. Read-only by default; the only ways
    out are Restore (clears deleted_at, transitions back to active) and
    Hard-Delete (drops the row permanently).
    """
    can_create = False
    can_edit = False
    can_delete = False  # disable per-row delete; bulk action is gated
    can_export = False
    can_view_details = True
    can_set_page_size = True
    # Drop the inherited "Clone" row action (cloning a soft-deleted host
    # makes no sense) and offer a per-row Restore instead. Hard-Delete stays
    # a bulk action.
    column_extra_row_actions = [
        _PostRowAction("fa fa-undo", ".restore_row", title="Restore"),
    ]
    # Reachable in every mode: the host list's delete is a soft-delete
    # regardless of CMDB mode, so users always need the Archive to
    # restore or hard-delete what they removed.

    page_size = app.config['HOST_PAGESIZE']

    column_list = [
        'hostname',
        'object_type',
        'lifecycle_state',
        'source_account_name',
        'deleted_at',
        'delete_reason',
        'last_import_seen',
    ]
    column_details_list = column_list + ['labels', 'inventory', 'log']
    column_sortable_list = ('hostname', 'object_type', 'deleted_at',
                            'last_import_seen')

    column_formatters = {
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
        'deleted_at': _render_datetime,
        'last_import_seen': _render_datetime,
    }
    column_formatters_detail = {
        'object_type': _render_object_type_icon,
        'lifecycle_state': _render_lifecycle_state,
        'deleted_at': _render_datetime,
        'last_import_seen': _render_datetime,
        'labels': _render_labels_with_origin,
        'inventory': _render_inventory_grid,
        'log': _render_log_grid,
    }
    column_labels = {
        'object_type': 'Type',
        'source_account_name': 'Account',
        'lifecycle_state': 'Lifecycle',
        'deleted_at': 'Deleted At',
        'delete_reason': 'Reason',
    }

    column_filters = (
        FilterHostnameRegex(Host, 'Hostname'),
        FilterAccountRegex(Host, 'Account'),
        FilterObjectType(Host, 'Type'),
    )

    def get_query(self):
        # Previously this view filtered `is_object__ne=True`, which meant
        # soft-deleted CMDB objects and templates were invisible — there's
        # no other archive view for them, so they were unreachable. Drop
        # the type restriction; the new `object_type` column + filter let
        # users still narrow down to plain hosts when they want to.
        return _scope_hosts_to_user(Host.objects(deleted_at__exists=True))

    def get_one(self, id):  # pylint: disable=redefined-builtin
        """The details of an archived host, within the scope of the user."""
        return self.get_query().filter(pk=id).first()

    def is_accessible(self):
        """Holds both hosts and objects, and the role to delete them for good."""
        return current_user.is_authenticated and any(
            current_user.has_right(role) for role in ('host', 'objects', 'hard_delete'))

    @expose('/restore_row', methods=['POST'])
    def restore_row(self):
        """Restore a single archived host back to active (per-row action)."""
        host = self.get_query().filter(id=request.form.get('id')).first()
        if host and host.restore(reason=_restore_reason()):
            host.save()
            flash(f"Restored {host.hostname} to active.", 'success')
        elif host:
            flash("Host was not archived.", 'error')
        else:
            flash("Host not found.", 'error')
        return redirect(url_for('.index_view'))

    @action('restore', 'Restore', 'Restore the selected hosts to active?')
    def action_restore(self, ids):
        """Bring archived hosts back as active."""
        restored = 0
        reason = _restore_reason()
        for host in self.get_query().filter(id__in=ids):
            if host.restore(reason=reason):
                host.save()
                restored += 1
        flash(f'Restored {restored} host(s) to active.', 'success')
        return redirect(request.referrer or url_for('.index_view'))

    @action('hard_delete',
            'Hard Delete (irreversible)',
            'Permanently delete the selected hosts? This cannot be undone.')
    def action_hard_delete(self, ids):
        """Permanently drop archived hosts from the database."""
        if not current_user.has_right('hard_delete'):
            flash('Hard delete requires the "Permanently delete archived '
                  'objects" role.', 'error')
            return redirect(request.referrer or url_for('.index_view'))
        # Inventory trees, field approvals and inbound relations are
        # cleaned up by HostQuerySet.delete() — see
        # application/models/host_cleanup.py.
        deleted = self.get_query().filter(id__in=ids).delete()
        flash(f'Hard-deleted {deleted} host(s).', 'success')
        return redirect(request.referrer or url_for('.index_view'))
