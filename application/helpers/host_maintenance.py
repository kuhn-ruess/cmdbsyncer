"""
Host maintenance helpers.

Bulk operations over the whole host collection that are shared between the
CLI (`sys` commands) and the web UI (Data Quality dashboard), kept out of the
already large Host model module.
"""
from mongoengine.errors import NotUniqueError

from application.models.field_approval import FieldApproval
from application.models.host import Host
from application.models.host_change_log import log_push
from application.models.host_inventory_tree import HostInventoryTree


def _rename_inventory_trees(old, new):
    """
    Move the inventory trees of a renamed host. A tree the new name already
    has for that source stays, the old one is then an orphan like any other.
    """
    for tree in HostInventoryTree.objects(hostname=old).only('source'):
        try:
            HostInventoryTree.objects(id=tree.id).update(set__hostname=new)
        except NotUniqueError:
            pass


def lowercase_all_hostnames(apply=False):
    """
    Rename hosts that have uppercase letters in their name to lowercase.

    Templates are left alone (their name is an identifier, not a hostname).
    A host is reported as a *collision* and skipped when its lowercase name is
    already taken by another host, since the hostname is unique — this includes
    archived hosts, which keep occupying their name.

    Plans only by default; pass ``apply=True`` to write the renames. Returns a
    summary dict with ``renamed`` (list of ``{'old','new','archived'}``),
    ``collisions`` (list of ``{'old','target','archived','target_archived'}``),
    ``total`` (number of hosts inspected) and ``archived`` (how many of the
    affected hosts sit in the archive). Whether a host — or the name blocking
    it — is archived is what usually explains a surprising result, so every
    entry carries that flag instead of only the plain names.
    """
    archived_by_name = {
        host.hostname: host.deleted_at is not None
        for host in Host.objects(object_type__ne='template')
        .only('hostname', 'deleted_at')
    }
    existing = set(archived_by_name)
    renamed = []
    collisions = []
    planned = set()
    # Deterministic order so the same host always wins a collision.
    for name in sorted(existing):
        lower = name.lower()
        if name == lower:
            continue
        if lower in existing or lower in planned:
            collisions.append({
                'old': name,
                'target': lower,
                'archived': archived_by_name.get(name, False),
                'target_archived': archived_by_name.get(lower, False),
            })
            continue
        planned.add(lower)
        renamed.append({
            'old': name,
            'new': lower,
            'archived': archived_by_name.get(name, False),
        })

    if apply:
        for pair in list(renamed):
            try:
                # The cached rule results still carry the old HOSTNAME.
                Host.objects(hostname=pair['old']).update(
                    set__hostname=pair['new'], set__cache={},
                    __raw__=log_push(f"Hostname: {pair['old']} -> {pair['new']}"))
            except NotUniqueError:
                # Lost a race against a concurrent create/rename.
                renamed.remove(pair)
                collisions.append({
                    'old': pair['old'],
                    'target': pair['new'],
                    'archived': pair['archived'],
                    'target_archived': archived_by_name.get(pair['new'], False),
                })
                continue
            # Both are keyed by hostname: left behind they count as orphans,
            # and the next maintenance removes the tree and rejects the approval.
            _rename_inventory_trees(pair['old'], pair['new'])
            FieldApproval.objects(hostname=pair['old']).update(
                set__hostname=pair['new'])

    return {
        'renamed': renamed,
        'collisions': collisions,
        'total': len(existing),
        'archived': sum(1 for entry in renamed + collisions
                        if entry['archived']),
        'applied': apply,
    }


def _label_is_empty(value):
    """A label without a usable value: None, blank text or an empty container."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ''
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) == 0
    return False


def _first_template_value(templates, key):
    """(found, value) of the first assigned template that provides ``key``."""
    for template in templates:
        labels = template.labels or {}
        if key in labels:
            return True, labels[key]
    return False, None


def _redundant_template_labels(host):
    """
    Host labels an assigned template provides with the same plain value.
    A Jinja value may render differently, so it never counts as the same.
    """
    templates = list(host.cmdb_templates or [])
    keys = []
    for key, value in (host.labels or {}).items():
        found, tmpl_value = _first_template_value(templates, key)
        if not found or (isinstance(tmpl_value, str) and '{{' in tmpl_value):
            continue
        if tmpl_value == value:
            keys.append(key)
    return keys


def _matches(key, name, mode):
    """Exact name or prefix, upper and lower case ignored."""
    key, name = key.lower(), name.lower()
    return key.startswith(name) if mode == 'prefix' else key == name


def _remove_keys(field, plan, apply):
    """
    Drop the planned keys of ``field`` (labels or inventory). They feed the
    attribute cache, so that goes as well.
    """
    if apply:
        for host, keys in plan:
            kept = {key: value for key, value in (getattr(host, field) or {}).items()
                    if key not in keys}
            label = 'Label Change' if field == 'labels' else 'Inventory Change'
            removed = ','.join(f"removed {key}" for key in keys)
            host.update(**{f'set__{field}': kept, 'set__cache': {}},
                        __raw__=log_push(f"{label}: {removed}"))
    return [{'hostname': host.hostname, 'keys': keys,
             'archived': host.deleted_at is not None} for host, keys in plan]


def remove_empty_labels(apply=False):
    """
    Labels with an empty value on any host but templates. Plans only unless
    ``apply``; returns one entry per host with the keys removed.
    """
    plan = []
    for host in Host.objects(object_type__ne='template'):
        keys = [key for key, value in (host.labels or {}).items()
                if _label_is_empty(value)]
        if keys:
            plan.append((host, keys))
    return _remove_keys('labels', plan, apply)


def remove_template_labels(apply=False):
    """
    Host labels that an assigned CMDB template provides with the same value,
    so removing them changes no attribute. Plans only unless ``apply``.
    """
    plan = []
    for host in Host.objects(object_type__ne='template', cmdb_templates__ne=[]):
        keys = _redundant_template_labels(host)
        if keys:
            plan.append((host, keys))
    return _remove_keys('labels', plan, apply)


def remove_attribute(field, name, mode='exact', apply=False):
    """
    Remove a label or inventory attribute (``field`` labels or inventory)
    from every host but templates, by exact name or by prefix. Plans only
    unless ``apply``.
    """
    if field not in ('labels', 'inventory') or not name:
        raise ValueError("Pick labels or inventory and give a name")
    plan = []
    for host in Host.objects(object_type__ne='template'):
        keys = [key for key in (getattr(host, field) or {}) if _matches(key, name, mode)]
        if keys:
            plan.append((host, keys))
    return _remove_keys(field, plan, apply)
