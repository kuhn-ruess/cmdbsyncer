"""
CMDB template matching

A CMDB template is a Host document with `object_type='template'`. A
template with conditions goes to every host they match and comes off a
host that stops matching: on every save of a host
(`apply_condition_templates_on_save`) and of the template
(`start_condition_sync`, in the background). A template without conditions is only
assigned by hand or by an import account.
"""
from application.models.host_change_log import log_push


def parse_cmdb_match(cmdb_match):
    """
    Split a template's `cmdb_match` pattern into its label key and
    value. Whitespace around the colon is stripped.

    Returns:
        tuple|None: (key, value), or None if the pattern is unusable.
    """
    if not cmdb_match or ':' not in cmdb_match:
        return None
    key, value = cmdb_match.split(':', 1)
    key, value = key.strip(), value.strip()
    if not key:
        return None
    return key, value


def active_templates(host, cache=None):
    """
    The templates a host carries that still contribute something. An
    archived (soft-deleted) template keeps its assignment so a restore
    brings it back, but it must not feed an export or be presented as
    contributing in the meantime.

    ``cache`` is a dict the caller keeps over a run of many hosts. Reading
    ``host.cmdb_templates`` loads the template documents from the
    database for every single host; with the cache each template is
    loaded once.

    The higher ``template_priority`` comes first and so wins an attribute
    several templates set; equal priorities keep the assignment order.

    Returns:
        list: the host's non-archived templates.
    """
    if cache is None:
        templates = host.cmdb_templates or []
    else:
        templates = _cached_templates(host, cache)
    return sorted((tmpl for tmpl in templates if not getattr(tmpl, 'deleted_at', None)),
                  key=lambda tmpl: -(getattr(tmpl, 'template_priority', 0) or 0))


def _cached_templates(host, cache):
    """
    The templates of ``host`` out of ``cache`` (template id -> template),
    the missing ones loaded with one query. Reads the references as
    stored, so the host does not load them itself.
    """
    raw = getattr(host, '_data', None)
    if not isinstance(raw, dict):
        return host.cmdb_templates or []
    template_ids = []
    for ref in raw.get('cmdb_templates') or []:
        # A DBRef as loaded, or a template document once assigned/read
        template_id = getattr(ref, 'pk', None) or getattr(ref, 'id', None)
        if template_id is None:
            return host.cmdb_templates or []
        template_ids.append(template_id)
    missing = [tid for tid in template_ids if tid not in cache]
    if missing:
        # pylint: disable-next=import-outside-toplevel,cyclic-import
        from application.models.host import Host
        for template in Host.objects(pk__in=missing):
            cache[template.pk] = template
        for template_id in missing:
            # A deleted template: nothing to contribute
            cache.setdefault(template_id, None)
    return [cache[tid] for tid in template_ids if cache[tid] is not None]


def template_labels(template):
    """
    The labels of a template, without spaces around keys and values: they
    come from imports and older forms, and ' group' would be an attribute
    of its own.
    """
    return {str(key).strip(): value.strip() if isinstance(value, str) else value
            for key, value in (template.labels or {}).items()}


def merged_attribute_keys():
    """
    The attribute keys configured as merged in the System Config.

    A merged attribute collects the values of every CMDB template a
    host carries — comma separated, appended to the host's own value —
    instead of the first template providing it winning and the rest
    being dropped. Everything not listed keeps that default.

    Configured centrally on purpose: which attributes are lists is a
    property of the attribute, not of a single template, so no template
    edit can change how another template behaves.

    Returns:
        set: the configured attribute keys, empty when nothing is set.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.config import Config
    config = Config.objects().first()
    return set(config.merge_attributes or []) if config else set()


def merge_attribute_values(current, addition):
    """
    Comma-join two values of a merged attribute. Both sides may
    already be comma-separated lists; the parts keep their order and
    duplicates are dropped, so a value cannot grow just because two
    templates carry the same entry.

    Returns:
        str: the merged, comma-separated value.
    """
    parts = []
    for chunk in (current, addition):
        if chunk is None:
            continue
        for part in str(chunk).split(','):
            part = part.strip()
            if part and part not in parts:
                parts.append(part)
    return ','.join(parts)


def get_template(template_name):
    """
    Look up an assignable CMDB template by name.

    Returns:
        Host|None: the template document, or None when there is no active
        template of that name.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    return Host.objects(hostname=template_name, object_type='template',
                        deleted_at__exists=False).first()


def assignable_templates(template_names=None):
    """
    Queryset of the active CMDB templates, ordered by name, optionally narrowed to
    ``template_names`` — the allowlist of a template-restricted user
    (``User.template_scope()``). ``None`` means unrestricted.

    Returns:
        QuerySet: the templates the caller may see and assign.
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    query = Host.objects(object_type='template', deleted_at__exists=False)
    if template_names is not None:
        query = query.filter(hostname__in=list(template_names))
    return query.order_by('hostname')


def template_ids_for_names(template_names):
    """
    Ids of the active templates carrying one of ``template_names``.

    Returns:
        set: the template ids, empty when none of the names exists (a
        scope naming only deleted templates therefore matches no host).
    """
    return set(assignable_templates(template_names).only('id').scalar('id'))


def scope_hosts_to_templates(queryset, template_names):
    """
    Restrict a Host queryset to hosts carrying one of ``template_names``.
    ``None`` leaves the queryset untouched (unrestricted user).

    Returns:
        QuerySet: the scoped queryset.
    """
    if template_names is None:
        return queryset
    return queryset.filter(
        cmdb_templates__in=list(template_ids_for_names(template_names)))


def host_in_template_scope(host, template_ids):
    """
    True when ``host`` carries one of ``template_ids``. ``None`` means the
    caller is unrestricted and every host passes. Pass the ids (see
    :func:`template_ids_for_names`) so a loop over hosts resolves the
    scope once instead of per host.
    """
    if template_ids is None:
        return True
    carried = {getattr(entry, 'id', entry)
               for entry in (getattr(host, 'cmdb_templates', None) or [])}
    return bool(carried & set(template_ids))


def assign_template_by_hostname(template, hostnames, dry_run=False):
    """
    Give ``template`` to every host of ``hostnames`` that exists in the
    syncer. The template is appended to the host's existing
    ``cmdb_templates``, so assignments already on the host are kept and a
    host that carries it stays untouched.

    Args:
        template (Host): The template document to assign.
        hostnames (iterable): Hostnames to give the template to.
        dry_run (bool): Report what would happen without saving.

    Returns:
        dict: the hostnames per outcome — ``assigned`` (newly given the
        template), ``already`` (carried it before) and ``missing`` (no such
        host in the syncer).
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    result = {'assigned': [], 'already': [], 'missing': []}
    for hostname in hostnames:
        db_host = Host.objects(hostname=hostname).first()
        if not db_host:
            result['missing'].append(hostname)
            continue
        existing = list(db_host.cmdb_templates or [])
        if template.id in {entry.id for entry in existing}:
            result['already'].append(hostname)
            continue
        if not dry_run:
            db_host.cmdb_templates = existing + [template]
            # Templates feed into the cached host attributes, so drop the
            # object's cache to force a recompute on the next export.
            db_host.cache = {}
            db_host.save()
        result['assigned'].append(hostname)
    return result


def remove_template_by_hostname(template, hostnames, dry_run=False):
    """
    Take ``template`` off every host of ``hostnames``. The other templates
    of a host stay; a host without it is left alone. ``dry_run`` only
    reports what would happen.

    Returns:
        dict: the hostnames per outcome, ``removed`` (carried the template),
        ``not_carried`` (exists without it) and ``missing`` (no such host).
    """
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    names = list(hostnames)
    hosts = Host.objects(hostname__in=names, object_type__ne='template')
    known = set(hosts.scalar('hostname'))
    carriers = set(hosts.filter(cmdb_templates=template.id).scalar('hostname'))
    if carriers and not dry_run:
        # Template values are merged into the cached export attributes,
        # so the cache has to go together with the assignment.
        Host.objects(hostname__in=list(carriers)).update(
            pull__cmdb_templates=template.id, set__cache={},
            __raw__=log_push(f"Templates: -{template.hostname}"))
    return {
        'removed': [name for name in names if name in carriers],
        'not_carried': [name for name in names
                        if name in known and name not in carriers],
        'missing': [name for name in names if name not in known],
    }


def clear_consumer_cache(_sender, document, created=False, **_kwargs):
    """
    Wired to `Host` post_save: whenever a template document is written,
    drop the export attribute cache of every host carrying it, because
    the template's values are merged into that cache. Covers every way a
    template can be edited — web UI, rule import, API and CLI — instead
    of each of them having to remember.

    A freshly created template has no consumers yet, so it is skipped.
    """
    if getattr(document, 'object_type', None) != 'template':
        return
    # New or changed conditions count from the next host save on.
    _condition_template_cache['loaded'] = 0.0
    if created or not document.pk:
        return
    # pylint: disable=import-outside-toplevel
    from application.models.host import Host
    Host.objects(cmdb_templates=document.pk).update(set__cache={})


# Templates with conditions, loaded at most once per this many seconds
# per process. A template edited in another process reaches the hosts
# this process saves after that time; the template save itself re-runs
# the match over all hosts (see sync_condition_templates).
CONDITION_TEMPLATE_TTL = 60
_condition_template_cache = {'loaded': 0.0, 'templates': []}


def _usable(typ, conditions):
    """A condition set that can match: every host, or some conditions."""
    return typ == 'anyway' or bool(typ in ('any', 'all') and conditions)


def _raw_blocks(template):
    """
    The condition sets of a template as (typ, conditions): its own
    conditions first, then the further blocks. Sets that cannot match
    are left out.
    """
    blocks = [(getattr(template, 'cmdb_condition_typ', None),
               getattr(template, 'cmdb_conditions', None) or [])]
    blocks += [(block.condition_typ, block.conditions or [])
               for block in getattr(template, 'cmdb_condition_blocks', None) or []]
    return [(typ, conditions) for typ, conditions in blocks if _usable(typ, conditions)]


def has_conditions(template):
    """True when the template is assigned by its own conditions."""
    return bool(_raw_blocks(template))


def condition_attributes(host):
    """
    The attributes a template condition sees: the account the host comes
    from, its labels and its inventory, the base the custom attribute
    rules start from as well. Values of other templates and of rules are
    not part of it, they depend on the templates themselves.
    """
    attributes = {'SOURCE_ACCOUNT': host.source_account_name or ''}
    attributes.update(host.labels or {})
    attributes.update(host.inventory or {})
    return attributes


def conditions_match(condition_typ, conditions, hostname, attributes):
    """
    Do the conditions match the host? Same matching as the rules:
    ``all`` needs every condition, ``any`` one of them, ``anyway`` none.
    ``conditions`` are dicts in the stored shape of FullCondition.
    """
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.modules.rule.rule import Rule
    if condition_typ == 'anyway':
        return True
    if not conditions or condition_typ not in ('any', 'all'):
        return False
    engine = Rule()
    engine.attributes = attributes
    engine.hostname = hostname
    hits = (engine.handle_match(condition, hostname) for condition in conditions)
    return any(hits) if condition_typ == 'any' else all(hits)


def blocks_match(blocks, hostname, attributes):
    """Does one of the (typ, conditions) sets match the host?"""
    return any(conditions_match(typ, conditions, hostname, attributes)
               for typ, conditions in blocks)


_NEGATE_FIELDS = ('hostname_match_negate', 'tag_match_negate', 'value_match_negate')


def stored_conditions(conditions):
    """
    Conditions as plain dicts. A condition written without the negate
    flags (API, script) reads as not negated, the rule engine expects
    them.
    """
    result = []
    for condition in conditions:
        stored = dict(condition.to_mongo())
        for name in _NEGATE_FIELDS:
            stored[name] = bool(stored.get(name))
        result.append(stored)
    return result


def condition_blocks(template):
    """The condition sets of a template as (typ, condition dicts)."""
    return [(typ, stored_conditions(conditions))
            for typ, conditions in _raw_blocks(template)]


def condition_templates(refresh=False):
    """
    The active templates with conditions as (id, condition sets) tuples,
    cached for CONDITION_TEMPLATE_TTL seconds.
    """
    # pylint: disable=import-outside-toplevel
    import time
    from mongoengine import Q
    from application.models.host import Host
    now = time.monotonic()
    cache = _condition_template_cache
    if refresh or now - cache['loaded'] > CONDITION_TEMPLATE_TTL:
        query = Host.objects(Q(cmdb_condition_typ__in=['any', 'all', 'anyway'])
                             | Q(cmdb_condition_blocks__0__exists=True),
                             object_type='template', deleted_at__exists=False)
        cache['templates'] = [(template.id, blocks) for template in query
                              if (blocks := condition_blocks(template))]
        cache['loaded'] = now
    return cache['templates']


def clear_condition_template_cache():
    """Load the templates with conditions again on the next use."""
    _condition_template_cache['loaded'] = 0.0


def apply_condition_templates(host):
    """
    Give ``host`` the templates whose conditions match it and take off
    the ones its conditions gave it and that no longer match. A template
    assigned by hand stays, also when its conditions do not match.
    Does not save. Returns True when the assignment changed.
    """
    templates = condition_templates()
    if not templates:
        return False
    attributes = condition_attributes(host)
    wanted = {template_id for template_id, blocks in templates
              if blocks_match(blocks, host.hostname, attributes)}
    governed = {template_id for template_id, _blocks in templates}
    current = list(host.cmdb_templates or [])
    current_ids = [getattr(entry, 'id', entry) for entry in current]
    by_condition = set(host.cmdb_templates_by_condition or []) & set(current_ids)
    dropped = {template_id for template_id in by_condition
               if template_id in governed and template_id not in wanted}
    added = [template_id for template_id in wanted if template_id not in current_ids]
    tracked = sorted((by_condition - dropped) | set(added), key=str)
    if not added and not dropped:
        if tracked != sorted(host.cmdb_templates_by_condition or [], key=str):
            host.cmdb_templates_by_condition = tracked
        return False
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.models.host import Host
    host.cmdb_templates = [entry for entry, entry_id in zip(current, current_ids)
                           if entry_id not in dropped] + list(Host.objects(id__in=added))
    host.cmdb_templates_by_condition = tracked
    host.cache = {}
    return True


_CONDITION_INPUTS = ('labels', 'inventory', 'source_account_name')


def apply_condition_templates_on_save(_sender, document, **_kwargs):
    """
    Wired to ``Host`` pre_save: a new host, or one whose labels, inventory
    or account changed, gets the templates its conditions match. Covers
    imports, the GUI, the API and the CLI alike.
    """
    if getattr(document, 'object_type', None) == 'template':
        return
    if document.pk is not None:
        changed = {name.split('.')[0] for name in document._get_changed_fields()}  # pylint: disable=protected-access
        if not changed & set(_CONDITION_INPUTS):
            return
    apply_condition_templates(document)


def sync_condition_templates(templates):
    """
    Give each of ``templates`` to every host its conditions match and take
    it off the hosts it was given by its conditions and that no longer
    match, in one pass over the hosts. Hosts it was assigned to by hand
    keep it. Returns {template id: (added, removed) host counts}.
    """
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.models.host import Host
    templates = list(templates)
    plans = [(template.id, condition_blocks(template), [], []) for template in templates]
    hosts = Host.objects(object_type__ne='template', deleted_at__exists=False) \
        .only('hostname', 'labels', 'inventory', 'source_account_name', 'cmdb_templates',
              'cmdb_templates_by_condition') \
        .no_dereference()
    for host in hosts:
        carried = {getattr(entry, 'id', entry) for entry in host.cmdb_templates or []}
        by_condition = set(host.cmdb_templates_by_condition or [])
        attributes = condition_attributes(host)
        for template_id, blocks, to_add, to_remove in plans:
            matches = blocks_match(blocks, host.hostname, attributes)
            if matches and template_id not in carried:
                to_add.append(host.id)
            elif not matches and template_id in carried and template_id in by_condition:
                to_remove.append(host.id)
    result = _apply_condition_plans(Host, plans,
                                    {template.id: template.hostname for template in templates})
    clear_condition_template_cache()
    return result


def _apply_condition_plans(host_model, plans, names):
    """
    Add and take off the templates of ``plans`` in one update per template,
    each host logging it. Returns {template id: (added, removed)}.
    """
    Host = host_model  # pylint: disable=invalid-name
    result = {}
    for template_id, _blocks, to_add, to_remove in plans:
        name = names.get(template_id, template_id)
        if to_add:
            Host.objects(id__in=to_add).update(
                add_to_set__cmdb_templates=template_id,
                add_to_set__cmdb_templates_by_condition=template_id, set__cache={},
                __raw__=log_push(f"Templates: +{name} (condition)"))
        if to_remove:
            Host.objects(id__in=to_remove).update(
                pull__cmdb_templates=template_id,
                pull__cmdb_templates_by_condition=template_id, set__cache={},
                __raw__=log_push(f"Templates: -{name} (condition)"))
        result[template_id] = (len(to_add), len(to_remove))
    return result


def sync_condition_template(template):
    """sync_condition_templates for one template, returns (added, removed)."""
    return sync_condition_templates([template])[template.id]


def run_condition_sync(template_ids, source):
    """
    Sync the templates of ``template_ids`` and write the outcome into the
    Log under ``source``.
    """
    # pylint: disable=import-outside-toplevel,cyclic-import
    from application import app, log
    from application.models.host import Host
    with app.app_context():
        try:
            templates = list(Host.objects(id__in=list(template_ids), object_type='template',
                                          deleted_at__exists=False))
            result = sync_condition_templates(templates)
        except Exception as error:  # pylint: disable=broad-exception-caught
            log.log(f"{source}: assigning templates by their conditions failed: {error}",
                    source=source)
            return
        details = [(template.hostname, f"{result[template.id][0]} host(s) added, "
                                       f"{result[template.id][1]} removed")
                   for template in templates]
        log.log(f"{source}: assigned {len(templates)} template(s) by their conditions",
                source=source, details=details)


def start_condition_sync(template_ids, source):
    """
    Run run_condition_sync in a thread: matching every host takes longer
    than a web request may on a large installation. The result goes into
    the Log.
    """
    # pylint: disable-next=import-outside-toplevel
    import threading
    threading.Thread(target=run_condition_sync, args=(list(template_ids), source),
                     daemon=True, name='template-condition-sync').start()


def migrate_cmdb_match():
    """
    Turn the former ``cmdb_match`` pattern ("label:value") of every
    template into a condition (label equals value) and apply it. Every
    host that carries the template already keeps it, the conditions only
    take off what they give from now on. A template that has conditions
    already keeps them. The pattern is cleared, so a later run leaves
    the template alone.

    Returns:
        list: per template (name, outcome text).
    """
    # pylint: disable=import-outside-toplevel,cyclic-import
    from application.models.host import Host
    from application.modules.rule.models import FullCondition
    report = []
    converted = []
    for template in Host.objects(object_type='template', cmdb_match__nin=[None, '']):
        pattern = template.cmdb_match
        parsed = parse_cmdb_match(pattern)
        template.cmdb_match = None
        if has_conditions(template):
            template.save()
            report.append((template.hostname, f"has conditions, pattern '{pattern}' dropped"))
            continue
        if not parsed:
            template.save()
            report.append((template.hostname, f"unusable pattern '{pattern}' dropped"))
            continue
        key, value = parsed
        template.cmdb_condition_typ = 'all'
        template.cmdb_conditions = [FullCondition(
            match_type='tag', tag_match='equal', tag=key, tag_match_negate=False,
            value_match='equal', value=value, value_match_negate=False)]
        template.save()
        if template.deleted_at:
            # Assigned again by its conditions once it is restored
            report.append((template.hostname, f"'{pattern}' converted"))
            continue
        converted.append((template, pattern))
    result = sync_condition_templates([template for template, _pattern in converted])
    for template, pattern in converted:
        report.append((template.hostname, f"'{pattern}' converted, given to "
                                          f"{result[template.id][0]} host(s)"))
    return report
