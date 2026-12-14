"""
Flask-Admin Mongo filters used by the Host model views.

Extracted from `application.views.host` so the main module no longer
hosts ~190 lines of unrelated filter plumbing. Filters live in their
own file because they only depend on Mongo regex/key validation, not
on any of the ModelView wiring.
"""
import re
from bson import ObjectId
from bson.errors import InvalidId
from flask import flash
from flask_admin.contrib.mongoengine.filters import BaseMongoEngineFilter
from mongoengine import Q

from application.models.host import Host
from application.modules.rule.match import MAX_REGEX_LENGTH
from application.modules.search_parser import (
    parse_search, SearchSyntaxError, value_regex_query,
)
from application.helpers.timezone import user_timezone

FILTER_KEY_RE = re.compile(r'^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$')


def _validate_filter_key(key):
    clean_key = key.strip()
    if not FILTER_KEY_RE.fullmatch(clean_key):
        raise ValueError("Invalid filter key")
    return clean_key


def _compile_filter_regex(value):
    """
    Validate a user-supplied regex for a Key:Value label/inventory
    filter. The filter operation is advertised as "regex search", so
    the raw value is used verbatim — we only size-limit it and confirm
    it compiles, matching the hostname-filter precedent.
    """
    if len(value) > MAX_REGEX_LENGTH:
        raise ValueError(
            f"Filter value is {len(value)} characters long, "
            f"the maximum is {MAX_REGEX_LENGTH}")
    re.compile(value)
    return value


class FilterAccountRegex(BaseMongoEngineFilter):
    """
    Filter Value with Regex
    """

    def apply(self, query, value):
        return query.filter(source_account_name__icontains=value)

    def operation(self):
        return "contains"


class FilterAccountNot(BaseMongoEngineFilter):
    """
    Leave out the hosts of an account: the companion of
    FilterAccountRegex, once per account to hide several. Hosts without
    an account stay.
    """

    def apply(self, query, value):
        value = (value or '').strip()
        if not value:
            return query
        return query.filter(source_account_name__not__icontains=value)

    def operation(self):
        return "not contains"


class FilterHostnameRegex(BaseMongoEngineFilter):
    """
    Filter Value with Regex
    """

    def apply(self, query, value):
        """
        A pattern that is too long or does not compile says so instead
        of quietly matching nothing — an empty host list looks like
        "no host has this name" and sends people hunting in the wrong
        place.
        """
        if len(value) > MAX_REGEX_LENGTH:
            flash(f"Filter value is {len(value)} characters long, "
                  f"the maximum is {MAX_REGEX_LENGTH}", 'danger')
            return query.filter(hostname=None)
        try:
            regex = re.compile(value)
        except re.error as error:
            flash(f"Invalid regular expression: {error}", 'danger')
            return query.filter(hostname=None)
        return query.filter(hostname=regex)

    def operation(self):
        return "regex"


class FilterObjectType(BaseMongoEngineFilter):
    """
    Filter Value
    """

    def apply(self, query, value):
        return query.filter(object_type__icontains=value)

    def operation(self):
        return "contains"


class FilterLifecycleState(BaseMongoEngineFilter):
    """
    Filter hosts by Lifecycle State. Empty/missing rows are treated as
    'active' so the legacy fleet maps onto the new state machine
    without a one-shot migration.
    """

    def apply(self, query, value):
        value = (value or '').strip().lower()
        if not value:
            return query
        if value == 'active':
            return query.filter(__raw__={
                '$or': [
                    {'lifecycle_state': 'active'},
                    {'lifecycle_state': {'$exists': False}},
                    {'lifecycle_state': None},
                    {'lifecycle_state': ''},
                ]
            })
        return query.filter(lifecycle_state=value)

    def operation(self):
        return "is"


class FilterStale(BaseMongoEngineFilter):
    """
    Boolean filter: 'yes' shows only hosts the `mark_stale` job has
    flagged, 'no' shows only fresh hosts.
    """

    def apply(self, query, value):
        value = (value or '').strip().lower()
        if value in ('1', 'yes', 'y', 'true'):
            return query.filter(is_stale=True)
        if value in ('0', 'no', 'n', 'false'):
            return query.filter(is_stale__ne=True)
        return query

    def operation(self):
        return "is"


class FilterShadowData(BaseMongoEngineFilter):
    """
    Boolean filter: 'yes' shows only hosts with labels from a shadow
    source, 'no' only hosts without.
    """

    def apply(self, query, value):
        value = (value or '').strip().lower()
        if value in ('1', 'yes', 'y', 'true'):
            return query.filter(shadow_account_name__nin=[None, ''])
        if value in ('0', 'no', 'n', 'false'):
            return query.filter(shadow_account_name__in=[None, ''])
        return query

    def operation(self):
        return "is"


class FilterPoolFolder(BaseMongoEngineFilter):
    """
    Filter by the Checkmk Folder Pool folder a host is locked to.
    """

    def apply(self, query, value):
        return query.filter(folder__icontains=value)

    def operation(self):
        return "contains"


class FilterSitePool(BaseMongoEngineFilter):
    """
    Filter by the Checkmk Site Pool site a host is locked to. Matches the
    site id itself (`berlin_2`) or, when the value names a Site Pool, every
    site of that pool — so "which hosts sit on this pool?" is one filter
    instead of one per member site.
    """

    def apply(self, query, value):
        value = (value or '').strip()
        if not value:
            return query
        # pylint: disable-next=import-outside-toplevel
        from application.plugins.checkmk.models import CheckmkSitePool
        pool = CheckmkSitePool.objects(name=value).first()
        if pool:
            return query.filter(
                pool_site__in=[x.site_id for x in pool.member_sites])
        return query.filter(pool_site__icontains=value)

    def operation(self):
        return "is"


def _template_ids(value):
    """The templates a CMDB Template filter value names: an id, or part of the name"""
    try:
        return [ObjectId(value)]
    except (InvalidId, TypeError):
        return list(Host.objects(object_type='template',
                                 hostname__icontains=value).scalar('id'))


class FilterCmdbTemplate(BaseMongoEngineFilter):
    """
    Filter hosts by an assigned CMDB template. Accepts either a
    template ObjectId (24-char hex — used by the click-to-filter icon
    next to each template badge) or a case-insensitive substring of a
    template hostname. The click case is exact; the typed case is
    fuzzy.

    The condition has to be a field query, not the `__raw__` form it
    used to be: a template-restricted user already carries a
    `cmdb_templates` condition from their scope, and mongoengine merges
    a raw query into the query dict by key — the two silently collapsed
    into one and the filter did nothing. Two field queries on the same
    field combine into `$and` instead.
    """

    def apply(self, query, value):
        value = (value or '').strip()
        if not value:
            return query

        ids = _template_ids(value)
        if not ids:
            # No template matched — short-circuit to an empty result.
            return query.filter(hostname=None)
        return query.filter(Q(cmdb_templates__in=ids))

    def operation(self):
        return "contains"


class FilterHasCmdbTemplate(BaseMongoEngineFilter):
    """
    Boolean companion to FilterCmdbTemplate: "yes" lists every host
    that has at least one CMDB template assigned, "no" every host that
    has none — the "which hosts did the template rollout miss?"
    question, which the name-based filter can't express.
    """

    def apply(self, query, value):
        value = (value or '').strip().lower()
        # `cmdb_templates.0` covers all three "no template" shapes at
        # once — field missing, null, and empty list.
        if value in ('1', 'yes', 'y', 'true'):
            return query.filter(__raw__={'cmdb_templates.0': {'$exists': True}})
        if value in ('0', 'no', 'n', 'false'):
            return query.filter(__raw__={'cmdb_templates.0': {'$exists': False}})
        return query

    def operation(self):
        return "is"


class FilterProject(BaseMongoEngineFilter):
    """The hosts of a project, or with "-" those without one."""

    def apply(self, query, value):
        value = (value or '').strip()
        if value == '-':
            return query.filter(Q(project__exists=False) | Q(project=None) | Q(project=''))
        return query.filter(project=value) if value else query

    def operation(self):
        return "is"


class FilterNoAutodelete(BaseMongoEngineFilter):
    """The hosts an import never archives (No Autodelete), or the others."""

    def apply(self, query, value):
        value = (value or '').strip().lower()
        if value == 'yes':
            return query.filter(no_autodelete=True)
        if value == 'no':
            return query.filter(no_autodelete__ne=True)
        return query

    def operation(self):
        return "is"


class FilterLabelMissing(BaseMongoEngineFilter):
    """
    The hosts without a value for a label: neither their own labels
    carry one (missing, null or empty), nor one of their active
    templates, whose labels fill what the host does not have itself.
    """

    def apply(self, query, value):
        try:
            key = _validate_filter_key(value or '')
        except ValueError as error:
            flash(str(error), 'danger')
            return False
        path = f'labels.{key}'
        providing = Host.objects(__raw__={
            'object_type': 'template', 'deleted_at': {'$exists': False},
            path: {'$exists': True, '$nin': [None, '']},
        }).scalar('id')
        return query.filter(
            Q(__raw__={'$or': [{path: {'$exists': False}}, {path: None}, {path: ''}]})
            & Q(cmdb_templates__nin=list(providing)))

    def operation(self):
        return "key"


def _build_keyvalue_pipeline(field, value):
    """
    Build a MongoDB `$or` pipeline for a "key:value" label/inventory
    filter. The value is a regex (the filter is advertised as "regex
    search") and also matches numbers and booleans as text, see
    `value_regex_query`. `yes`/`no` additionally match the booleans,
    which as text read `true`/`false`.
    """
    regex_value = _compile_filter_regex(value)
    or_clauses = [value_regex_query(field, regex_value)]

    lower = value.lower()
    if lower in ('true', 'yes'):
        or_clauses.append({field: True})
    elif lower in ('false', 'no'):
        or_clauses.append({field: False})

    if len(or_clauses) == 1:
        return or_clauses[0]
    return {"$or": or_clauses}


class _KeyAndValueFilter(BaseMongoEngineFilter):
    """
    Filter a "key:value" pair in one dict field of the host, named by
    `field` in the subclass. `key:none` lists the hosts carrying the key
    with an empty value.
    """
    field = None

    def apply(self, query, value):
        try:
            key, value = value.split(':', 1)
            path = f'{self.field}.{_validate_filter_key(key)}'
            value = value.strip()

            # Filter for None values, but only if key exists
            if value.lower() == 'none':
                pipeline = {
                    "$and": [
                        {path: None},
                        {path: {"$exists": True}}
                    ]
                }
                return query.filter(__raw__=pipeline)

            pipeline = _build_keyvalue_pipeline(path, value)
            return query.filter(__raw__=pipeline)
        except Exception as error:  # pylint: disable=broad-exception-caught
            flash(str(error), 'danger')
        return False

    def operation(self):
        return "regex search"


class FilterLabelKeyAndValue(_KeyAndValueFilter):
    """
    Filter Key:Value Pair for Label
    """
    field = 'labels'


class FilterInventoryKeyAndValue(_KeyAndValueFilter):
    """
    Filter Key:Value Pair for Inventory
    """
    field = 'inventory'


class FilterCheckmkAttributeKeyAndValue(_KeyAndValueFilter):
    """
    Filter Key:Value Pair in the attributes of the last Checkmk sync:
    labels and inventory after the Checkmk rewrite rules plus what the
    templates add — the green badges of the host list. A host whose
    cache was cleared (edited since its last sync) has none of them
    until the next sync.
    """
    field = 'cache.checkmk_hostattribute.attributes.all'


class HostnameAndLabelSearchMixin:  # pylint: disable=too-few-public-methods
    """
    Top-right quick-search box that matches `hostname` OR any value
    in `labels` OR any value in `inventory`. Shared by HostModelView
    and ObjectModelView so both list pages behave identically —
    Objects' cmdb_fields are mirrored into `labels` by
    `update_host()`, so the same query covers them.
    """

    column_searchable_list = ['hostname']

    def init_search(self):
        """
        Bypass Flask-Admin's strict `type(p) in allowed_search_types`
        check — flask-mongoengine wraps StringField in a subclass that
        fails identity comparison. We only need the search box to
        render; `_search()` drives the actual query.
        """
        for name in self.column_searchable_list or []:
            field = self.model._fields.get(name) if isinstance(name, str) else name
            if field is None:
                raise ValueError(f"Invalid search field: {name!r}")
            self._search_fields.append(field)
        return bool(self._search_fields)

    def _search(self, query, search_term):
        """
        Run the user-typed expression through the Lucene-flavoured
        search parser. A bare term still matches hostname/labels/
        inventory like before; boolean operators (AND/OR/NOT, `!`,
        parentheses) and `field:value` pairs extend that, and
        `created:` selects by the day a host was created. Malformed
        input flashes a message and yields an empty result instead of
        raising — the form re-renders with the user's expression intact
        so they can fix it.
        """
        try:
            # The user's timezone, so `created:today` means the day on
            # their clock and not the one in UTC.
            pipeline = parse_search(search_term, user_timezone())
        except SearchSyntaxError as error:
            flash(f"Search syntax error: {error}", 'danger')
            return query.filter(hostname=None)
        if pipeline is None:
            return query
        filtered = query.filter(__raw__=pipeline)
        # Eagerly run a tiny query so a regex that compiles in Python
        # but trips MongoDB's PCRE engine (e.g. an unbalanced character
        # class buried under a NOT, or a value Mongo refuses for other
        # reasons) is surfaced as a flash message instead of a 500
        # later in Flask-Admin's count/iterate loop. `.first()` is the
        # cheapest probe — Mongo aborts the query on the bad regex
        # before scanning, regardless of collection size.
        try:
            filtered.first()
        except Exception as error:  # pylint: disable=broad-exception-caught
            flash(f"Search rejected by database: {error}", 'danger')
            return query.filter(hostname=None)
        return filtered


def negated(positive, operation):
    """
    The opposite of the filter class ``positive``: the hosts it leaves
    out. Its condition is built on an unfiltered query and negated as a
    whole, so both sides agree on every case (an empty key, a template
    name that matches several templates, the hosts without lifecycle
    state that count as active). An empty value filters nothing.
    """
    class Negated(positive):  # pylint: disable=too-few-public-methods
        """See negated()"""

        def apply(self, query, value):
            """The hosts the condition of ``positive`` leaves out"""
            matched = super().apply(Host.objects(), value)
            if matched is False:
                return False
            condition = matched._query  # pylint: disable=protected-access
            if not condition:
                return query
            return query.filter(Q(__raw__={'$nor': [condition]}))

        def operation(self):
            """The name of the negated operation"""
            return operation

    Negated.__name__ = Negated.__qualname__ = f'{positive.__name__}Not'
    return Negated
