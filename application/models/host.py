"""
Host Model
"""
import re
import datetime
from mongoengine import Q, PULL, signals
from mongoengine.errors import DoesNotExist
from application import db, app, logger
from application.modules.debug import ColorCodes as CC
from application.helpers.syncer_jinja import render_jinja
from application.helpers.mongo_keys import validate_mongo_key, validate_mongo_keys
from application.helpers.shadow_data import report_unknown_host, shadow_view_active
from application.models.host_cleanup import HostQuerySet, relation_target
from application.models.host_create_time import stamp_create_time
from application.models.host_change_log import (log_line, log_push, take_snapshot,
                                                log_changes)
from application.models.host_labels import HostLabelsMixin
from application.models.host_templates import (clear_consumer_cache,
                                               apply_condition_templates_on_save)
from application.modules.rule.models import rule_types
from application.models.account import (
    account_is_master, report_master_skip, object_types,
    CMDB_SOURCE_ACCOUNT_ID, CMDB_SOURCE_ACCOUNT_NAME)

LIFECYCLE_STATES = (
    ('planned', 'Planned'),
    ('staged', 'Staged'),
    ('active', 'Active'),
    ('decommissioned', 'Decommissioned'),
    ('archived', 'Archived'),
)

# `delete_reason` prefixes written by automatic archival paths
# (delete_host_not_found_on_import + the maintenance stale auto-archive).
# A host carrying one of these is brought back to 'active' the next time
# it is seen on import. A manual UI delete uses a different reason and is
# deliberately left archived so an import can't undo an operator action.
AUTO_ARCHIVE_REASON_PREFIXES = (
    'not seen on import',
    'stale > ',
    'maintenance: not seen for ',
)

RELATION_TYPES = (
    ('depends_on', 'Depends on'),
    ('runs_on', 'Runs on'),
    ('member_of', 'Member of'),
    ('parent_of', 'Parent of'),
    ('connects_to', 'Connects to'),
)

# Reverse-label used when rendering "what depends on me" for the inbound
# side of a relation. Keep this here so the renderer and any future
# CLI/report use one source of truth.
RELATION_INVERSE_LABEL = {
    'depends_on': 'Required by',
    'runs_on':    'Hosts',
    'member_of':  'Contains',
    'parent_of':  'Child of',
    'connects_to': 'Reachable from',
}


class HostError(Exception):
    """
    Errors related to host updates or creation
    """


class InvalidHostnameError(HostError):
    """
    The name of one record can not become a host: not a string, not a
    valid hostname or no FQDN where the account asks for one. An import
    skips that record and goes on with the next.
    """


def get_cmdb_model_fields(object_type='host'):
    """
    Configured CMDB fields for the given object type, merged with the
    fields configured for every type ('all'). Both keys are optional: a
    local_config.py may define CMDB_MODELS without an 'all' section, so
    never index it directly. Returns a fresh dict so callers can extend
    it without mutating app.config.
    """
    cmdb_models = app.config.get('CMDB_MODELS', {}) or {}
    fields = dict(cmdb_models.get(object_type, {}) or {})
    fields.update(cmdb_models.get('all', {}) or {})
    return fields

class CmdbField(db.EmbeddedDocument):  # pylint: disable=too-few-public-methods
    """
    Field used in CMDB Mode
    """
    field_name = db.StringField(max_length=255)
    field_value = db.StringField(max_length=255)


class TemplateConditionBlock(db.EmbeddedDocument):  # pylint: disable=too-few-public-methods
    """
    A further set of conditions of a template: the template matches a
    host when its own conditions or one of these blocks match.
    """
    condition_typ = db.StringField(choices=rule_types)
    conditions = db.ListField(field=db.EmbeddedDocumentField(document_type="FullCondition"))


class HostRelation(db.EmbeddedDocument):  # pylint: disable=too-few-public-methods
    """
    Typed link from one Host to another. Stored only on the source side
    of the edge; inverse traversal is done via a Mongo query so the
    inverse label stays in sync without a second write.

    `source` records who created the edge ('manual', 'import', etc.).
    """
    type = db.StringField(choices=RELATION_TYPES, required=True)
    target_host = db.ReferenceField(document_type='Host', required=True)
    source = db.StringField(default='manual', max_length=64)


# pylint: disable=too-many-instance-attributes,too-many-public-methods
class Host(HostLabelsMixin, db.Document):
    """
    Host
    """
    hostname = db.StringField(required=True, unique=True)
    sync_id = db.StringField()
    labels = db.DictField()
    inventory = db.DictField()

    cmdb_fields = db.ListField(field=db.EmbeddedDocumentField(document_type="CmdbField"))
    cmdb_templates = db.ListField(
        field=db.ReferenceField(document_type='Host', reverse_delete_rule=PULL))
    # Former "label:value" assignment of a template, replaced by the
    # conditions below. `sys self_configure` converts what is left.
    cmdb_match = db.StringField(max_length=255)
    # A template with conditions is given to every host they match
    # (see host_templates).
    cmdb_condition_typ = db.StringField(choices=rule_types)
    cmdb_conditions = db.ListField(
        field=db.EmbeddedDocumentField(document_type="FullCondition"))
    # Further condition sets, each matched on its own (or)
    cmdb_condition_blocks = db.ListField(
        field=db.EmbeddedDocumentField(document_type="TemplateConditionBlock"))
    # Of two templates on a host setting the same attribute, the one with
    # the higher priority wins (see host_templates.active_templates).
    template_priority = db.IntField(default=0)
    # The templates of a host given by their conditions. Only these come
    # off again when the conditions stop matching, a template assigned by
    # hand stays.
    cmdb_templates_by_condition = db.ListField(field=db.ObjectIdField())


    no_autodelete = db.BooleanField(default=False)

    is_object = db.BooleanField(default=False)
    object_type = db.StringField(choices=object_types)

    source_account_id = db.StringField()
    source_account_name = db.StringField()
    # The name the source delivered, when the hostname rewrite of the
    # importing account made another one of it (see get_import_hosts)
    import_name = db.StringField()

    # Labels a shadow source account delivered for this host. Kept apart
    # from `labels` so a new source can be tested against the rules
    # while the current one still feeds every export.
    shadow_labels = db.DictField()
    shadow_account_name = db.StringField()

    lifecycle_state = db.StringField(choices=LIFECYCLE_STATES, default='active')
    lifecycle_state_changed_at = db.DateTimeField()

    # Soft-delete bookkeeping. Both fields are set together by
    # `soft_delete()`; `restore()` clears `deleted_at` and resets the
    # lifecycle state. Hard delete remains via `Document.delete()` and
    # is exposed only as an admin action on the archive view.
    deleted_at = db.DateTimeField()
    delete_reason = db.StringField(max_length=255)

    # Stale tracking — set by the `sys mark_stale` cronjob when the host
    # has not been seen by its source for longer than the per-account
    # `stale_after_days`. Cleared automatically when the host shows up
    # again on a fresh import.
    is_stale = db.BooleanField(default=False)
    stale_since = db.DateTimeField()

    relations = db.ListField(field=db.EmbeddedDocumentField(document_type='HostRelation'))

    last_import_seen = db.DateTimeField()
    last_import_sync = db.DateTimeField()
    create_time = db.DateTimeField()

    # If you assign a ID to you import,
    # that can later be used to simply cleanup
    # hosts with diffrent ids
    last_import_id = db.StringField()


    raw = db.StringField()

    folder = db.StringField() # Is just Checkmk related, better solution needed

    pool_site = db.StringField() # Checkmk site pool assignment (sticky), just Checkmk related

    # Checkmk account id: the downtime rule outcomes with Every "Only Once"
    # that were set on this host and still match it, so they are not set
    # again. An outcome that stops matching is dropped and sets a new
    # downtime once it matches again.
    checkmk_once_downtimes = db.DictField()

    # Name of the Project this host belongs to (optional). Exports that
    # honour projects (currently the Checkmk host export) only push the
    # host to accounts the project's account filter allows — same scope
    # as the project's rules.
    project = db.StringField()

    log = db.ListField(field=db.StringField())

    cache = db.DictField()


    meta = {
        'strict': False,
        # Every deletion — single document or bulk queryset — runs through
        # HostQuerySet.delete() so the side documents a delete rule cannot
        # reach are cleaned up on all paths, including future ones.
        'queryset_class': HostQuerySet,
    }


    def is_valid_hostname(self):
        """
        Validate that the Hostname of the object is valid
        """
        if len(self.hostname) > 253:
            return False

        hostname_regex = \
                re.compile(r'^(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$')

        return bool(hostname_regex.fullmatch(self.hostname))

    def is_fqdn(self):
        """
        Validate that the Hostname is a fully-qualified domain name:
        a valid hostname that carries at least one dot (a domain part).
        """
        return '.' in self.hostname and self.is_valid_hostname()

    def _validate_import_name(self, account_dict, is_object):
        """
        Enforce the per-account hostname import checks and raise HostError on
        a violation.

        Both toggles live on the importing account (`check_for_valid_hostname`
        and `require_fqdn` both default off). Object accounts are exempt
        from both — an object's name is not a real hostname. Templates are
        additionally exempt from the FQDN check for the same reason.
        """
        if is_object:
            return
        account_dict = account_dict or {}
        if self.object_type == 'host' \
                and account_dict.get('check_for_valid_hostname', False) \
                and not self.is_valid_hostname():
            raise InvalidHostnameError(f"{self.hostname} is not a valid Hostname,"
                                       "but object type for import is set to host")
        if self.object_type != 'template' \
                and account_dict.get('require_fqdn', False) \
                and not self.is_fqdn():
            raise InvalidHostnameError(f"{self.hostname} is not a fully-qualified "
                                       "domain name (require_fqdn is enabled on "
                                       "the account)")

    def __str__(self):
        return f"{self.object_type}: {self.hostname} ({self.source_account_name})"

    def clean(self):
        """
        Normalize fields before validation on every save.

        - Strip surrounding whitespace from the hostname. Leading/trailing
          spaces slip in from the GUI form or messy source data and get
          rejected downstream (e.g. Checkmk's hostname pattern), so trim
          them for every save path, not just imports.
        - Coerce legacy/invalid object_type values ('undefined', None, …)
          that aren't part of the current `object_types` choice list to
          'auto' so saves don't blow up with ValidationError.
        """
        if self.hostname:
            self.hostname = self.hostname.strip()
        valid = {choice[0] for choice in object_types}
        if self.object_type not in valid:
            self.object_type = 'auto'


    @staticmethod
    def delete_host_not_found_on_import(account, import_id, raw_filter=None):
        """
        Soft-delete all hosts which were not seen on the last import and
        match the configured filter. The hosts stay in the database with
        `deleted_at` and `lifecycle_state='archived'` so an operator can
        review and restore them from the Archive view.

        Returns the number of rows that were marked. Already-archived
        hosts are skipped so a re-run does not bump their timestamp, and
        protected (`no_autodelete`) hosts are left alone.
        """

        db_filter = (
            Q(source_account_name=account)
            & Q(last_import_id__ne=import_id)
            & Q(deleted_at__exists=False)
            & Q(no_autodelete__ne=True)
        )
        user_filters = (raw_filter or '').split('||')
        extra_filter = False
        for user_filter in user_filters:
            user_filter = user_filter.split(':', 1)
            if len(user_filter) == 2:
                field, field_value = map(str.strip, user_filter)
                if not extra_filter:
                    extra_filter = Q(**{field: field_value})
                else:
                    extra_filter &= Q(**{field: field_value})
        if extra_filter:
            full_filter = db_filter & (extra_filter)
        else:
            full_filter = db_filter
        now = datetime.datetime.utcnow()
        reason = 'not seen on import'
        return Host.objects(full_filter).update(
            set__deleted_at=now,
            set__lifecycle_state='archived',
            set__lifecycle_state_changed_at=now,
            set__delete_reason=reason,
            # The same line soft_delete() writes, newest first
            __raw__=log_push(f"Soft-deleted ({reason})"),
        )


    @staticmethod
    def active_q():
        """
        Q-fragment that selects only `lifecycle_state='active'` while
        also matching legacy rows that never had the field written
        (default in the schema, but missing in the database). Used by
        every export / sync entry point so non-active rows
        (planned/staged/decommissioned/archived) never reach a
        downstream system.

        When CMDB_MODE is off the syncer ignores lifecycle entirely —
        every non-soft-deleted host counts as active.
        """
        if not app.config.get('CMDB_MODE'):
            return Q()
        return Q(__raw__={'$or': [
            {'lifecycle_state': 'active'},
            {'lifecycle_state': {'$exists': False}},
            {'lifecycle_state': None},
            {'lifecycle_state': ''},
        ]})

    @staticmethod
    def get_export_hosts():
        """
        Return all Hosts eligible for export. Only rows that are not
        soft-deleted and whose lifecycle_state is 'active' (or missing
        for legacy rows) are returned.

        Like the other export helpers below, the queryset does not cache
        its documents: an export walks every host once, a cached queryset
        held all of them in memory until the run ended.
        """
        return Host.objects(
            Host.active_q()
            & Q(is_object__ne=True)
            & Q(deleted_at__exists=False)
        ).no_cache()

    @staticmethod
    def objects_by_filter(object_list):
        """
        Return Objects matching the Plugin's `object_filter` choice.
        Soft-deleted and non-active lifecycle rows are excluded so
        outbound syncers never touch them.
        """
        active = Host.active_q() & Q(deleted_at__exists=False)
        if not object_list:
            logger.debug("HOST FILTER OFF")
            return Host.objects(active & Q(is_object__ne=True)).no_cache()
        logger.debug("HOST FILTER %s", object_list)
        return Host.objects(active & Q(object_type__in=object_list)).no_cache()

    @staticmethod
    def active_non_template():
        """
        Outbound helper: every active, non-soft-deleted, non-template
        document — Hosts AND CMDB-managed Objects. Used by syncers that
        write rules / groups / BI targeted at the full active fleet,
        not just the host slice.
        """
        return Host.objects(
            Host.active_q()
            & Q(deleted_at__exists=False)
            & Q(object_type__ne='template')
        ).no_cache()


    @staticmethod
    def get_host(hostname, create=True):
        """
        Returns the Host Object.
        Creates if not yet existing.

        Args:
            create (bool): Create a object if not yet existing (default)
        """
        # Check the type first: a source handing over None or a number must
        # reach the caller as HostError, not as AttributeError from .strip().
        if not isinstance(hostname, str):
            raise InvalidHostnameError("Hostname field does not contain a string")
        hostname = hostname.strip()
        if app.config['LOWERCASE_HOSTNAMES']:
            hostname = hostname.lower()
        if not hostname:
            return False
        try:
            return Host.objects.get(hostname=hostname)
        except DoesNotExist:
            pass

        if create:
            new_host = Host()
            new_host.hostname = hostname
            # create_time is stamped by the pre_save receiver below, so
            # a host created anywhere else gets one too.
            return new_host
        return False

    @staticmethod
    def rewrite_hostname(old_name, template, attributes):
        """
        Build a new Hostname based on Jinja Template
        """
        if template:
            return render_jinja(template, HOSTNAME=old_name, **attributes)
        return old_name


    def apply_account_templates(self, template_ids):
        """
        Give the host the CMDB templates its import account applies
        automatically. Templates already assigned are kept, missing ones
        are added; a template which no longer exists is skipped.
        """
        if not template_ids:
            return
        existing = list(self.cmdb_templates or [])
        missing = set(template_ids) - {template.id for template in existing}
        if not missing:
            return
        templates = Host.objects(id__in=list(missing), object_type='template')
        added = list(templates.order_by('hostname'))
        if added:
            self.cmdb_templates = existing + added
            # Templates feed into the cached host attributes
            self.cache = {}

    def lock_to_folder(self, folder_name):
        """
        Lock System to given Folder
        Or remove it folder is False
        """
        if not folder_name:
            self.folder = None
        else:
            self.folder = folder_name
        self.save()

    def get_folder(self):
        """ Returns Folder if System is locked to one, else False """
        #@TODO make this CMK specific
        if self.folder:
            return self.folder
        return False

    def lock_to_pool_site(self, site_id):
        """
        Lock System to a Checkmk site from a Site Pool
        Or remove it if site_id is False
        """
        self.pool_site = site_id or None
        self.save()

    def get_pool_site(self):
        """ Returns the Site Pool site if System is locked to one, else False """
        if self.pool_site:
            return self.pool_site
        return False

    def set_inventory_attribute(self, key, value):
        """
        Set a Singe Attribute to the Inventory and Save it.

        Saves only when the value actually changed — the inventorize plugins
        call this per attribute in a loop, so an unconditional write costs one
        database roundtrip per unchanged attribute.

        Returns:
            bool: True if the attribute changed and was saved.
        """
        validate_mongo_key(key, "inventory")
        if key in self.inventory and self.inventory[key] == value:
            return False
        self.inventory[key] = value
        self.cache = {}
        self.save()
        return True


    def _inventory_match_passes(self, new_data, config):
        """
        Feature: Inventorize Match Attribute.
        Returns True if the host should proceed with inventory update.
        """
        attr_match = config.get('inventorize_match_attribute')
        if not attr_match:
            return True
        attr_match = attr_match.split('=')
        if len(attr_match) == 2:
            host_attr, inv_attr = attr_match
        else:
            host_attr, inv_attr = attr_match[0], attr_match[0]
        try:
            attr_value = self.get_labels()[host_attr]
            inv_attr_value = new_data[inv_attr].strip()
        except KeyError:
            print(f" {CC.WARNING} * {CC.ENDC} Cant match Attribute."
                  f" Host has no Label {host_attr}")
            return False
        if attr_value != inv_attr_value:
            print(f" {CC.WARNING} * {CC.ENDC} Attribute '{host_attr}' "
                  f"is '{attr_value}' but '{inv_attr}' is '{inv_attr_value}'")
            return False
        return True

    def update_inventory(self, key, new_data, config=False):
        """
        Updates all inventory entries, with names who starting with given key.
        Ones not existing any more in new_data will be removed.
        Will also reset the Cache for the Host if some changes are detected.


        Args:
           key (string): Identifier for Inventory Attributes
           new_data (dict): Key:Value of Attributes.

        Returns:
            bool|None: True if the inventory changed, False if it was
            processed unchanged, None if the host was skipped because it
            did not pass the inventory match filter.
        """
        validate_mongo_key(key, "inventory")
        validate_mongo_keys(new_data, "inventory")
        if config and not self._inventory_match_passes(new_data, config):
            return None

        check_dict = {}
        # Prevent RuntimeError: dictionary changed size during iteration
        for name, value in list(self.inventory.items()):
            # Delete all existing keys of type
            if name and name.startswith(key+"__"):
                check_dict[name] = value
                del self.inventory[name]

        update_dict = {
            f"{key}__{self._fix_key(x)}": y
            for x, y in (new_data or {}).items()
        }
        if app.config['LABELS_ITERATE_FIRST_LEVEL']:
            for upd_key, value in list(update_dict.items()):
                if isinstance(value, dict):
                    for sub_key, sub_value in value.items():
                        update_dict[f'{upd_key}_{sub_key}'] = sub_value
                    del update_dict[upd_key]

        # We always set that, because we deleted before all with the key
        self.inventory.update(update_dict)

        # If the inventory is changed, the cache
        # is not longer valid
        changed = check_dict != update_dict
        if changed:
            # The host log gets the change when the host is saved
            self.cache = {}
        return changed

    def get_inventory(self, key_filter=False):
        """
        Return all Inventory Data of Host.

        Args:
            key_filter (string): Filter for entries starting with this string
        """
        if key_filter:
            return {key: value for key, value in self.inventory.items() \
                            if key.startswith(key_filter)}

        return self.inventory

    def add_log(self, entry):
        """
        Add Log Entry to Host log.
        Can be shown in Frontend in the Host View.


        Args:
            entry (string): Message
        """
        entries = self.log[:app.config['HOST_LOG_LENGTH']-1]
        self.log = [Host.log_line(entry)] + entries

    @staticmethod
    def log_line(entry):
        """A host log entry with the current time in front"""
        return log_line(entry)

    def set_inventory_attributes(self, account_name):
        """
        Sets inventory-related attributes for the host.

        This method updates the `inventory` dictionary with the provided account name and
        the host's last seen and last sync timestamps.

        Args:
            account_name (str): The name of the account to associate with the inventory.

        Side Effects:
            Modifies the `inventory` attribute of the host instance by setting the following keys:
                - 'syncer_account': The provided account name.
                - 'syncer_last_seen': The value of `self.last_import_seen`.
                - 'syncer_last_sync': The value of `self.last_import_sync`.
        """
        self.inventory['syncer_account'] = account_name
        self.inventory['syncer_last_seen'] = self.last_import_seen
        self.inventory['syncer_last_sync'] = self.last_import_sync

    def ensure_cmdb_default_fields(self):
        """Ensure configured CMDB default fields exist on this host/object."""
        configured_keys = list(get_cmdb_model_fields(self.object_type))

        if not configured_keys:
            return

        if self.cmdb_fields is None:
            self.cmdb_fields = []

        existing_keys = {
            entry.field_name for entry in self.cmdb_fields
            if getattr(entry, 'field_name', None)
        }

        for key in configured_keys:
            if key not in existing_keys:
                new_field = CmdbField()
                new_field.field_name = key
                self.cmdb_fields.append(new_field)

    def set_account(self, account_dict, import_id="N/A"):
        """
        Mark Host with Account he was fetched with.
        Prevent Overwrites if Host is importet from multiple sources.

        Args:
            account_dict (dict): Full Account Information
            import_id (string): Id of the current import run

        Returns:
            status (bool): Should Object be saved or not

        """
        # Lock native objects: reserved id, or (legacy) "cmdb" name with empty id.
        if self.source_account_id == CMDB_SOURCE_ACCOUNT_ID or \
           (self.source_account_name == CMDB_SOURCE_ACCOUNT_NAME and not self.source_account_id):
            print("Host is locked since in CMDB Mode")
            return False
        if not account_dict:
            raise ValueError("account_dict is required")

        account_id = account_dict['id']
        account_name = account_dict['name']
        is_object = account_dict.get('is_object', False)
        self.object_type = account_dict.get('object_type', 'auto')

        if account_dict.get('restrict_to') in ('inventorize', 'export'):
            # The account is not allowed to own hosts. Raised instead of
            # skipped so the run stops before the first host is written.
            raise HostError(f"Account {account_name} is restricted to "
                            f"{account_dict['restrict_to']} and must not import hosts")

        if account_dict.get('shadow_mode'):
            # Only importers going through update_import_host() know
            # shadow sources. Any other path would take the host over.
            raise HostError(f"Account {account_name} is a shadow source, "
                            "this importer does not support shadow sources")

        self._validate_import_name(account_dict, is_object)

        if account_dict['typ'] == 'from_api':
            self.no_autodelete = True

        if account_dict.get('cmdb_object'):
            self.no_autodelete = True
            self.ensure_cmdb_default_fields()

        self.apply_account_templates(account_dict.get('auto_apply_templates'))

        self.is_object = is_object
        self.last_import_id = import_id

        self.set_inventory_attributes(account_name)

        # Everthing Match already, make it short
        if self.source_account_id and self.source_account_id == account_id \
                            and self.source_account_name == account_name:
            return True

        # Nothing was set yet
        if not self.source_account_id:
            self.source_account_id = account_id
            self.source_account_name = account_name
            return True

        # If we are here, there is no match. Only a master account owns its
        # hosts exclusively, everybody else hands them over on import.
        if account_dict.get('is_master') or not account_is_master(self.source_account_id):
            self.source_account_id = account_id
            self.source_account_name = account_name
            return True

        # Owned by a master — the caller discards everything this run changed.
        report_master_skip(self.hostname, self.source_account_name)
        return False

    def save(self, *args, **kwargs):
        """
        Save the host — unless its attributes are built from shadow labels
        right now (see application.helpers.shadow_data). Whatever is
        computed then, the rule cache or a pool assignment, must never
        reach the stored host the exports read.
        """
        if shadow_view_active():
            return self
        return super().save(*args, **kwargs)

    @staticmethod
    def clear_shadow_data(**filters):
        """
        Remove the shadow source labels from the hosts matching
        `filters`. Returns how many hosts carried some.
        """
        return Host.objects(shadow_account_name__nin=[None, ''], **filters).update(
            unset__shadow_labels=True,
            unset__shadow_account_name=True,
        )

    def update_shadow(self, labels, account_dict):
        """
        Store the labels of a shadow source account next to the labels of
        the host. Nothing else of the host changes: owner, labels, cache
        and lifecycle stay as the current source left them.

        Hosts the syncer does not know yet are not created, a shadow
        source must never add a host to an export.

        Returns:
            bool: True if the shadow labels were stored
        """
        if not self.pk:
            print(f"Host {self.hostname} not in Syncer, shadow data ignored")
            report_unknown_host(self.hostname, account_dict['name'])
            return False
        label_dict = self._normalize_labels(labels)
        # Written as an update of the two fields only, so a save of the
        # rest of the document can not slip in by accident.
        Host.objects(pk=self.pk).update(
            set__shadow_labels=label_dict,
            set__shadow_account_name=account_dict['name'],
        )
        self.shadow_labels = label_dict
        self.shadow_account_name = account_dict['name']
        return True


    def set_import_sync(self):
        """
        Mark that a sync for this host was needed to import
        """
        self.last_import_sync = datetime.datetime.utcnow()
        # Delete Cache if new Data is imported
        self.cache = {}

    def refresh_cached_seen_timestamps(self):
        """
        Write the current import timestamps into the cached attribute sets.

        ``Plugin.get_attributes()`` hands out
        ``cache['<engine>_hostattribute']['attributes']`` unchanged for as
        long as that slot exists, so a host with a warm cache served a rule
        the timestamps of the run that filled it: an expression asking how
        long ago the host was last seen kept answering with that day
        forever. Dropping the cache here instead would be correct too, but
        an import stamps every host it finds on every run, so the next
        export would recompute the whole fleet even when nothing about it
        changed. Only these two values age on their own, so only they are
        written back — every other cache slot is left untouched.

        Indexes into the cache step by step on purpose: MongoEngine only
        marks a ``DictField`` as changed when a nested dict is reached
        through ``__getitem__``, so a write via ``values()`` would never be
        saved.
        """
        if not self.last_import_seen and not self.last_import_sync:
            return
        for slot_name in list(self.cache.keys()):
            slot = self.cache[slot_name]
            if not isinstance(slot, dict) or 'attributes' not in slot:
                continue
            attributes = slot['attributes']
            if not isinstance(attributes, dict) or 'all' not in attributes:
                continue
            all_attributes = attributes['all']
            if not isinstance(all_attributes, dict):
                continue
            if self.last_import_seen:
                all_attributes['syncer_last_seen'] = self.last_import_seen
            if self.last_import_sync:
                all_attributes['syncer_last_sync'] = self.last_import_sync

    def mark_inventorized(self, changed=False):
        """
        Stamp the import-seen (and, when the inventory actually changed,
        import-sync) timestamps for an inventorize run.

        Unlike set_import_seen()/set_import_sync() this only touches the
        timestamps and deliberately leaves lifecycle state untouched: an
        inventorize source is secondary, so it must never resurrect a host
        the primary import source archived or flip its stale flag. The
        cache is already invalidated by update_inventory() on change; when
        it survives, the new timestamps are written into it.
        """
        now = datetime.datetime.utcnow()
        self.last_import_seen = now
        if changed:
            self.last_import_sync = now
        self.refresh_cached_seen_timestamps()

    def set_import_seen(self):
        """
        Mark that this host was found on import. New / legacy hosts
        without a lifecycle state are flipped to 'active'. A host that
        was *automatically* archived (not seen on import / stale auto-
        archive) is restored to 'active' now that it is back in the
        source. A manual UI delete or an explicit non-active state
        (decommissioned, manually archived) is left alone so a fresh
        import can't undo an operator decision.
        """
        self.last_import_seen = datetime.datetime.utcnow()
        self.refresh_cached_seen_timestamps()
        if self.deleted_at and self._was_auto_archived():
            self.restore('active', reason='seen on import again')
        if not self.lifecycle_state:
            self.lifecycle_state = 'active'
        # Fresh import contradicts an earlier "stale" verdict.
        if self.is_stale:
            self.is_stale = False
            self.stale_since = None

    def soft_delete(self, reason=None):
        """
        Mark the host as deleted without removing the document. Sets
        `deleted_at`, transitions lifecycle to 'archived' and stores the
        reason. Restorable via `restore()`. No-op if already soft-deleted.

        Returns:
            bool: True if the host was newly archived, False if already.
        """
        if self.deleted_at:
            return False
        now = datetime.datetime.utcnow()
        self.deleted_at = now
        self.delete_reason = (reason or '')[:255]
        if self.lifecycle_state != 'archived':
            self.lifecycle_state = 'archived'
            self.lifecycle_state_changed_at = now
        suffix = f" ({reason})" if reason else ''
        self.add_log(f"Soft-deleted{suffix}")
        return True

    def restore(self, new_state='active', reason=None):
        """
        Reverse a `soft_delete`. Clears the deletion bookkeeping and
        moves the host into `new_state` (defaults to 'active'). `reason`
        goes into the host log, like the one of `soft_delete`.

        Returns:
            bool: True if the host was deleted before, False otherwise.
        """
        if not self.deleted_at:
            return False
        self.deleted_at = None
        self.delete_reason = None
        # Otherwise the next stale check or maintenance run archives it again:
        # the days until a host counts as unseen start anew from here.
        self.is_stale = False
        self.stale_since = None
        if self.last_import_seen:
            self.last_import_seen = datetime.datetime.utcnow()
            self.refresh_cached_seen_timestamps()
        if self.lifecycle_state == 'archived':
            self.set_lifecycle_state(new_state)
        suffix = f" ({reason})" if reason else ''
        self.add_log(f"Restored to {new_state}{suffix}")
        return True

    def _was_auto_archived(self):
        """True if the current archival was done by an automatic path
        (not seen on import / stale auto-archive), not a manual UI
        delete — only those are reversed automatically on re-import.
        """
        reason = self.delete_reason or ''
        return any(reason.startswith(prefix)
                   for prefix in AUTO_ARCHIVE_REASON_PREFIXES)

    def set_lifecycle_state(self, new_state):
        """
        Set Lifecycle state and stamp the change timestamp.

        Returns:
            bool: True if the state actually changed, False otherwise.
        """
        valid = {choice[0] for choice in LIFECYCLE_STATES}
        if new_state not in valid:
            raise HostError(f"Unknown lifecycle state: {new_state}")
        if self.lifecycle_state == new_state:
            return False
        self.lifecycle_state = new_state
        self.lifecycle_state_changed_at = datetime.datetime.utcnow()
        return True

    def add_relation(self, target, rtype, source='manual'):
        """
        Add a typed relation to `target`. Self-edges are rejected and
        existing edges of the same (type, target) pair are deduped.

        Returns:
            bool: True if a new edge was appended, False otherwise.
        """
        if not target or target.pk == self.pk:
            return False
        valid = {choice[0] for choice in RELATION_TYPES}
        if rtype not in valid:
            raise HostError(f"Unknown relation type: {rtype}")
        if target.object_type == 'template':
            raise HostError(f"{target.hostname} is a template, "
                            "a relation needs a host or object")
        for existing in (self.relations or []):
            existing_target = relation_target(existing)
            if existing.type == rtype and existing_target \
                    and existing_target.pk == target.pk:
                return False
        rel = HostRelation(type=rtype, target_host=target, source=source)
        if self.relations is None:
            self.relations = []
        self.relations.append(rel)
        self.add_log(f"Relation +{rtype} -> {target.hostname}")
        return True

    def remove_relation(self, target, rtype):
        """
        Remove a (type, target) edge. Returns True if anything dropped.
        """
        if not target or not self.relations:
            return False
        before = len(self.relations)
        self.relations = [
            rel for rel in self.relations
            if not (rel.type == rtype and relation_target(rel)
                    and relation_target(rel).pk == target.pk)
        ]
        if len(self.relations) != before:
            self.add_log(f"Relation -{rtype} -> {target.hostname}")
            return True
        return False

    def set_import_relation(self, rtype, target_name, source):
        """
        Keep the one relation of type `rtype` an import sets for this
        host: to the host `target_name`. A relation of that type from the
        same `source` to another host goes, so a VM that moved follows
        its new host. `target_name` is the name in the source system, a
        host renamed on import is found by its import name. Without a
        target name, or with a name the Syncer has no host or object
        for, the relation of `source` is removed.
        Relations of other sources, like manual ones, stay.

        Only in CMDB mode, the only mode that shows relations.

        Returns:
            bool: True if the relations changed.
        """
        if not app.config.get('CMDB_MODE'):
            return False
        target = None
        if target_name:
            # The name of the source, which a hostname rewrite may have
            # changed on import: that host keeps it in import_name
            target = Host.objects(hostname=target_name,
                                  object_type__ne='template').first() \
                or Host.objects(import_name=target_name,
                                object_type__ne='template').first()
        changed = False
        for rel in list(self.relations or []):
            if rel.type != rtype or rel.source != source:
                continue
            current = relation_target(rel)
            if target and current and current.pk == target.pk:
                continue
            self.relations.remove(rel)
            name = current.hostname if current else 'deleted host'
            self.add_log(f"Relation -{rtype} -> {name}")
            changed = True
        if target and self.add_relation(target, rtype, source=source):
            changed = True
        return changed

    def get_dependents(self, rtype='depends_on'):
        """
        Return Hosts that point at this host with `rtype` — i.e. the
        inbound edges. Used by the Detail view to render an Impact
        Chain ("if I take this host down, who else breaks").
        """
        if not self.pk:
            return []
        return list(Host.objects(__raw__={'relations': {'$elemMatch': {
            'type': rtype, 'target_host': self.pk,
        }}}))


# A host records when it was created, no matter which path saved it.
signals.pre_save.connect(stamp_create_time, sender=Host)

# A host gets and loses the templates with conditions whenever the data
# they look at changes, whichever path saved it.
signals.pre_save.connect(apply_condition_templates_on_save, sender=Host)

# Template values live in every consumer's attribute cache, so editing a
# template has to invalidate it — no matter which entry point wrote it.
signals.post_save.connect(clear_consumer_cache, sender=Host)

# Whatever changed on a host goes into its log when it is saved, whichever
# path saved it. Connected after the condition templates, so the log sees
# the templates they add.
signals.post_init.connect(take_snapshot, sender=Host)
signals.pre_save.connect(log_changes, sender=Host)
signals.post_save.connect(take_snapshot, sender=Host)
