"""
Objects API.

CRUD over hosts and per-host inventory data. Authenticated via
``@require_token`` — a user with ``api_roles = ['objects']`` (or
``'all'``) can call this namespace. Hosts are bound to an account on
create/update; inventory writes never auto-create hosts.
"""
from datetime import datetime
from mongoengine.errors import DoesNotExist

from flask import request, abort, g
from flask_restx import Namespace, Resource, reqparse, fields
from application import app
from application.api import (
    require_token, get_api_account_scope, get_api_template_ids,
    hostnames_in_scope, scope_host_query,
)
from application.models.host import (
    Host, HostError, RELATION_TYPES, RELATION_INVERSE_LABEL,
)
from application.models.host_cleanup import relation_target
from application.models.host_templates import host_in_template_scope
# @TODO pre_deletion method for Host so no import needed
from application.plugins.checkmk.models import CheckmkFolderPool

from application.helpers.get_account import get_account_by_name, AccountNotFoundError
from application.helpers.import_hostnames import import_hostnames
from application.helpers.mongo_keys import validate_mongo_key, validate_mongo_keys

API = Namespace(
    'objects',
    description='Read, create, update and delete host objects + inventory.',
)


def serialize_for_json(data):
    """
    Recursive function to convert datetime objects to ISO format strings
    to make the data JSON serializable
    """
    if isinstance(data, dict):
        return {key: serialize_for_json(value) for key, value in data.items()}
    if isinstance(data, list):
        return [serialize_for_json(item) for item in data]
    if isinstance(data, datetime):
        return data.strftime('%Y-%m-%dT%H:%M:%SZ')
    return data


def build_host_dict(host_obj):
    """
    Build dict of an object which will be returned
    """
    host_dict = {}
    host_dict['hostname'] = host_obj.hostname

    # Ensure all values in labels and inventory are JSON serializable
    host_dict['labels'] = serialize_for_json(host_obj.get_labels())
    host_dict['inventory'] = serialize_for_json(host_obj.get_inventory())

    last_seen = False
    if host_obj.last_import_seen:
        last_seen = host_obj.last_import_seen.strftime('%Y-%m-%dT%H:%M:%SZ')
    host_dict['last_seen'] = last_seen

    last_update = False
    if host_obj.last_import_sync:
        last_update = host_obj.last_import_sync.strftime('%Y-%m-%dT%H:%M:%SZ')
    host_dict['last_update'] = last_update

    return host_dict


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

HOST = API.model('host_object', {
    'account': fields.String(required=True,
                             description='Account name that owns the host. '
                                         'Must exist; an unknown account '
                                         'returns 400.'),
    'labels': fields.Raw(required=True,
                         description='Flat key/value attributes for the host. '
                                     'Empty object is valid.'),
    'merge_labels': fields.Boolean(default=False,
                                   description='Only add or update the given '
                                               'labels and keep all other '
                                               'labels of an existing host. '
                                               'Default replaces all labels.'),
})

HOST_BULK_ITEM = API.model('host_bulk_item', {
    'hostname': fields.String(required=True),
    'labels': fields.Raw(required=True,
                         description='Flat key/value attributes.'),
})

HOST_BULK = API.model('host_bulk', {
    'account': fields.String(required=True,
                             description='Account that owns every host '
                                         'in this batch.'),
    'objects': fields.List(fields.Nested(HOST_BULK_ITEM), required=True),
    'merge_labels': fields.Boolean(default=False,
                                   description='Only add or update the given '
                                               'labels and keep all other '
                                               'labels of an existing host. '
                                               'Default replaces all labels.'),
})

HOST_INVENTORY = API.model('inventory_object', {
    'key': fields.String(required=True,
                         description='Top-level inventory key '
                                     '(e.g. "checkmk", "netbox").'),
    'inventory': fields.Raw(required=True,
                            description='Nested inventory payload for *key*. '
                                        'Mongo-key constraints apply: no '
                                        'leading $ or dotted keys.'),
})

HOST_INVENTORY_BULK_ITEM = API.model('inventory_bulk_item', {
    'hostname': fields.String(required=True),
    'key': fields.String(required=True),
    'inventory': fields.Raw(required=True),
})

HOST_INVENTORY_BULK = API.model('inventory_bulk', {
    'inventories': fields.List(fields.Nested(HOST_INVENTORY_BULK_ITEM),
                               required=True),
})

HOST_RESPONSE = API.model('host_response', {
    'hostname': fields.String,
    'labels': fields.Raw(description='Resolved labels (datetimes serialized '
                                     'as ISO strings).'),
    'inventory': fields.Raw(description='Resolved inventory.'),
    'last_seen': fields.String(example='2026-04-26T17:55:00Z',
                               description='Last time this host was seen by '
                                           'an importer (ISO-8601 UTC), or '
                                           '``false`` if never imported.'),
    'last_update': fields.String(example='2026-04-26T17:55:00Z',
                                 description='Last time the host record was '
                                             'changed by an importer.'),
})

STATUS = API.model('status', {
    'status': fields.String(example='saved'),
})

HOST_SAVE_STATUS = API.model('host_save_status', {
    'status': fields.String(example='saved'),
    'hostnames': fields.List(fields.String,
                             description='Names the host was saved under, '
                                         'after the rewrite_hostname '
                                         'template of the account.'),
})

BULK_STATUS = API.model('bulk_status', {
    'status': fields.String(example='saved 12'),
    'not-saved': fields.List(fields.String,
                             description='Hostnames that were skipped — '
                                         'usually because the host is already '
                                         'bound to a different account.'),
})

INVENTORY_BULK_STATUS = API.model('inventory_bulk_status', {
    'status': fields.String(example='saved 12'),
    'not-found': fields.List(fields.String,
                             description='Hostnames that did not exist; '
                                         'inventory writes never auto-create '
                                         'a host.'),
})

ERROR = API.model('error', {
    'error': fields.String(description='Human-readable error message'),
})

LIST_LINKS = API.model('list_links', {
    'next': fields.String(description='URL of the next page; absent on the '
                                      'last page.'),
    'prev': fields.String(description='URL of the previous page.'),
})

LIST_RESPONSE = API.model('list_response', {
    'results': fields.List(fields.Nested(HOST_RESPONSE)),
    'start': fields.Integer(description='Echo of the start cursor.'),
    'limit': fields.Integer(description='Echo of the page size.'),
    'size': fields.Integer(description='Total number of host objects '
                                       '(non-objects only).'),
    '_links': fields.Nested(LIST_LINKS),
})

_RELATION_TYPE_VALUES = [t for t, _ in RELATION_TYPES]

RELATION_INPUT = API.model('relation_input', {
    'type': fields.String(required=True, enum=_RELATION_TYPE_VALUES,
                          description='Edge type. One of: '
                                      + ', '.join(_RELATION_TYPE_VALUES)),
    'target': fields.String(required=True,
                            description='Hostname of the target object.'),
    'source': fields.String(required=False, default='manual',
                            description='Free-form provenance tag '
                                        '(default "manual"). Stored on the '
                                        'edge so importers can later prune '
                                        'their own edges without touching '
                                        'manual ones.'),
})

RELATION_ITEM = API.model('relation_item', {
    'type': fields.String(description='Edge type code'),
    'type_label': fields.String(description='Human label for the type'),
    'target': fields.String(description='Target hostname'),
    'source': fields.String(description='Provenance tag (manual / import / …)'),
})

RELATIONS_RESPONSE = API.model('relations_response', {
    'hostname': fields.String,
    'outgoing': fields.List(fields.Nested(RELATION_ITEM)),
    'inbound': fields.List(fields.Nested(RELATION_ITEM)),
})


def _require_cmdb_mode():
    """Abort with 404 unless CMDB_MODE is enabled."""
    if not app.config.get('CMDB_MODE'):
        abort(404, 'CMDB_MODE is disabled on this install.')


def _save(host_obj):
    """Save a host, its log names the API user who changed it."""
    host_obj._label_change_user = g.get('api_username')  # pylint: disable=protected-access
    host_obj.save()


def _get_import_host(hostname):
    """
    The host an API import writes to. ``Host.get_host`` answers False for a
    name that is only whitespace, raise for it the way it does for a non string.
    """
    host_obj = Host.get_host(hostname)
    if not host_obj:
        raise HostError("Hostname is empty")
    return host_obj


def _bulk_write_host(hostname, labels, account_dict, scope, merge):
    """
    Write one host of a bulk call, True when it was saved. A host that
    is invalid, out of scope or bound to another account is skipped, so
    one of them does not take the rest of the list along. Invalid labels
    abort the whole call.
    """
    try:
        host_obj = _get_import_host(hostname)
    except HostError:
        return False
    if _write_blocked_by_scope(host_obj, scope):
        return False
    try:
        host_obj.update_host(labels, merge=merge)
    except ValueError as exc:
        abort(400, str(exc))
    try:
        do_save = host_obj.set_account(account_dict=account_dict)
    except HostError:
        do_save = False
    if do_save:
        _save(host_obj)
    return do_save


def _write_blocked_by_scope(host_obj, scope):
    """True when a restricted API user must not write to *host_obj*.

    Only existing hosts can be out of scope — a host this call is about to
    create belongs to nobody yet. An existing host bound to an account
    outside the scope must not be re-bound or edited (even if its own
    account is a master, which ``set_account`` would otherwise let win),
    and neither must one that carries none of the user's templates.
    """
    if not host_obj.id:
        return False
    if scope is not None and host_obj.source_account_name \
            and host_obj.source_account_name not in scope:
        return True
    return not host_in_template_scope(host_obj, get_api_template_ids())


def _host_in_scope(host, scope):
    """True if *host* is inside the API user's scope.

    ``scope`` is ``None`` for account-unrestricted users (every account
    visible) or a set of allowed account names — then the host's
    ``source_account_name`` must be one of them. The user's CMDB-template
    scope is applied on top of it: a template-restricted user only reaches
    hosts carrying one of their templates.
    """
    if scope is not None and host.source_account_name not in scope:
        return False
    return host_in_template_scope(host, get_api_template_ids())


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@API.route('/<hostname>')
@API.param('hostname', 'Host name (case-sensitive, must be a valid hostname).')
class HostDetailApi(Resource):
    """Single-host CRUD."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Resolved host attributes + inventory.', HOST_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'No host with that name exists.', ERROR)
    @require_token
    def get(self, hostname):
        """Return the labels, inventory and last-seen timestamps for *hostname*."""
        try:
            host = Host.objects.get(hostname=hostname)
            if not _host_in_scope(host, get_api_account_scope()):
                return {'error': "Host not found"}, 404
            return build_host_dict(host)
        except DoesNotExist:
            return {'error': "Host not found"}, 404

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(HOST, validate=True)
    @API.response(200, 'Host saved.', HOST_SAVE_STATUS)
    @API.response(400, 'Account unknown or label payload invalid.', ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(403, 'Host already bound to a different account.', STATUS)
    @require_token
    def post(self, hostname):
        """Create or update a host. Binds the host to the given account.

        Hosts already bound to a different account return ``403`` —
        re-binding is a privileged operation done from the admin UI.
        """
        req_json = request.json
        account = req_json['account']
        scope = get_api_account_scope()
        if scope is not None and account not in scope:
            abort(403, "Account not permitted for this API user")
        try:
            account_dict = get_account_by_name(account)
        except AccountNotFoundError:
            abort(400, "Account not found")
        labels = req_json['labels']
        # The account's rewrite_hostname applies like on an import, a
        # template rendering a list names several hosts.
        names = import_hostnames(hostname, account_dict, labels)
        for name in names:
            try:
                host_obj = _get_import_host(name)
            except HostError as exc:
                abort(400, str(exc))
            if _write_blocked_by_scope(host_obj, scope):
                return {'status': 'account_conflict'}, 403
            try:
                host_obj.update_host(labels,
                                     merge=req_json.get('merge_labels', False))
                do_save = host_obj.set_account(account_dict=account_dict)
            except (ValueError, HostError) as exc:
                abort(400, str(exc))
            if not do_save:
                return {'status': 'account_conflict'}, 403
            _save(host_obj)
        return {'status': 'saved', 'hostnames': names}, 200

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Host deleted.', STATUS)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'No host with that name exists.', STATUS)
    @require_token
    def delete(self, hostname):
        """Soft-delete the host (archive it, keeping it restorable). If it
        newly leaves an occupied Checkmk folder pool seat, the seat is freed."""
        host_obj = Host.get_host(hostname, create=False)
        scope = get_api_account_scope()
        if not host_obj or not _host_in_scope(host_obj, scope):
            return {'status': "not found"}, 404

        newly_archived = host_obj.soft_delete(reason='Deleted via API')
        if newly_archived and (folder := host_obj.folder):
            CheckmkFolderPool.free_seat_of_folder(folder)
        _save(host_obj)

        return {'status': "deleted"}, 200


@API.route('/bulk')
class HostDetailBulkApi(Resource):
    """Batched host create/update."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(HOST_BULK, validate=True)
    @API.response(200, 'Per-host save outcome. Hostnames that conflicted '
                       'with another account are listed in ``not-saved``.',
                  BULK_STATUS)
    @API.response(400, 'Account unknown or label payload invalid for an item.',
                  ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def post(self):
        """Create or update many hosts under a single account.

        Items that fail account binding are reported in ``not-saved`` —
        the rest are persisted; the call does not abort on per-item
        conflicts.
        """
        req_json = request.json
        count = 0
        account = req_json['account']
        scope = get_api_account_scope()
        if scope is not None and account not in scope:
            abort(403, "Account not permitted for this API user")
        try:
            account_dict = get_account_by_name(account)
        except AccountNotFoundError:
            abort(400, "Account not found")
        not_save = []
        for api_host in req_json['objects']:
            labels = api_host['labels']
            for hostname in import_hostnames(api_host['hostname'],
                                             account_dict, labels):
                if _bulk_write_host(hostname, labels, account_dict, scope,
                                    req_json.get('merge_labels', False)):
                    count += 1
                else:
                    not_save.append(hostname)

        status = f'saved {count}'
        status_code = 200

        return {'status': status, 'not-saved': not_save}, status_code


@API.route('/<hostname>/inventory')
@API.param('hostname', 'Existing host name. Inventory writes never '
                       'auto-create a host.')
class HostDetailInventoryApi(Resource):
    """Per-host inventory write."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(HOST_INVENTORY, validate=True)
    @API.response(200, 'Inventory saved.', STATUS)
    @API.response(400, 'Inventory key or payload rejected by Mongo-key rules.',
                  ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'Host does not exist; inventory writes never create one.',
                  STATUS)
    @require_token
    def post(self, hostname):
        """Replace the inventory section identified by ``key`` on *hostname*."""
        req_json = request.json
        key = req_json['key']
        inventory = req_json['inventory']
        # Inventory writes must not create hosts — that path has no account
        # binding or hostname validation. Host creation goes through the
        # primary /<hostname> endpoint which requires an account.
        host_obj = Host.get_host(hostname, create=False)
        if not host_obj or not _host_in_scope(host_obj, get_api_account_scope()):
            return {'status': 'not found'}, 404
        try:
            host_obj.update_inventory(key, inventory)
        except ValueError as exc:
            abort(400, str(exc))
        _save(host_obj)
        status = 'saved'
        status_code = 200

        return {'status': status}, status_code


@API.route('/bulk/inventory')
class HostDetailInventoryBulkApi(Resource):
    """Batched inventory write."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(HOST_INVENTORY_BULK, validate=True)
    @API.response(200, 'Per-host outcome. Unknown hostnames are returned in '
                       '``not-found``; the rest are saved.',
                  INVENTORY_BULK_STATUS)
    @API.response(400, 'A key or inventory payload was rejected. Items are '
                       'pre-validated, so the call aborts before any save.',
                  ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def post(self):
        """Replace inventory sections on many hosts in one call.

        Every payload item is validated upfront; one bad key aborts the
        whole batch so partial writes can't leave the DB inconsistent.
        Unknown hostnames are not an error — they're collected and
        returned in ``not-found``.
        """
        req_json = request.json
        # Pre-validate every item so a bad key later in the payload cannot
        # leave earlier items already persisted. Model-level validation
        # still runs per update; this pre-pass just moves the failure
        # upstream of any save().
        for inv in req_json['inventories']:
            try:
                validate_mongo_key(inv['key'], "inventory")
                validate_mongo_keys(inv['inventory'], "inventory")
            except ValueError as exc:
                abort(400, str(exc))
        count = 0
        not_found = []
        scope = get_api_account_scope()
        for inv in req_json['inventories']:
            hostname = inv['hostname']
            key = inv['key']
            inventory = inv['inventory']
            # See single-host variant: no implicit host creation here.
            # Out-of-scope hosts are reported as not-found, never revealed.
            host_obj = Host.get_host(hostname, create=False)
            if not host_obj or not _host_in_scope(host_obj, scope):
                not_found.append(hostname)
                continue
            host_obj.update_inventory(key, inventory)
            _save(host_obj)
            count += 1
        status = f'saved {count}'
        status_code = 200

        return {'status': status, 'not-found': not_found}, status_code


parser = reqparse.RequestParser()
parser.add_argument('start', type=int, help='Pagination start')
parser.add_argument('limit', type=int, help='Pagination limit')


MAX_PAGE_LIMIT = 10000


@API.route('/all')
@API.param('start', 'Zero-based page offset. Default ``0``.', type='integer')
@API.param('limit', 'Page size, max items returned per call. Default ``100``,'
                    f' max ``{MAX_PAGE_LIMIT}``.',
           type='integer')
class HostDetailListApi(Resource):
    """Paginated listing of every host."""

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'A page of host objects plus pagination links.',
                  LIST_RESPONSE)
    @API.response(400, 'Pagination params not numeric, negative, limit zero '
                       f'or limit above {MAX_PAGE_LIMIT}.', ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @require_token
    def get(self):
        """List every host (objects excluded), with cursor-style pagination.

        The response carries ``_links.next`` / ``_links.prev`` URLs you
        can follow until ``next`` is absent.
        """
        results = []
        try:
            start = int(request.args.get('start', 0))
            limit = int(request.args.get('limit', 100))
        except (TypeError, ValueError):
            abort(400, "start and limit must be integers")
        if start < 0 or limit < 0:
            abort(400, "start and limit must be non-negative")
        if limit == 0:
            # A page of nothing would hand out a next link to itself forever.
            abort(400, "limit must be at least 1")
        if limit > MAX_PAGE_LIMIT:
            abort(400, f"limit must be <= {MAX_PAGE_LIMIT}")
        end = start+limit

        db_objecs = scope_host_query(Host.objects(is_object__ne=True)).order_by('id')
        total = db_objecs.count()
        for host in db_objecs[start:end]:
            results.append(build_host_dict(host))

        prev_start = max(start-limit, 0)
        links = {
            'next': f'/api/v1/objects/all?limit={limit}&start={end}',
            'prev': f'/api/v1/objects/all?limit={limit}&start={prev_start}',
        }
        if end >= total:
            del links['next']
        return {
            'results': results,
            'start': start,
            'limit': limit,
            'size': total,
            '_links': links,
        }


@API.route('/<hostname>/relations')
@API.param('hostname', 'Existing host name. CMDB_MODE only.')
class HostRelationsApi(Resource):
    """
    Read, add or remove typed Host relations.

    Only available when ``CMDB_MODE`` is True. Outgoing edges live on
    the source host; inbound edges are computed via a Mongo query and
    are read-only on this endpoint (mutate them on the source host).
    """

    @staticmethod
    def _serialize_outgoing(host):
        type_label = dict(RELATION_TYPES)
        out = []
        for rel in (host.relations or []):
            target = relation_target(rel)
            if not target:
                continue
            out.append({
                'type': rel.type,
                'type_label': type_label.get(rel.type, rel.type),
                'target': target.hostname,
                'source': rel.source or '',
            })
        return out

    @staticmethod
    def _serialize_inbound(host):
        if not host.pk:
            return []
        out = []
        sources = Host.objects(__raw__={'relations.target_host': host.pk}).only(
            'hostname', 'relations'
        )
        for src in sources:
            for rel in (src.relations or []):
                target = relation_target(rel)
                if target and target.pk == host.pk:
                    out.append({
                        'type': rel.type,
                        'type_label': RELATION_INVERSE_LABEL.get(rel.type,
                                                                 rel.type),
                        'target': src.hostname,
                        'source': rel.source or '',
                    })
        return out

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.response(200, 'Outgoing and inbound edges for this host.',
                  RELATIONS_RESPONSE)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'Host not found or CMDB_MODE disabled.', ERROR)
    @require_token
    def get(self, hostname):
        """List outgoing + inbound relations for *hostname*."""
        _require_cmdb_mode()
        scope = get_api_account_scope()
        try:
            host = Host.objects.get(hostname=hostname)
        except DoesNotExist:
            return {'error': 'Host not found'}, 404
        if not _host_in_scope(host, scope):
            return {'error': 'Host not found'}, 404
        outgoing = self._serialize_outgoing(host)
        inbound = self._serialize_inbound(host)
        if scope is not None:
            # Never surface related hosts the user is not allowed to see.
            referenced = {r['target'] for r in outgoing} | {r['target'] for r in inbound}
            visible = hostnames_in_scope(referenced, scope)
            outgoing = [r for r in outgoing if r['target'] in visible]
            inbound = [r for r in inbound if r['target'] in visible]
        return {
            'hostname': hostname,
            'outgoing': outgoing,
            'inbound': inbound,
        }

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(RELATION_INPUT, validate=True)
    @API.response(200, 'Relation added (or no-op if it already existed).',
                  STATUS)
    @API.response(400, 'Unknown relation type or self-edge.', ERROR)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'Source or target host not found, or CMDB_MODE off.',
                  ERROR)
    @require_token
    def post(self, hostname):
        """Add a relation from *hostname* to ``target``."""
        _require_cmdb_mode()
        scope = get_api_account_scope()
        body = request.json or {}
        target_name = body.get('target')
        rtype = body.get('type')
        rsource = body.get('source') or 'manual'
        try:
            host = Host.objects.get(hostname=hostname)
            target = Host.objects.get(hostname=target_name)
        except DoesNotExist:
            return {'error': 'Host or target not found'}, 404
        # Both endpoints of the edge must be inside the user's scope.
        if not _host_in_scope(host, scope) or not _host_in_scope(target, scope):
            return {'error': 'Host or target not found'}, 404
        try:
            added = host.add_relation(target, rtype, source=rsource)
        except HostError as exc:
            abort(400, str(exc))
        if added:
            _save(host)
            return {'status': 'added'}, 200
        return {'status': 'unchanged'}, 200

    @API.doc(security=['basicAuth', 'apiToken'])
    @API.expect(RELATION_INPUT, validate=True)
    @API.response(200, 'Relation removed (or no-op if it never existed).',
                  STATUS)
    @API.response(401, 'Authentication failed', ERROR)
    @API.response(404, 'Source or target host not found, or CMDB_MODE off.',
                  ERROR)
    @require_token
    def delete(self, hostname):
        """Remove the relation ``(type, target)`` from *hostname*."""
        _require_cmdb_mode()
        scope = get_api_account_scope()
        body = request.json or {}
        target_name = body.get('target')
        rtype = body.get('type')
        try:
            host = Host.objects.get(hostname=hostname)
            target = Host.objects.get(hostname=target_name)
        except DoesNotExist:
            return {'error': 'Host or target not found'}, 404
        if not _host_in_scope(host, scope) or not _host_in_scope(target, scope):
            return {'error': 'Host or target not found'}, 404
        if host.remove_relation(target, rtype):
            _save(host)
            return {'status': 'removed'}, 200
        return {'status': 'unchanged'}, 200
