"""
Add Hosts into CMK Version 2 Installations
"""
# pylint: disable=too-many-lines,duplicate-code
import ast
import datetime
import math
import multiprocessing
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn
from application import app, logger, log, init_db
from application.models.host import Host
from application.models.host_change_log import log_push
from application.plugins.checkmk.cmk2 import CMK2, CmkException
from application.plugins.checkmk.cmk_rules import folder_within_scope
import application.plugins.checkmk.snmp_credentials as snmp
from application.modules.debug import ColorCodes as CC


def merge_folder_attributes(existing, new):
    """
    Deep-merge two Checkmk folder attribute dicts.

    Several hosts can land in the same folder while each contributes its own
    folder options (see ``handle_extra_folder_options``). The most common case
    is WATO permissions: every host adds its own contact groups via
    ``folder|{'contactgroups': {'groups': ['team_a'], 'use': True}}``. Without
    merging the first host to touch the folder would win and every following
    host's groups would be silently dropped.

    Merge rules:
      * nested dicts are merged recursively (so ``contactgroups`` accumulates),
      * lists are unioned keeping first-seen order and dropping duplicates
        (so ``contactgroups.groups`` becomes the union of every host's groups),
      * scalars keep the first value seen — two hosts cannot pick one title,
        ``site`` or ``use`` flag, so the deterministic choice is first-wins.

    Args:
        existing (dict): attributes recorded so far for the folder.
        new (dict): attributes contributed by the current host.

    Returns:
        dict: the merged attributes (a fresh dict; inputs are not mutated).
    """
    if not isinstance(existing, dict) or not isinstance(new, dict):
        return existing
    merged = dict(existing)
    for key, new_value in new.items():
        if key not in merged:
            merged[key] = new_value
            continue
        cur_value = merged[key]
        if isinstance(cur_value, dict) and isinstance(new_value, dict):
            merged[key] = merge_folder_attributes(cur_value, new_value)
        elif isinstance(cur_value, list) and isinstance(new_value, list):
            merged[key] = cur_value + [x for x in new_value if x not in cur_value]
        # else: scalar or type mismatch -> keep the first value (deterministic)
    return merged


# Checkmk folder attributes that really hold a boolean. Every other attribute
# a folder option sets is text (custom attributes such as a city or street,
# the title, the site) or a structure (contact groups, labels, parents).
BOOLEAN_FOLDER_ATTRIBUTES = ('bake_agent_package',)

# Cache group of the record: folder -> attribute names the rules set
FOLDER_RECORD_GROUP = 'folder_attributes'


def drop_unset_folder_values(folder, attributes):
    """
    Remove folder options whose value is True, False or None.

    Such a value is what a template renders when the host has no data for
    it, e.g. ``{'city': {{ city }}}`` for a host whose city is False. Checkmk
    accepts it on write, but Checkmk 2.5 then fails to list any folder at all
    ("Not a valid string."), which stops every following export. A tag group
    may be unset with None, and ``BOOLEAN_FOLDER_ATTRIBUTES`` keep their
    booleans.

    Args:
        folder (str): folder path, only used for the warning.
        attributes: the parsed folder options.

    Returns:
        tuple: (the options to keep, the names of the dropped ones)
    """
    if not isinstance(attributes, dict):
        return attributes, []
    kept = {}
    dropped = []
    for name, value in attributes.items():
        allowed = (value is None and str(name).startswith('tag_')) or \
            (isinstance(value, bool) and name in BOOLEAN_FOLDER_ATTRIBUTES)
        if (value is None or isinstance(value, bool)) and not allowed:
            dropped.append(name)
            logger.warning("Folder option %r of %s is %r, not sent to Checkmk",
                           name, folder, value)
            continue
        kept[name] = value
    return kept, dropped


def is_unreadable_folder_error(exc):
    """
    True when Checkmk failed to show folder data it stored itself.

    Checkmk 2.5 answers with a crash report ("Mismatch between endpoint and
    internal data format") when a folder holds a value its own schema no
    longer accepts, e.g. a boolean for a text attribute.
    """
    return 'Mismatch between endpoint and internal data format' in str(exc)


# pylint: disable=too-many-instance-attributes,too-many-public-methods
def export_labels(label_prefix, attributes):
    """
    The labels the export gives a host: its filtered attributes with the
    label prefix, and the cmdbsyncer/ attributes. The cmdb_syncer label
    with the account comes on top.
    """
    labels = {f"{label_prefix}{k}": str(v).replace(':', '-')
              for k, v in attributes['filtered'].items()}
    labels.update({x: y for x, y in attributes['all'].items()
                   if x.startswith('cmdbsyncer/')})
    if app.config['CMK_LOWERCASE_LABEL_VALUES']:
        labels = {k: v.lower() for k, v in labels.items()}
    return labels


class SyncCMK2(CMK2):
    """
    Synchronization class for CheckMK version 2.x installations.

    This class handles the complete synchronization process between CMDB Syncer
    and CheckMK monitoring systems. It manages host creation, updates, deletion,
    cluster management, folder operations, and attribute synchronization with
    support for bulk operations and multiprocessing.

    Attributes:
        bulk_creates (list): Queue for bulk host creation operations
        bulk_updates (list): Queue for bulk host update operations
        disabled_hosts (list): List of hosts that are disabled/ignored
        synced_hosts (list): List of successfully synchronized hosts
        clusters (list): Queue for cluster creation operations
        cluster_updates (list): Queue for cluster update operations
        label_prefix (str|bool): Prefix for host labels, False if not used
        only_update_prefixed_labels (bool): Whether to only update prefixed labels
        dont_update_prefixed_labels (bool): Whether to avoid updating prefixed labels
        num_created (int): Counter for created hosts
        num_updated (int): Counter for updated hosts
        num_deleted (int): Counter for deleted hosts
        console (callable): Console output function for progress reporting
        limit (bool): Whether sync is running in limited mode

    Inherits from:
        CMK2: Base class providing CheckMK API functionality
    """

    label_prefix = False
    only_update_prefixed_labels = False
    dont_update_prefixed_labels = False

    console = print

    limit = False

    def __init__(self, account=False, probe_version=True):
        super().__init__(account, probe_version=probe_version)
        # Per-instance run state. Keeping these on the class caused queues
        # and counters to leak between accounts / repeated runs in one
        # process, which in turn triggered wrong cleanup and duplicate
        # create/update actions.
        self.bulk_creates = []
        self.bulk_updates = []
        self.disabled_hosts = []
        self.synced_hosts = []
        # Hosts whose calculation failed: unknown, so never to be cleaned up
        self.failed_hosts = []
        self.clusters = []
        self.cluster_updates = []
        self.num_created = 0
        self.num_updated = 0
        self.num_deleted = 0
        # Delete even more hosts than dont_delete_hosts_if_more_then allows
        self.force_delete = False
        # Set when sending a failed bulk request host by host did not help
        self.bulk_fallback_stopped = False
        # Lazy per-run map of Project name -> allows this
        # account (see project_denied_for_account).
        self._project_allows_account = None
        # Folder -> option names a rule gave no text value (see
        # drop_unset_folder_values); they are removed from the folder.
        self.dropped_folder_values = {}
        # Set when Checkmk cannot list its folders (see fetch_checkmk_folders)
        self.folder_listing_failed = False
        # Hashes of the SNMP credentials sent (see snmp_credentials), and
        # the hosts and folders whose write failed in this run
        self.snmp_state = snmp.SentState(None)
        self.write_failed = set()

    def __getstate__(self):
        # multiprocessing pickles ``self`` for every task dispatched via
        # pool.apply_async(self.calculate_host_actions, ...). The caches
        # prefetched in run() before the pool (checkmk_hosts, existing
        # folders and the bulk queues) can hold one entry per host; with
        # them on the pickled state the pipe into each worker grew
        # O(hosts²) and made "Calculating Hostrules and Attributes"
        # balloon on large installations. The worker only needs the rule
        # engines and config, so strip the bulk caches here and re-init
        # them empty on the worker side so any incidental attribute
        # access keeps working.
        state = self.__dict__.copy()
        for key, empty in (
            ('checkmk_hosts', {}),
            ('existing_folders', []),
            ('existing_folders_attributes', {}),
            ('custom_folder_attributes', {}),
            ('bulk_creates', []),
            ('bulk_updates', []),
            ('synced_hosts', []),
            ('clusters', []),
            ('cluster_updates', []),
            ('disabled_hosts', []),
            ('snmp_state', None),
        ):
            if key in state:
                state[key] = empty
        return state

    @staticmethod
    def chunks(lst, n):
        """
        Split a list into smaller chunks of specified size.

        Args:
            lst (list): List to be chunked
            n (int): Size of each chunk

        Yields:
            list: Successive n-sized chunks from the input list
        """
        for i in range(0, len(lst), n):
            yield lst[i:i + n]

#   .-- Get Host Actions
    def get_host_actions(self, db_host, attributes, persist_cache=True):
        """
        Get CheckMK-specific actions for a database host.

        Processes the host and its attributes through configured action rules
        to determine what operations need to be performed in CheckMK.

        Args:
            db_host (Host): Database host object
            attributes (dict): Host attributes dictionary

        Returns:
            dict: Dictionary of actions to be performed for this host
        """
        return self.actions.get_outcomes(
            db_host,
            attributes,
            persist_cache=persist_cache,
        )

#.

    def handle_extra_folder_options(self, full_path):
        """
        Parse and handle extra folder configuration options from path strings.

        Processes folder paths that contain embedded configuration options
        (separated by |) and adds them to the custom folder attributes.

        Multiple hosts can feed the same folder with different options. Their
        attributes are merged (see ``merge_folder_attributes``) instead of
        first-host-wins, so e.g. contact groups from every host accumulate on
        the folder for WATO permissions.

        Args:
            full_path (str): Folder path potentially containing extra options
                           Format: "folder|{option1: value1, option2: value2}"
        """
        config_path = ""
        for current_path in full_path.split('/'):
            splitted = current_path.split('|')
            folder = splitted[0].strip()
            if folder:
                config_path += "/" + folder
                if len(splitted) == 2:
                    # Admin-editable move_folder / create_folder values —
                    # a malformed suffix would otherwise abort the host
                    # export for every host that touches this rule.
                    try:
                        parsed = ast.literal_eval(splitted[1])
                    except (ValueError, SyntaxError) as exc:
                        logger.error(
                            "Skipping malformed folder option at %r: %r (%s)",
                            config_path, splitted[1], exc,
                        )
                        # Loud on the console — a malformed dict (e.g. a doubled
                        # '}}') was silently swallowed before, so the folder just
                        # never got its attributes with no visible reason.
                        print(f"{CC.FAIL} !! {CC.ENDC}Ignoring malformed folder "
                              f"option for {config_path}: {splitted[1]!r} "
                              f"({exc}) - check for a stray/missing brace")
                        self.log_details.append(
                            ('error', f'Malformed folder option for {config_path}: '
                                      f'{splitted[1]} ({exc})'))
                        log.log(
                            "Skipping malformed folder option",
                            details=[
                                ('path', config_path),
                                ('value', splitted[1]),
                                ('error', str(exc)),
                            ],
                            source="Checkmk Export",
                        )
                        continue
                    parsed = self._resolve_folder_snmp(config_path, parsed)
                    parsed, dropped = drop_unset_folder_values(config_path, parsed)
                    if dropped:
                        self._report_dropped_folder_values(config_path, dropped)
                    existing = self.custom_folder_attributes.get(config_path)
                    if existing is None:
                        self.custom_folder_attributes[config_path] = parsed
                    else:
                        self.custom_folder_attributes[config_path] = \
                            merge_folder_attributes(existing, parsed)


    def _resolve_folder_snmp(self, folder, options):
        """
        Replace the folder option snmp_credentials, the name of a global
        Secret Store entry, with the snmp_community value it holds.
        """
        if not isinstance(options, dict) or snmp.FOLDER_OPTION not in options:
            return options
        options = dict(options)
        name = str(options.pop(snmp.FOLDER_OPTION) or '').strip()
        value = snmp.resolve(name)
        if value is None:
            self.log_details.append(
                ('error', f'Folder {folder}: no SNMP Credentials entry {name!r} '
                          'in the Secret Store'))
        else:
            options[snmp.ATTRIBUTE] = value
        return options

    def _report_dropped_folder_values(self, folder, dropped):
        """
        Remember the folder options left out for having no value, and tell
        the admin once per folder and attribute, so a rule rendering False
        for thousands of hosts does not flood the console and the log.
        """
        known = self.dropped_folder_values.setdefault(folder, [])
        new = [name for name in dropped if name not in known]
        if not new:
            return
        known.extend(new)
        names = ", ".join(new)
        print(f"{CC.WARNING} !! {CC.ENDC}Folder option {names} for {folder} "
              "has no text value (True, False or None) and is not sent to "
              "Checkmk, check the Move to Folder rule and the host data")
        self.log_details.append(
            ('error', f'Folder option without value for {folder}: {names}'))
        log.log(
            "Folder option without value not sent to Checkmk",
            details=[('path', folder), ('attributes', names)],
            source="Checkmk Export",
        )

    @staticmethod
    def _folder_attr_satisfied(target, current):
        """
        True when ``target`` is already reflected by ``current`` (the value
        Checkmk returns for the folder), so no update is needed.

        Checkmk fills dict-valued attributes with extra default keys it was
        never sent — e.g. ``contactgroups={'groups': [...], 'use': True}``
        comes back as ``{..., 'use_for_services': False, 'recurse_use':
        False, 'recurse_perms': False}``. A plain ``==`` then reports a
        change on every export and re-PUTs the folder each run. For dicts
        we therefore only require the keys we actually set to match;
        Checkmk's own additions are ignored.
        """
        if isinstance(target, dict) and isinstance(current, dict):
            return all(
                key in current
                and SyncCMK2._folder_attr_satisfied(value, current[key])
                for key, value in target.items()
            )
        return target == current

    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
    def handle_folders(self):
        """
        Update CheckMK folders with custom attributes and titles.

        Processes all folders that need attribute updates or title changes,
        making the necessary API calls to synchronize folder configuration
        with CheckMK.
        """

        print(f"{CC.OKGREEN} -- {CC.ENDC}Check if we need to update Folders")
        record_entry, recorded = self._load_folder_record()
        cleanup = self._folder_cleanup_allowed()
        folders = dict(self.custom_folder_attributes)
        if cleanup:
            for path in recorded:
                folders.setdefault(path, {})
        new_record = {}
        for folder_name, target_attributes in folders.items():
            managed = {name for name in target_attributes if name != 'title'}
            left_out = recorded.get(folder_name, set()) - managed
            # Kept until the folder is done, so a failed run retries
            new_record[folder_name] = managed | left_out
            if folder_name not in self.custom_folder_attributes and \
                    folder_name not in self.existing_folders_attributes:
                # No host goes there and Checkmk no longer has the folder
                del new_record[folder_name]
                continue
            if self.folder_listing_failed and \
                    folder_name not in self.existing_folders_attributes and \
                    not self._read_folder(folder_name, target_attributes):
                continue
            add_attributes = {}
            update_attributes = {}
            cmk_attributes = self.existing_folders_attributes.get(folder_name, {})
            # A value the rule gave no text is not sent, but when the folder
            # already holds such a value (a boolean where Checkmk expects
            # text) it is removed, so Checkmk 2.5 can list the folder again.
            remove_attributes = [
                name for name in self.dropped_folder_values.get(folder_name, [])
                if name in cmk_attributes and name not in target_attributes
                and (cmk_attributes[name] is None
                     or isinstance(cmk_attributes[name], bool))
            ]
            # An attribute a rule set in an earlier export and no rule sets
            # any more (e.g. contact groups) is removed from the folder.
            removable = cleanup and folder_within_scope(
                folder_name, self.config.get('limit_by_folders'))
            if removable:
                remove_attributes += [
                    name for name in sorted(left_out)
                    if name in cmk_attributes and name not in remove_attributes]
            for attr_name, attr_value in target_attributes.items():
                if attr_name == snmp.ATTRIBUTE:
                    if not self.snmp_state.unchanged('folder', folder_name, attr_value,
                                                     cmk_attributes.get(attr_name)):
                        update_attributes[attr_name] = attr_value
                    continue
                if attr_name not in cmk_attributes:
                    add_attributes[attr_name] = attr_value
                else:
                    cmk_attr_value = cmk_attributes[attr_name]
                    if not self._folder_attr_satisfied(attr_value, cmk_attr_value):
                        update_attributes[attr_name] = attr_value
            folder_name_url = folder_name.replace('/', '~')
            url = f'/objects/folder_config/{folder_name_url}'
            curren_folder = {}
            etag = None
            if add_attributes or update_attributes or remove_attributes:
                # get current E-Tag
                try:
                    curren_folder, headers = self.request(url)
                except CmkException as exp:
                    self.log_details.append(('error', f'GET Folder Exception: {exp}'))
                    continue
                if not curren_folder:
                    continue
                etag = headers['etag']
            if 'title' in update_attributes and \
                curren_folder.get('title') != update_attributes['title']:
                new_title = update_attributes['title']
                payload = {
                    'title' : new_title,
                }
                update_headers = {
                    'if-match': etag,
                }
                try:
                    _, headers = self.request(url, method="PUT",
                                 data=payload,
                                 additional_header=update_headers)
                except CmkException as exp:
                    self._log_folder_error(folder_name, 'set title', exp)
                    continue
                print(f"{CC.OKGREEN} *{CC.ENDC} Update Title: {folder_name} to '{new_title}'")
                del update_attributes['title']
                etag = headers['etag']
            # Both new and changed attributes go through update_attributes
            # (merge semantics). Never send 'attributes' to an existing folder:
            # that key REPLACES the whole set, wiping attributes the syncer does
            # not know about (tags, SNMP settings, ...).
            changed_attributes = {**add_attributes, **update_attributes}
            if changed_attributes or remove_attributes:
                payload = {}
                if changed_attributes:
                    payload['update_attributes'] = changed_attributes
                if remove_attributes:
                    payload['remove_attributes'] = remove_attributes
                update_headers = {
                    'if-match': etag,
                }
                if snmp.ATTRIBUTE in changed_attributes:
                    self.snmp_state.sending('folder', folder_name,
                                            changed_attributes[snmp.ATTRIBUTE])
                try:
                    self.request(url, method="PUT",
                             data=payload,
                             additional_header=update_headers)
                except CmkException as exp:
                    self.write_failed.add(folder_name)
                    self._log_folder_error(folder_name, 'update attributes', exp)
                    continue
                shown = {**payload, 'update_attributes': snmp.masked(changed_attributes)}
                print(f"{CC.OKGREEN} *{CC.ENDC} Updated Attributes on Folder: {folder_name} "\
                      f"({shown})")
            if removable:
                new_record[folder_name] = managed
        if not cleanup:
            for path, names in recorded.items():
                new_record[path] = new_record.get(path, set()) | names
        self._save_folder_record(record_entry, recorded, new_record)

    def _folder_cleanup_allowed(self):
        """
        True when this export knows the folder options of every host, so an
        attribute no rule sets any more can be removed from its folder.
        """
        return bool(self.config.get('ref')) and not self.limit \
            and not self.failed_hosts \
            and not self.folder_listing_failed

    def _load_folder_record(self):
        """
        Read which folder attributes the rules set in earlier exports.

        Returns:
            tuple: (the cache entry or None, dict folder -> set of names)
        """
        if not self.config.get('ref'):
            return None, {}
        # pylint: disable-next=import-outside-toplevel
        from application.plugins.checkmk.models import CheckmkObjectCache
        entry = CheckmkObjectCache.objects(
            cache_group=FOLDER_RECORD_GROUP, account=self.config['ref']).first()
        folders = entry.content.get('folders') if entry else None
        if not isinstance(folders, list):
            return entry, {}
        return entry, {path: set(names) for path, names in folders}

    def _save_folder_record(self, entry, recorded, new_record):
        """
        Store which folder attributes the rules set, when it changed.
        The folders are a list, a folder path is no valid Mongo key.
        """
        new_record = {path: names for path, names in new_record.items() if names}
        if not self.config.get('ref') or new_record == recorded:
            return
        if entry is None:
            # pylint: disable-next=import-outside-toplevel
            from application.plugins.checkmk.models import CheckmkObjectCache
            entry = CheckmkObjectCache(cache_group=FOLDER_RECORD_GROUP,
                                       account=self.config['ref'])
        entry.content = {'folders': [[path, sorted(names)]
                                     for path, names in sorted(new_record.items())]}
        entry.save()

    def _read_folder(self, folder_name, target_attributes):
        """
        Read one folder when the folder list could not be read.

        Returns True when its attributes are now known. A folder Checkmk
        cannot read either is repaired right away and False returned.
        """
        url = f"/objects/folder_config/{folder_name.replace('/', '~')}"
        try:
            folder, _ = self.request(url)
        except CmkException as exp:
            if is_unreadable_folder_error(exp):
                self._repair_unreadable_folder(folder_name, target_attributes)
            else:
                self._log_folder_error(folder_name, 'read the folder', exp)
            return False
        if not folder:
            return False
        attributes = dict(folder.get('extensions', {}).get('attributes', {}))
        attributes['title'] = folder.get('title')
        self.existing_folders_attributes[folder_name] = attributes
        return True

    def _repair_unreadable_folder(self, folder_name, target_attributes):
        """
        Write the folder options into a folder Checkmk cannot read.

        Checkmk 2.5 fails to show a folder holding e.g. a boolean where it
        expects text. Its ETag cannot be read, so the update is sent with
        ``If-Match: *``. The rule's values replace the broken ones, and the
        options the rule gave no value are removed.
        """
        attributes = dict(target_attributes)
        payload = {}
        if 'title' in attributes:
            payload['title'] = attributes.pop('title')
        if attributes:
            payload['update_attributes'] = attributes
        remove = [name for name in self.dropped_folder_values.get(folder_name, [])
                  if name not in attributes]
        if not payload and not remove:
            self._log_folder_error(
                folder_name, 'be read',
                'Checkmk cannot read this folder and no rule sets its '
                'attributes, fix it in Checkmk')
            return
        url = f"/objects/folder_config/{folder_name.replace('/', '~')}"
        header = {'If-Match': '*'}
        attempts = [payload]
        error = None
        if remove:
            # Checkmk refuses the whole update when one of the removed
            # attributes is not set on the folder, so try without them too.
            attempts.insert(0, {**payload, 'remove_attributes': remove})
        for attempt in attempts:
            if not attempt:
                continue
            try:
                self.request(url, method="PUT", data=attempt,
                             additional_header=header)
            except CmkException as exp:
                error = exp
                continue
            print(f"{CC.OKGREEN} *{CC.ENDC} Repaired unreadable Folder: "
                  f"{folder_name} ({attempt})")
            self.log_details.append(
                ('info', f'Repaired unreadable folder {folder_name}'))
            return
        self._log_folder_error(folder_name, 'repair the unreadable folder', error)

    def _log_folder_error(self, folder_name, action, exp):
        """
        Surface a folder-attribute API failure loudly.

        Checkmk rejects folder attributes it cannot resolve — most commonly a
        contact group that does not exist yet (``Group missing: '...'``). Such
        failures used to be swallowed into a log detail with a misleading
        "Create Folder Exception" label while the optimistic "Add Attributes"
        line had already been printed, so a run looked fine but the folder
        never changed. Now the failure is printed in red on the console and
        recorded with a clear, correctly-labelled log entry.
        """
        message = f"Folder {folder_name}: could not {action} - {exp}"
        print(f"{CC.FAIL} !! {CC.ENDC}{message}")
        self.log_details.append(('error', message))




    def _continue_without_folder_list(self, exc):
        """
        Keep the export going when Checkmk cannot list its folders.

        One folder with a value Checkmk no longer accepts breaks the whole
        folder list. The export then learns the folders from the hosts and
        reads (or repairs) each folder it sets attributes on by itself.
        """
        self.folder_listing_failed = True
        message = ("Checkmk cannot list its folders, one of them holds a value "
                   "it no longer accepts. Continuing with the folders of the "
                   f"hosts and repairing the folders the rules manage ({exc})")
        print(f"{CC.WARNING} !! {CC.ENDC}{message}")
        self.log_details.append(('error', message))

    def _folders_from_hosts(self):
        """
        Fill ``existing_folders`` from the folders the hosts are in.
        """
        known = set(self.existing_folders)
        for host in self.checkmk_hosts.values():
            path = ''
            for part in host.get('folder', '/').split('/'):
                if not part:
                    continue
                path += '/' + part
                if path not in known:
                    known.add(path)
                    self.existing_folders.append(path)
        if '/' not in known:
            self.existing_folders.append('/')

    def fetch_checkmk_hosts(self):
        """
        Retrieve all hosts currently configured in CheckMK.

        Uses either folder-based or global host fetching depending on
        configuration settings to populate the checkmk_hosts dictionary.
        """
        if app.config['CMK_GET_HOST_BY_FOLDER'] and not self.folder_listing_failed:
            # The folder-hosts endpoint
            # (objects/folder_config/<folder>/collections/hosts) does NOT
            # accept include_links — it hardcodes it to False internally.
            # Checkmk 2.4+ rejects the unknown query field with a Bad Request
            # ("include_links: Unknown field"); 2.3 and older silently
            # ignored it. So never send it on the per-folder fetch.
            self._fetch_checkmk_host_by_folder(
                extra_params="?effective_attributes=false")
        else:
            # The host_config collection endpoint does accept include_links
            # (2.3+); dropping the unused HATEOAS links shrinks the payload.
            extra_params = "?effective_attributes=false"
            if not self.checkmk_version.startswith('2.2'):
                extra_params += "&include_links=false"
            self.fetch_all_checkmk_hosts(extra_params=extra_params)


    def use_host(self, hostname, source_account_name):
        """
        Determine if a host should be included in the synchronization process.

        Applies configured filters including hostname limits and account filters
        to decide whether a host should be processed during sync.

        Args:
            hostname (str): Name of the host to check
            source_account_name (str): Source account name for the host

        Returns:
            bool: True if host should be synchronized, False otherwise
        """
        if self.config.get('limit_by_hostnames'):
            self.limit = True
            if hostname not in [x.strip() for x in self.config['limit_by_hostnames'].split(',')]:
                return False

        # Remove with 4.0
        if self.config.get('account_filter'):
            raise ValueError("Please migrate 'account_filter' to "\
                            "'limit_by_accounts' in Accounts settings")

        if self.config.get('limit_by_accounts'):
            filters = [x.strip() for x in self.config['limit_by_accounts'].split(',')]
            allowed_filters = [f for f in filters if not f.startswith('!')]
            denied_filters = [f[1:] for f in filters if f.startswith('!')]

            if denied_filters and source_account_name in denied_filters:
                return False

            if allowed_filters and source_account_name not in allowed_filters:
                return False

        return True

    def project_denied_for_account(self, project_name):
        """
        True when the host's assigned Project exists and its
        account filter disallows this export account — the host is then
        skipped like any other filtered host. Hosts without a project (or
        pointing at a since-deleted project) are unaffected: silently
        dropping a host over a dangling reference would be worse than
        exporting it.

        The project decisions are cached per run — one query for the
        first host, dict lookups for the rest.
        """
        if not project_name:
            return False
        if self._project_allows_account is None:
            # pylint: disable=import-outside-toplevel
            from .helpers import project_allows_account
            from application.models.project import Project
            self._project_allows_account = {
                project.name: project_allows_account(project, self.account_name)
                for project in Project.objects()
            }
        return not self._project_allows_account.get(project_name, True)

    def host_folder_in_scope(self, next_actions):
        """
        Decide whether a host's target folder is within the account's
        allowed folder scope (``limit_by_folders``).

        The scope is used to populate a Checkmk *test* instance with only the
        hosts of approved folders. Without ``limit_by_folders`` configured this
        always returns True, so normal (unscoped) exports are unaffected. The
        match is recursive: selecting ``/test`` also includes ``/test/linux``.

        The host's target folder is only known after the rule engine ran, so
        this runs on the calculated actions — not in ``use_host`` (which only
        sees hostname and source account).

        Args:
            next_actions (dict): Calculated rule outcomes for the host.

        Returns:
            bool: True if the host should be exported to this account.
        """
        folder = next_actions.get('move_folder') or '/'
        return folder_within_scope(folder, self.config.get('limit_by_folders'))

    def handle_clusters(self):
        """
        Process cluster creation and node updates.

        Creates new clusters that were queued during host processing and
        updates existing clusters with new node configurations.
        """
        print(f"{CC.OKBLUE} -- {CC.ENDC}Check if we need to handle Clusters")
        for cluster in self.clusters:
            self.create_cluster(*cluster)
        for cluster in self.cluster_updates:
            self.update_cluster_nodes(*cluster)

    def hosts_not_to_delete(self, hostnames):
        """
        The hosts of ``hostnames`` a rule with Don't Delete matches. They
        are left out of the export, so their rules are evaluated here,
        without the filter that may have dropped them. Only hosts that
        exist in the Syncer can match.
        """
        if not hostnames:
            return set()
        keep = set()
        host_filter, self.filter = self.filter, None
        try:
            for db_host in Host.objects(hostname__in=list(hostnames),
                                        deleted_at__exists=False):
                attributes = self.get_attributes(db_host, False)
                if attributes and self.get_host_actions(
                        db_host, attributes['all']).get('dont_delete'):
                    keep.add(db_host.hostname)
        finally:
            self.filter = host_filter
        return keep

    def in_dont_delete_folder(self, host_data):
        """
        Whether the Checkmk host lies in one of the folders of the account
        option dont_delete_hosts_in_folders, subfolders included.
        """
        folders = (self.config.get('dont_delete_hosts_in_folders') or '').strip()
        if not folders.strip(', '):
            return False
        folder = (host_data.get('extensions') or {}).get('folder') or '/'
        return folder_within_scope(folder, folders)

    # pylint: disable-next=too-many-branches
    def cleanup_hosts(self):
        """
        Remove hosts from CheckMK that are no longer in the source system.

        Identifies hosts with the cmdb_syncer label that weren't part of this
        sync run and deletes them from CheckMK, either individually or in bulk.
        Respects deletion limits and configuration settings.
        """

        ## Cleanup, delete Hosts from this Source who are not longer in our DB or synced
        # Get all hosts with cmdb_syncer label and delete if not in synced_hosts
        print(f"{CC.OKBLUE} -- {CC.ENDC}Check if we need to cleanup hosts")
        if app.config['CMK_DONT_DELETE_HOSTS']:
            print(f"{CC.WARNING} *{CC.ENDC} Deletion of Hosts is disabled by setting")
            return
        delete_list = []
        synced_hosts = {*self.synced_hosts, *self.failed_hosts}
        for host, host_data in self.checkmk_hosts.items():
            host_labels = host_data['extensions']['attributes'].get('labels',{})
            if host_labels.get('cmdb_syncer') == self.account_id:
                if host not in synced_hosts:
                    delete_list.append(host)
        in_kept_folder = {host for host in delete_list
                          if self.in_dont_delete_folder(self.checkmk_hosts[host])}
        for host in sorted(in_kept_folder):
            print(f"{CC.OKBLUE} *{CC.ENDC} Keeping host {host}: its folder is in "
                  f"dont_delete_hosts_in_folders")
        delete_list = [host for host in delete_list if host not in in_kept_folder]
        kept = self.hosts_not_to_delete(delete_list)
        for host in kept:
            print(f"{CC.OKBLUE} *{CC.ENDC} Keeping host {host}: Don't Delete")
        delete_list = [host for host in delete_list if host not in kept]
        for host in delete_list:
            print(f"{CC.WARNING} *{CC.ENDC} Going to Delete host {host}")

        if delete_limit := self.config.get('dont_delete_hosts_if_more_then'):
            if self.force_delete and len(delete_list) > int(delete_limit):
                print(f"{CC.WARNING} *{CC.ENDC} Deleting {len(delete_list)} hosts despite "
                      f"the limit of {delete_limit}: --force-delete")
            elif len(delete_list) > int(delete_limit):
                print(f"{CC.WARNING} *{CC.ENDC} Not deleting {len(delete_list)} hosts, "\
                      f"because limit is set to {delete_limit}")
                self.log_details.append(('error', f"Not deleting {len(delete_list)} hosts, "\
                                        f"because limit is set to {delete_limit}"))
                return

        if app.config['CMK_BULK_DELETE_HOSTS']:
            url = "/domain-types/host_config/actions/bulk-delete/invoke"
            chunk_size = app.config['CMK_BULK_DELETE_OPERATIONS']
            total = math.ceil(len(delete_list) / chunk_size) if delete_list else 0
            for count, chunk in enumerate(self.chunks(delete_list, chunk_size), start=1):
                print(f" * Send Bulk Request {count}/{total}")
                try:
                    self.request(url, data={'entries': chunk }, method="POST")
                except CmkException as exp:
                    self.log_details.append(("error", f"Host Bulk deletion failed: {exp}"))
                    print(f"{CC.WARNING} *{CC.ENDC} Bulk Host deletion failed failed {exp}")
                else:
                    self.num_deleted += len(chunk)
        else:
            for host in delete_list:
                url = f"/objects/host_config/{host}"
                try:
                    self.request(url, method="DELETE")
                    self.num_deleted += 1
                except CmkException as exp:
                    self.log_details.append(("error", f"Host deletion failed: {exp}"))
                    print(f"{CC.WARNING} *{CC.ENDC} Delete host {host} failed {exp}")
                else:
                    print(f"{CC.WARNING} *{CC.ENDC} Delete host {host}")


    def handle_host(self, db_host, host_actions, disabled_hosts):
        """
        Process a single host for synchronization (multiprocessing worker).

        Calculates host attributes and actions for a database host, adding
        results to shared dictionaries for later processing. This method
        is designed to run in separate processes.

        Args:
            db_host (Host): Database host object to process
            host_actions (dict): Shared dictionary for storing host actions
            disabled_hosts (list): Shared list for disabled/ignored hosts

        Returns:
            bool: True if host was processed successfully, False if ignored
        """
        attributes = self.get_attributes(db_host, 'checkmk')
        if not attributes:
            disabled_hosts.append(db_host.hostname)
            return False
        next_actions = self.get_host_actions(db_host, attributes['all'])
        host_actions[db_host.hostname] = (next_actions, attributes)
        return True

    def calculate_host_actions(self, db_host):
        """
        Calculate all sync data for one host and return it to the parent process.

        Returning plain data avoids the multiprocessing Manager overhead from
        shared dict/list proxies during large sync runs.
        """
        attributes = self.get_attributes(db_host, 'checkmk', persist_cache=False)
        if not attributes:
            self.flush_host_cache(db_host)
            return db_host.hostname, False, None
        next_actions = self.get_host_actions(
            db_host,
            attributes['all'],
            persist_cache=False,
        )
        self.flush_host_cache(db_host)
        return db_host.hostname, True, (next_actions, attributes)


    def handle_cmk_folder(self, next_actions, stays=False):
        """
        Determine and create the target folder for a host.

        Processes folder-related actions including folder creation and movement,
        ensuring the target folder exists in CheckMK before host operations.

        Args:
            next_actions (dict): Dictionary of actions for the current host
            stays (bool): The host does not land in its target folder (see
                _lands_in_target): the folder is neither created nor given
                its options.

        Returns:
            str: Target folder path for the host
        """
        folder = '/'

        if not stays and '{' in next_actions.get('extra_folder_options', ''):
            self.handle_extra_folder_options(next_actions['extra_folder_options'])
        if 'create_folder' in next_actions:
            if '{' in next_actions.get('create_folder_extra_folder_options', ''):
                self.handle_extra_folder_options(next_actions['create_folder_extra_folder_options'])
            create_folder = next_actions['create_folder']
            if create_folder not in self.existing_folders:
                # We may need to create them later
                self.create_folder(create_folder)
                self.existing_folders.append(create_folder)

        if 'move_folder' in next_actions:
            # The target is returned even when the host does not land there,
            # the export log and the update compare against it.
            folder = next_actions['move_folder']

            if not stays and folder not in self.existing_folders:
                # We may need to create them later
                self.create_folder(folder)
                self.existing_folders.append(folder)

        return folder


    def _resolve_host_snmp(self, hostname, next_actions):
        """
        Put the SNMP credentials the rules name into the custom attributes
        of the host, read from the Secret Store only now, at the export.
        """
        name = next_actions.get('snmp_credentials')
        if not name:
            return
        value = snmp.resolve(name, hostname)
        if value is None:
            self.log_details.append(
                ('error', f'{hostname}: no SNMP Credentials entry {name!r} '
                          'in the Secret Store'))
            return
        next_actions['custom_attributes'] = {
            **next_actions.get('custom_attributes', {}), snmp.ATTRIBUTE: value}

    @staticmethod
    def handle_attributes(next_actions, attributes):
        """
        Process host attributes and determine which to add or remove.

        Combines custom attributes, inherited attributes, and removal rules
        to create the final attribute set for CheckMK host configuration.

        Args:
            next_actions (dict): Dictionary of actions for the current host
            attributes (dict): Host attributes from the database

        Returns:
            tuple: (additional_attributes, remove_attributes) dictionaries
        """
        additional_attributes = {}
        if 'parents' in next_actions:
            additional_attributes['parents'] = next_actions['parents']

        remove_attributes = []
        if 'remove_attributes' in next_actions:
            remove_attributes = next_actions['remove_attributes']

        logger.debug('Attributes will be removed: %s', remove_attributes)


        for custom_attr, custom_value in next_actions.get('custom_attributes', {}).items():
            logger.debug("Check to add Custom Attribute: %s", custom_attr)

            if custom_attr in remove_attributes:
                logger.debug("Don't add Attribute %s, its in remove_attributes", custom_attr)
                continue

            additional_attributes[custom_attr] = custom_value

        for additional_attr in next_actions.get('attributes', []):
            logger.debug("Check to add Attribute: %s", additional_attr)
            if attr_value := attributes['all'].get(additional_attr):
                additional_attributes[additional_attr] = attr_value

        if 'remove_if_attributes' in next_actions:
            for remove_if in next_actions['remove_if_attributes']:
                if remove_if not in additional_attributes:
                    remove_attributes.append(remove_if)

        return additional_attributes, remove_attributes


    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def create_or_update_host(self, hostname, folder, labels,
                                    cluster_nodes, additional_attributes,
                                    remove_attributes, dont_move_host,
                                    dont_update_host, dont_create_host):
        """
        Create new hosts or update existing ones in CheckMK.

        Central method that handles both host creation and updates based on
        current state. Manages clusters, regular hosts, and conversion between
        host types when necessary.

        Args:
            hostname (str): Name of the host
            folder (str): Target folder path
            labels (dict): Host labels dictionary
            cluster_nodes (list): List of cluster nodes (empty for regular hosts)
            additional_attributes (dict): Attributes to add/update
            remove_attributes (list): Attributes to remove
            dont_move_host (bool): Whether to skip folder movement
            dont_update_host (bool): Whether to skip host updates
            dont_create_host (bool): Whether to skip host creation
        """
        is_cluster = False
        if cluster_nodes:
            is_cluster = True
        if hostname in self.checkmk_hosts:
            self.set_status_attribute(hostname, True)
            if not dont_update_host:
                cmk_host = self.checkmk_hosts[hostname]

                if is_cluster and not cmk_host['extensions']['is_cluster']:
                    url = f"/objects/host_config/{hostname}"
                    try:
                        self.request(url, method="DELETE")
                    except CmkException as exp:
                        self.log_details.append(("error", f"Host deletion failed: {exp}"))
                        print(f"{CC.WARNING} *{CC.ENDC} Host deletion failed failed {exp}")
                        return

                    print(f"{CC.WARNING} *{CC.ENDC} Deleted host to create it as Cluster")
                    # Make sure it's added again
                    self.clusters.append((hostname, folder, labels, \
                                        cluster_nodes, additional_attributes))
                    return

                # Update if needed
                self.update_host(hostname, cmk_host, folder,
                                labels, additional_attributes, remove_attributes,
                                dont_move_host)
                if is_cluster:
                    cmk_cluster = cmk_host['extensions']['cluster_nodes']
                    self.cluster_updates.append((hostname, cmk_cluster, cluster_nodes))

            return

        if not dont_create_host:
            # Create since missing
            if is_cluster:
                print(f"{CC.OKBLUE} *{CC.ENDC} Will be created as Cluster")
                # We need to create them Later, since we not know that we have all nodes
                self.clusters.append((hostname, folder, labels, \
                                    cluster_nodes, additional_attributes))
            else:
                print(f"{CC.OKBLUE} *{CC.ENDC} Need to created in Checkmk")
                self.create_host(hostname, folder, labels, additional_attributes)
            self.set_status_attribute(hostname, True)
            # Add Host information to the dict, for later cleanup.
            # So no need to query all the hosta again
            self.checkmk_hosts[hostname] = \
                        {'extensions': {
                            'attributes':{
                                    'labels': {
                                        'cmdb_syncer': self.account_id
                            }}
                            }}
            return

        self.console(" * Host is not to be updated")

        self.set_status_attribute(hostname, False)
        print(f"DO NOT {hostname}")



    def _host_result_exported(self, enabled, data, project_name):
        """
        Decide whether a calculated host makes the final export set.

        A disabled host is never exported. A host assigned to a Project
        is routed solely by that project's account list (already checked
        in ``project_denied_for_account`` before the host reaches here) —
        the account's ``limit_by_folders`` scope only gates project-less
        hosts. So a project host is always exported; a project-less host
        only when its target folder is within the scope.
        """
        if not enabled:
            return False
        if project_name:
            return True
        return self.host_folder_in_scope(data[0])

    def _calculation_failed(self, hostname, reason):
        """Keep a host the run knows nothing about out of the cleanup."""
        self.failed_hosts.append(hostname)
        self.log_details.append(
            ('error', f"Calculation failed, {hostname} stays unchanged: {reason}"))

    def _host_state_unknown(self, hostname):
        """
        A host not in the list while a folder could not be fetched may well
        exist there. Neither creating nor updating is safe, it is left alone.
        """
        if not self.host_list_incomplete or hostname in self.checkmk_hosts:
            return False
        self.failed_hosts.append(hostname)
        self.log_details.append(
            ('error', f"Not all folders could be fetched, {hostname} stays unchanged"))
        return True

    # pylint: disable-next=too-many-locals
    def calculate_attributes_and_rules(self):
        """
        Calculate host attributes and rules using multiprocessing.

        Processes all database hosts in parallel to determine their attributes
        and required actions. Uses multiprocessing for performance with large
        host inventories.

        Returns:
            dict: Dictionary mapping hostnames to (actions, attributes) tuples
        """
        object_filter = self.config['settings'].get(self.name, {}).get('filter')
        db_objects = Host.objects_by_filter(object_filter)
        total = db_objects.count()

        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            task1 = progress.add_task("Calculating Hostrules and Attributes", total=total)
            host_actions = {}
            disabled_hosts = []
            # Host's project is needed again in Stage B (folder-scope), but
            # the pool result only carries the hostname — remember it here.
            host_projects = {}
            with multiprocessing.Pool(initializer=init_db) as pool:
                tasks = []
                for db_host in db_objects:
                    # project_denied_for_account: the host is assigned to a
                    # Project whose account filter excludes this account —
                    # treat it like any other filtered host (not exported,
                    # cleaned up if it already exists in this Checkmk).
                    if not self.use_host(db_host.hostname, db_host.source_account_name) \
                            or self.project_denied_for_account(db_host.project):
                        progress.advance(task1)
                        continue
                    host_projects[db_host.hostname] = db_host.project
                    task = pool.apply_async(self.calculate_host_actions, args=(db_host,))
                    tasks.append((db_host.hostname, task))

                progress.console.print("Waiting for Calculation to finish")
                worker_timed_out = False
                for host_name, task in self.wait_for_tasks(tasks, app.config['PROCESS_TIMEOUT']):
                    try:
                        hostname, enabled, data = task.get(timeout=0)
                    except multiprocessing.TimeoutError:
                        worker_timed_out = True
                        progress.console.print(f"- ERROR: Timeout for {host_name}")
                        self._calculation_failed(host_name, "Timeout")
                    except Exception as error:  # pylint: disable=broad-exception-caught
                        # Not a timeout: the worker raised. Name the host and
                        # the real error — a rule with a broken condition used
                        # to hide behind a "Timeout error" label here.
                        if self.debug:
                            raise
                        progress.console.print(
                            f"- ERROR in worker for {host_name}: "
                            f"{type(error).__name__}: {error}")
                        self._calculation_failed(
                            host_name, f"{type(error).__name__}: {error}")
                    else:
                        progress.advance(task1)
                        if self._host_result_exported(
                                enabled, data, host_projects.get(hostname)):
                            host_actions[hostname] = data
                        else:
                            disabled_hosts.append(hostname)
                self.finish_pool(pool, worker_timed_out)


                if self.config.get('list_disabled_hosts'):
                    task2 = progress.add_task("List Disabled Hosts", total=len(disabled_hosts))
                    self.disabled_hosts = disabled_hosts
                    for host in disabled_hosts:
                        progress.advance(task2)
                        progress.console.print(f"- Disabled-> {host} disabled")
        return host_actions

    def set_status_attribute(self, hostname, is_existing=True):
        """
        Set inventory attribute for hosts that already exist in CheckMK.
        
        Args:
            hostname (str): Name of the host to set inventory for
            is_existing (bool): Status of object in Checkmk
        """
        if not app.config['CMK_WRITE_STATUS_BACK']:
            return
        try:
            db_host = Host.get_host(hostname, create=False)
            if db_host:
                # Set inventory attribute indicating this host exists in CheckMK
                inventory_data = {
                    'is_existing': is_existing,
                }
                db_host.update_inventory('checkmk_status', inventory_data)
                db_host.save()
        except Exception as exp:  # pylint: disable=broad-exception-caught
            self.log_details.append(('error', f"Failed to set inventory for {hostname}: {exp}"))
            print(f"{CC.WARNING} *{CC.ENDC} Failed to set inventory for {hostname}: {exp}")


#   .-- Run Sync
    # pylint: disable-next=too-many-locals,too-many-statements
    def run(self):
        """
        Execute the complete synchronization process.

        Main entry point that orchestrates the entire sync workflow:
        1. Fetch current CheckMK state (folders and hosts)
        2. Calculate attributes and actions for all hosts
        3. Process host creation/updates
        4. Handle clusters and folder operations
        5. Clean up deleted hosts
        6. Log synchronization statistics
        """
        # In Order to delete Hosts from Checkmk, we collect the ones we sync

        # Reset per-run queues defensively in case run() is invoked more
        # than once on the same instance.
        self.bulk_creates = []
        self.bulk_updates = []
        self.disabled_hosts = []
        self.synced_hosts = []
        self.failed_hosts = []
        self.clusters = []
        self.cluster_updates = []
        self.num_created = 0
        self.num_updated = 0
        self.num_deleted = 0
        # Set when sending a failed bulk request host by host did not help
        self.bulk_fallback_stopped = False
        self.dropped_folder_values = {}
        self.folder_listing_failed = False
        self.host_list_incomplete = False
        self.write_failed = set()
        self.snmp_state = snmp.SentState(self.config.get('ref'))

        self.name=f"Sync Hosts to Account: {self.account_name}"
        self.source="checkmk_host_export"


        try:
            self.fetch_checkmk_folders()
        except CmkException as exc:
            if not is_unreadable_folder_error(exc):
                raise
            self._continue_without_folder_list(exc)
        self.fetch_checkmk_hosts()
        if self.folder_listing_failed:
            self._folders_from_hosts()

        ## Start SYNC of Hosts into CMK

        host_actions = self.calculate_attributes_and_rules()

        total = len(host_actions)
        print(f"\n{CC.OKCYAN} -- {CC.ENDC}Start Sync")
        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            task1 = progress.add_task("Handling Checkmk Actions", total=total)
            self.console = progress.console.print
            for hostname, data in host_actions.items():
                export_details = []
                progress.console.print(f"* {hostname}")
                if self._host_state_unknown(hostname):
                    progress.console.print(f"- ERROR: {hostname} stays unchanged")
                    progress.advance(task1)
                    continue

                next_actions = data[0]
                attributes = data[1]
                self.label_prefix = next_actions.get('label_prefix')

                label_prefix = ""
                if self.label_prefix:
                    label_prefix = self.label_prefix
                labels = export_labels(label_prefix, attributes)

                self.only_update_prefixed_labels = next_actions.get('only_update_prefixed_labels')
                self.dont_update_prefixed_labels = next_actions.get('dont_update_prefixed_labels')


                self.synced_hosts.append(hostname)
                labels['cmdb_syncer'] = self.account_id

                dont_move_host = next_actions.get('dont_move', False)
                dont_update_host = next_actions.get('dont_update', False)
                dont_create_host = next_actions.get('dont_create', False)

                folder = self.handle_cmk_folder(
                    next_actions, not self._lands_in_target(hostname, next_actions))
                export_details.append(("folder", self._logged_folder(
                    hostname, folder, dont_move_host)))


                cluster_nodes = [] # if true, we have a cluster
                if 'create_cluster' in next_actions:
                    cluster_nodes = next_actions['create_cluster']

                self._resolve_host_snmp(hostname, next_actions)
                additional_attributes, remove_attributes = \
                        self.handle_attributes(next_actions, attributes)

                export_details += [
                  ('add_attributes', str(snmp.masked(additional_attributes))),
                  ('remove_attributes', str(remove_attributes)),
                ]

                if app.config['CMK_DETAILED_LOG']:
                    log.log("", affected_hosts=hostname,
                        source="checkmk_host_export_details", details=export_details)


                self.create_or_update_host(hostname, folder, labels,
                                      cluster_nodes, additional_attributes,
                                      remove_attributes, dont_move_host,
                                      dont_update_host, dont_create_host)
                progress.advance(task1)


        # Final Call to create missing hosts via bulk
        if self.bulk_creates:
            self.send_bulk_create_host(self.bulk_creates)
            self.bulk_creates = []
        if self.bulk_updates:
            self.send_bulk_update_host(self.bulk_updates)
            self.bulk_updates = []

        # Folder attributes for the hosts we just processed must always be
        # applied — including in limit mode. Existing folders only get their
        # attributes (contact groups, title, tags, ...) through handle_folders;
        # skipping it left every already-existing folder unchanged whenever a
        # run was limited to single hosts (the usual way to test folder rules).
        self.handle_folders()
        # Clusters only hold hosts of this run. A host that turned into a
        # cluster was already deleted above and has to come back now.
        self.handle_clusters()
        if not self.dry_run:
            self.snmp_state.save(self.write_failed)

        if self.limit:
            log.log(f"Finished Sync to Checkmk Account: {self.account_name} because LIMIT",
                    source="checkmk_host_export", details=self.log_details)
            print(f"\n{CC.OKCYAN} -- {CC.ENDC}Stop processing in limit mode")
            return

        self.cleanup_hosts()


        self.log_details.append(('num_total', str(total)))
        self.log_details.append(('num_created', str(self.num_created)))
        self.log_details.append(('num_updated', str(self.num_updated)))
        self.log_details.append(('num_deleted', str(self.num_deleted)))
        self.log_details.append(('disabled_hosts', str(self.disabled_hosts)))

#.
#   .-- Create Folder
    def _create_folder(self, parent, subfolder):
        """
        Create a single folder in CheckMK via API.

        Helper method to create individual folders with proper title and
        attributes handling.

        Args:
            parent (str): Parent folder path
            subfolder (str): Name of the subfolder to create
        """
        url = "domain-types/folder_config/collections/all"
        if not subfolder:
            return
        title = subfolder

        mid_char = ""
        if parent != '/':
            mid_char = '/'
        full_foldername = f'{parent}{mid_char}{subfolder}'

        # Copy: the title is taken out of the attributes for the POST body,
        # and custom_folder_attributes is shared state the closing
        # handle_folders() run still reads.
        extra_opts = dict(self.custom_folder_attributes.get(full_foldername, {}))
        title = extra_opts.pop('title', title)
        body = {
            "name": subfolder,
            "title": title,
            "parent": parent,
        }
        if extra_opts:
            body.update({'attributes': extra_opts})
        if snmp.ATTRIBUTE in extra_opts:
            self.snmp_state.sending('folder', full_foldername, extra_opts[snmp.ATTRIBUTE])
        try:
            self.request(url, method="POST", data=body)
            self.existing_folders.append(full_foldername)
            # The folder now carries exactly what this POST sent. Recording
            # it keeps handle_folders() from PUTting the very same
            # attributes again at the end of the run — it only knows the
            # folders fetched before the sync started, so a folder created
            # in this run looked like it had no attributes at all.
            self.existing_folders_attributes[full_foldername] = \
                {**extra_opts, 'title': title}
        except CmkException as error:
            self.write_failed.add(full_foldername)
            # Every host of this folder fails afterwards, so say why here
            self.log_error(f"Folder {full_foldername} not created: {error}")


    def create_folder(self, folder):
        """
        Create a complete folder hierarchy in CheckMK.

        Recursively creates all necessary parent folders to ensure the
        complete path exists in CheckMK.

        Args:
            folder (str): Complete folder path to create
        """
        folder_parts = folder.split('/')[1:]
        self.console(f" * Create Folder in Checkmk {folder}")
        if len(folder_parts) == 1:
            if folder_parts[0] == '':
                # we are in page root
                return
            parent = '/'
            sub_folder = folder_parts[0]
            if sub_folder not in self.existing_folders:
                self._create_folder(parent, sub_folder)
        else:
            next_parent = '/'
            for sub_folder in folder_parts:
                extr = ""
                if not next_parent.endswith('/') and not sub_folder.startswith('/'):
                    extr = "/"
                next_subfolder = f'{next_parent}{extr}{sub_folder}'
                if next_subfolder  not in self.existing_folders:
                    self._create_folder(next_parent, sub_folder)
                if next_parent == '/':
                    next_parent += sub_folder
                else:
                    next_parent  += '/' + sub_folder

#.
#   .-- Create Host


    def _retry_bulk_single(self, chunk, what, bulk_error):
        """
        Send the entries of a failed bulk request one by one.

        Checkmk rejects the complete bulk request as soon as one single entry
        is invalid, for example because a host uses a tag value which does not
        exist yet. Sending them one by one keeps the healthy hosts of the batch.

        A request which ran into a timeout is not repeated: Checkmk may have
        applied it already, and we would create or update everything twice.

        If not a single host of a batch works, the problem is not one broken
        entry but Checkmk itself. Retrying every following batch one by one
        would only make a failing run slow, so the fallback stops for this run.

        Args:
            chunk (list): Entries of the failed bulk request
            what (str): 'create' or 'update'
            bulk_error (Exception): The error the bulk request failed with

        Returns:
            list: Hostnames which are still failing
        """
        hostnames = [x['host_name'] for x in chunk]
        if not app.config['CMK_BULK_FALLBACK_SINGLE'] or self.bulk_fallback_stopped \
                or 'Timeout on' in str(bulk_error):
            return hostnames

        self.console(f" * Bulk {what} failed, sending {len(chunk)} hosts one by one")
        failed = []
        for entry in chunk:
            hostname = entry['host_name']
            try:
                if what == 'create':
                    self.request("/domain-types/host_config/collections/all",
                                 method="POST", data=entry)
                    self.num_created += 1
                    self.mark_created([hostname])
                else:
                    body = {x: y for x, y in entry.items() if x != 'host_name'}
                    self.request(f"objects/host_config/{hostname}", method="PUT",
                                 data=body,
                                 additional_header={'if-match': self.get_etag(hostname)})
                    self.num_updated += 1
            except CmkException as error:
                failed.append(hostname)
                logger.debug("Single %s of %s failed: %s", what, hostname, error)
        if len(failed) == len(chunk):
            self.bulk_fallback_stopped = True
            self.console(" * Not a single host of this batch worked, "
                         "the next ones are only tried in bulk")
        elif failed:
            self.console(f" * {len(failed)} of {len(chunk)} hosts still not working")
        return failed

    @staticmethod
    def _one_entry_per_host(entries):
        """
        Split bulk update entries into rounds with each host at most once.

        A host gets one entry per kind of change (attributes, removals,
        labels, tags), since Checkmk refuses to update and remove in one
        entry. Checkmk however applies every entry of a host once for each
        entry that host has in the request: a host with three entries is
        edited nine times. Every repeat is logged as "Nothing was changed",
        and a repeated removal fails with "Failed to remove", which marks
        the host as faulty although the removal worked. One entry per host
        and request avoids both. The order per host stays the same.
        """
        rounds = []
        seen = {}
        for entry in entries:
            index = seen.get(entry['host_name'], 0)
            seen[entry['host_name']] = index + 1
            if index == len(rounds):
                rounds.append([])
            rounds[index].append(entry)
        return rounds

    def _log_bulk_failed_hosts(self, chunk, what, request_nr, error):
        """
        Log a bulk request which Checkmk applied except for some hosts.

        Checkmk answers "Some actions failed" and names the skipped hosts
        together with the reason for each one. All other hosts of the
        request are done, so nothing is sent again.

        Returns:
            int: Number of entries Checkmk applied
        """
        failed = error.failed_hosts
        hostnames = {x['host_name'] for x in chunk}
        logger.debug("Bulk %s %s failed: %s", what, request_nr, error)
        summary = (f"Bulk {what} {request_nr}: Checkmk skipped {len(failed)} "
                   f"of {len(hostnames)} hosts")
        self.console(f" * CMK API ERROR {summary}")
        self.log_details.append(('error', summary))
        for hostname, reason in failed.items():
            self.console(f"   {hostname}: {reason}")
            self.log_details.append(('failed_host', f"{hostname}: {reason}"))
        return len([x for x in chunk if x['host_name'] not in failed])

    def send_bulk_create_host(self, entries):
        """
        Send bulk host creation requests to CheckMK API.

        Processes queued host creation operations in batches to improve
        performance with large numbers of hosts.

        Args:
            entries (list): List of host creation payloads
        """
        chunk_size = app.config['CMK_BULK_CREATE_OPERATIONS']
        total = math.ceil(len(entries) / chunk_size) if entries else 0
        for count, chunk in enumerate(self.chunks(entries, chunk_size), start=1):
            self.console(f" * Send Bulk Create Request {count}/{total}")
            url = "/domain-types/host_config/actions/bulk-create/invoke"
            try:
                self.request(url, method="POST", data={'entries': chunk})
                self.num_created += len(chunk)
                self.mark_created([x['host_name'] for x in chunk])
            except CmkException as error:
                if error.failed_hosts:
                    self.write_failed.update(error.failed_hosts)
                    self.num_created += self._log_bulk_failed_hosts(
                        chunk, 'create', f"{count}/{total}", error)
                    self.mark_created([x['host_name'] for x in chunk
                                       if x['host_name'] not in error.failed_hosts])
                    continue
                self.log_details.append((f'error_bulk_{count}', f"Bulk Create Error: {error}"))
                self.console(f" * CMK API ERROR {error}")
                still_failing = self._retry_bulk_single(chunk, 'create', error)
                self.write_failed.update(still_failing)
                self.log_details.append((f'error_affected_{count}', str(still_failing)))

    def mark_created(self, hostnames):
        """
        Write the time a host was created in Checkmk into its inventory as
        ``checkmk__created``. Only the first creation counts, a host
        deleted and created again keeps the old time. The host cache is
        reset, so the next export sees the new attribute.
        """
        if self.dry_run:
            return
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        Host.objects(__raw__={'hostname': {'$in': hostnames},
                              'inventory.checkmk__created': {'$exists': False}})\
                .update(__raw__={'$set': {'inventory.checkmk__created': now, 'cache': {}},
                                 **log_push(f"Inventory Change: checkmk__created to {now}")})

    def add_bulk_create_host(self, body):
        """
        Add a host to the bulk creation queue.

        Queues host creation operations and triggers bulk processing when
        batch size limits are reached.

        Args:
            body (dict): Host creation payload
        """
        self.bulk_creates.append(body)
        if not app.config['CMK_COLLECT_BULK_OPERATIONS'] and \
                len(self.bulk_creates) >= int(app.config['CMK_BULK_CREATE_OPERATIONS']):
            try:
                self.send_bulk_create_host(self.bulk_creates)
            except CmkException as error:
                self.write_failed.update(x['host_name'] for x in self.bulk_creates)
                self.log_details.append(('error', f"Bulk Update Error: {error}"))
                self.console(f" * CMK API ERROR {error}")

            self.bulk_creates = []

    def create_host(self, hostname, folder, labels, additional_attributes=None):
        """
        Create a single host in CheckMK.

        Creates a regular (non-cluster) host either individually or by
        adding to the bulk creation queue.

        Args:
            hostname (str): Name of the host to create
            folder (str): Target folder path
            labels (dict): Host labels dictionary
            additional_attributes (dict, optional): Extra host attributes
        """
        body = {
            'host_name' : hostname,
            'folder' : '/' if not folder else folder,
            'attributes': {
                'labels' : labels,
            }
        }
        if additional_attributes:
            body['attributes'].update(additional_attributes)
        if snmp.ATTRIBUTE in body['attributes']:
            self.snmp_state.sending('host', hostname, body['attributes'][snmp.ATTRIBUTE])
        if app.config['CMK_BULK_CREATE_HOSTS']:
            self.add_bulk_create_host(body)
            self.console(" * Add to Bulk List")
        else:
            url = "/domain-types/host_config/collections/all"

            try:
                self.request(url, method="POST", data=body)
                self.num_created += 1
                self.mark_created([hostname])
                self.console(f" * Created Host {hostname}")
            except CmkException as error:
                self.write_failed.add(hostname)
                self.log_details.append(('error', f"Host Create Error: {error}"))
                self.console(f" * CMK API ERROR {error}")



#.
#   .-- Create Cluster
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def create_cluster(self, hostname, folder, labels, nodes, additional_attributes=None):
        """
        Create a cluster host in CheckMK.

        Creates a cluster configuration with specified nodes and attributes.

        Args:
            hostname (str): Name of the cluster
            folder (str): Target folder path
            labels (dict): Cluster labels dictionary
            nodes (list): List of cluster node hostnames
            additional_attributes (dict, optional): Extra cluster attributes
        """
        if not nodes:
            print(f"{CC.OKGREEN} *{CC.ENDC} Cluster {hostname} not created -> No Nodes")
            return
        url = "/domain-types/host_config/collections/clusters"
        body = {
            'host_name' : hostname,
            'folder' : '/' if not folder else folder,
            'attributes': {
                'labels' : labels,
            },
            'nodes' : nodes,
        }
        if additional_attributes:
            body['attributes'].update(additional_attributes)

        if snmp.ATTRIBUTE in body['attributes']:
            self.snmp_state.sending('host', hostname, body['attributes'][snmp.ATTRIBUTE])
        print(f"{CC.OKGREEN} *{CC.ENDC} Create Cluster {hostname}")
        try:
            self.request(url, method="POST", data=body)
        except CmkException as error:
            self.write_failed.add(hostname)
            self.log_details.append(('error_cluster', f"Cluster Create Error: {error}"))

#.
#   .-- Get Etag

    def get_etag(self, hostname, reason=""):  # pylint: disable=unused-argument
        """
        Retrieve ETag for a host (currently returns wildcard).

        Originally intended to fetch ETags for optimistic locking, but
        currently returns '*' due to CheckMK API issues.

        Args:
            hostname (str): Name of the host
            reason (str, optional): Reason for ETag retrieval (for logging)

        Returns:
            str: ETag value (currently always '*')
        """
        # 2.2 and 2.3p6: This Call here is deleting the host...
        #self.console(f" * Read ETAG in CMK -> {reason}")
        #url = f"/objects/host_config/{hostname}?effective_attributes=false"
        #_, headers = self.request(url, "GET")
        #return headers.get('ETag')
        return '*'

#.
#   .-- Update Cluster Nodes
    def update_cluster_nodes(self, hostname, cmk_nodes, syncer_nodes):
        """
        Update cluster node configuration when changes are detected.

        Compares current cluster nodes with desired configuration and
        updates CheckMK when differences are found.

        Args:
            hostname (str): Name of the cluster
            cmk_nodes (list): Current nodes in CheckMK
            syncer_nodes (list): Desired nodes from syncer
        """
        if sorted(cmk_nodes) != sorted(syncer_nodes):
            print(f"{CC.OKGREEN} *{CC.ENDC} Cluster has new Nodes {syncer_nodes} vs {cmk_nodes}")
            etag = self.get_etag(hostname)
            update_headers = {
                'if-match': etag
            }
            update_url = f"/objects/host_config/{hostname}/properties/nodes"
            update_body = {
                'nodes': syncer_nodes
            }
            try:
                self.request(update_url, method="PUT",
                    data=update_body,
                    additional_header=update_headers)
            except CmkException as error:
                self.log_details.append(('error_cluster', f"Cluster Node Update Errror: {error}"))

#.
#   .-- Update Host
    def send_bulk_update_host(self, entries):
        """
        Send bulk host update requests to CheckMK API.

        Processes queued host update operations in batches for improved
        performance with large numbers of updates.

        Args:
            entries (list): List of host update payloads
        """
        chunk_size = app.config['CMK_BULK_UPDATE_OPERATIONS']
        chunks = [chunk for one_round in self._one_entry_per_host(entries)
                  for chunk in self.chunks(one_round, chunk_size)]
        total = len(chunks)
        for count, chunk in enumerate(chunks, start=1):
            self.console(f" * Send Bulk Update Request {count}/{total}")
            url = "/domain-types/host_config/actions/bulk-update/invoke"
            try:
                self.request(url, method="PUT",
                             data={'entries': chunk},
                            )
                self.num_updated += len(chunk)
            except CmkException as error:
                if error.failed_hosts:
                    self.write_failed.update(error.failed_hosts)
                    self.num_updated += self._log_bulk_failed_hosts(
                        chunk, 'update', f"{count}/{total}", error)
                    continue
                self.log_details.append(('error', f"CMK API Error: {error}"))
                self.console(f" * CMK API ERROR {error}")
                still_failing = self._retry_bulk_single(chunk, 'update', error)
                self.write_failed.update(still_failing)
                self.log_details.append(('error_affected', str(still_failing)))

    def add_bulk_update_host(self, body):
        """
        Add a host to the bulk update queue.

        Queues host update operations and triggers bulk processing when
        batch size limits are reached.

        CMK_BULK_UPDATE_OPERATIONS counts hosts, not entries: a request
        carries every host at most once (see _one_entry_per_host), so a
        queue of that many entries would go out as several requests with
        only a part of the hosts each. The queue is therefore sent once it
        holds that many hosts and the next host comes, which keeps all
        entries of a host in the same send.

        Args:
            body (dict): Host update payload
        """
        if not app.config['CMK_COLLECT_BULK_OPERATIONS'] and self.bulk_updates and \
                body['host_name'] != self.bulk_updates[-1]['host_name'] and \
                len({x['host_name'] for x in self.bulk_updates}) >= \
                int(app.config['CMK_BULK_UPDATE_OPERATIONS']):
            self.send_bulk_update_host(self.bulk_updates)
            self.bulk_updates = []
        self.bulk_updates.append(body)

    @staticmethod
    def _normalize_cmk_folder(current_folder):
        """Normalize a folder path returned by CheckMK (leading /, no trailing /)."""
        if not current_folder.startswith('/'):
            current_folder = "/" + current_folder
        # 2022-08-03 Problem with CMK:
        # Sometimes we have the / at the end, sometimes not. This should solve this
        if current_folder.endswith('/') and current_folder != '/':
            current_folder = current_folder[:-1]
        return current_folder

    def _lands_in_target(self, hostname, next_actions):
        """
        Whether the host is created in or moved to its target folder: a host
        in Checkmk only without Don't Update and Don't Move, a missing one
        only without Don't Create.
        """
        if hostname in self.checkmk_hosts:
            return not next_actions.get('dont_update') and \
                not next_actions.get('dont_move')
        return not next_actions.get('dont_create')

    def _logged_folder(self, hostname, folder, dont_move_host):
        """
        The folder for the export log: with Don't Move an existing host stays
        where it is in Checkmk, the target only counts for a new host.
        """
        cmk_host = self.checkmk_hosts.get(hostname)
        if not dont_move_host or not cmk_host:
            return folder
        current = self._normalize_cmk_folder(cmk_host['extensions']['folder'])
        if current == folder:
            return folder
        return f"{current} (Don't Move, target {folder})"

    def _move_host_if_needed(self, hostname, current_folder, folder, dont_move_host):
        """
        Move host to target folder if current and target differ.

        Returns:
            tuple(etag, ok): etag to reuse for subsequent requests (False if none),
                             ok=False if the move failed and the caller should abort.
        """
        check_folder = folder
        if self.checkmk_version.startswith('2.2') and folder.endswith('/'):
            check_folder = folder[:-1]

        if dont_move_host:
            if current_folder != folder:
                self.console(f" * Folder Move to {folder} disabled. ")
            return False, True

        if current_folder == check_folder:
            return False, True

        etag = self.get_etag(hostname, "Move Host")
        update_headers = {'if-match': etag}
        update_url = f"/objects/host_config/{hostname}/actions/move/invoke"
        update_body = {'target_folder': folder.replace('/', '~')}
        header = {}
        try:
            _, header = self.request(update_url, method="POST",
                                     data=update_body,
                                     additional_header=update_headers)
        except CmkException as exp:
            self.console(f" * Host Move Problem: {exp}")
            self.log_details.append(('error', f'Move exception: {hostname} {exp}'))
            return False, False
        if 'error' in header:
            self.console(f" * Host Move Problem: {header['error']}")
            self.log_details.append(('error', f"Move Error: {hostname} {header['error']}"))
            return False, False
        self.console(f" * Host Moved from Folder: {current_folder} to {folder}")
        return header.get('ETag', etag), True

    def _secure_existing_labels(self, labels, cmk_labels):
        """Preserve CMK-side labels according to dont_/only_update_prefixed_labels."""
        if self.dont_update_prefixed_labels:
            for label, value in cmk_labels.items():
                for chk_label in self.dont_update_prefixed_labels:
                    if label.startswith(chk_label):
                        labels[label] = value

        if self.only_update_prefixed_labels:
            for label, value in cmk_labels.items():
                if (label != 'cmdb_syncer'
                        and not label.startswith(self.only_update_prefixed_labels)
                        and label not in labels):
                    labels[label] = value

    # pylint: disable-next=too-many-locals
    def _changed_attributes(self, hostname, cmk_attributes, additional_attributes,
                            update_reasons):
        """
        The attributes that differ from Checkmk. Only those are sent:
        update_attributes merges, so the unchanged rest stays as it is in
        Checkmk anyway, and sending it only adds "Nothing was changed"
        entries to the audit log.
        """
        changed_attributes = {}
        for key, value in additional_attributes.items():
            attr = cmk_attributes.get(key)
            if key == snmp.ATTRIBUTE:
                # Compared by hash, the secrets are not shown
                if not self.snmp_state.unchanged('host', hostname, value, attr):
                    update_reasons.append("Update SNMP Credentials from the Secret Store")
                    changed_attributes[key] = value
                    self.snmp_state.sending('host', hostname, value)
                continue
            if attr != value:
                update_reasons.append(
                    f"Update Extra Attribute: {key} Currently: {attr} != {value}")
                changed_attributes[key] = value
        return changed_attributes

    @staticmethod
    def _existing_removals(cmk_attributes, remove_attributes, update_reasons):
        """
        Keep in ``remove_attributes`` only what Checkmk has: removing an
        attribute it does not have fails. True when something is left.
        """
        do_remove_attributes = False
        not_existing = []
        for attr in remove_attributes:
            if attr in cmk_attributes:
                update_reasons.append(f"Remove Extra Attribute: {attr}")
                do_remove_attributes = True
            else:
                not_existing.append(attr)
        for attr in not_existing:
            remove_attributes.remove(attr)
        return do_remove_attributes

    def _build_host_update_body(self, cmk_host, labels,
                                additional_attributes, remove_attributes, hostname=None):
        """
        Decide what to update for this host and assemble the update body.

        Mutates `labels` (to preserve existing CMK labels) and `remove_attributes`
        (drops attributes that are not present in CheckMK to avoid API errors).

        Returns:
            tuple(update_body, update_reasons): update_body is {} if no update needed.
        """
        update_reasons = []
        cmk_attributes = cmk_host['extensions']['attributes']
        self._secure_existing_labels(labels, cmk_attributes.get('labels', {}))

        do_update_labels = labels != cmk_attributes.get('labels', {})
        if do_update_labels:
            update_reasons.append("Labels not match")

        changed_attributes = self._changed_attributes(
            hostname, cmk_attributes, additional_attributes, update_reasons)

        do_remove_attributes = self._existing_removals(
            cmk_attributes, remove_attributes, update_reasons)

        if not (do_update_labels or changed_attributes or do_remove_attributes):
            return {}, update_reasons

        update_body = {}
        if do_update_labels:
            update_body['labels'] = labels
        attributes = {x: y for x, y in changed_attributes.items()
                      if not x.startswith('tag_')}
        if attributes:
            update_body['update_attributes'] = attributes
        tags = {x: y for x, y in changed_attributes.items() if x.startswith('tag_')}
        if tags:
            update_body['tags'] = tags
        if do_remove_attributes and remove_attributes:
            update_body['remove_attributes'] = remove_attributes

        return update_body, update_reasons

    @staticmethod
    def _build_update_payload(what, update_body):
        """Build the per-field payload for a CheckMK update request.

        Returns None if there is nothing to send for this field.
        """
        if what == 'tags':
            if not update_body['tags']:
                return None
            return {"update_attributes": update_body['tags']}
        if what == 'labels':
            return {"update_attributes": {'labels': update_body[what]}}
        return {what: update_body[what]}

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _send_single_host_update(self, hostname, update_url, what,
                                 payload, update_reasons, etag):
        """Send a single per-field update for a host. Returns the (possibly reset) etag."""
        if not etag:
            etag = self.get_etag(hostname, "Update Host (1)")
        update_headers = {'if-match': etag}
        try:
            self.request(update_url, method="PUT",
                         data=payload, additional_header=update_headers)
            self.num_updated += 1
            etag = False
        except CmkException as error:
            self.write_failed.add(hostname)
            self.log_details.append(('error', f"CMK API Error: {error}"))
            self.log_details.append(('affected_hosts', hostname))
            self.console(f" * CMK API ERROR {error}")
        else:
            self.console(" * Updated Host in Checkmk")
            self.console(f"   Reasons: {what}: {', '.join(update_reasons)}")
        return etag

    def _dispatch_host_update(self, hostname, update_body, update_reasons, etag):
        """
        Send the update to CheckMK, one field at a time.

        CheckMK currently fails if you send labels and tags at the same time,
        and you can't send update and remove attributes together either.
        """
        logger.debug("Syncer Update Body: %s", update_body)
        update_url = f"objects/host_config/{hostname}"

        for what in ('attributes', 'update_attributes',
                     'remove_attributes', 'labels', 'tags'):
            if what not in update_body:
                continue
            payload = self._build_update_payload(what, update_body)
            if payload is None:
                continue

            if app.config['CMK_BULK_UPDATE_HOSTS']:
                payload['host_name'] = hostname
                self.add_bulk_update_host(payload)
                self.console(f" * Add to Bulk Update List for {what} update")
                continue

            etag = self._send_single_host_update(
                hostname, update_url, what, payload, update_reasons, etag)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def update_host(self, hostname, cmk_host, folder,
                    labels, additional_attributes, remove_attributes,
                    dont_move_host):
        """
        Update an existing host in CheckMK.

        Orchestrates folder moves, label/attribute updates, and attribute
        removals by delegating to dedicated helpers.

        Args:
            hostname (str): Name of the host to update
            cmk_host (dict): Current host data from CheckMK
            folder (str): Target folder path
            labels (dict): Updated labels dictionary
            additional_attributes (dict): Attributes to add/update
            remove_attributes (list): Attributes to remove
            dont_move_host (bool): Whether to skip folder movement
        """
        current_folder = self._normalize_cmk_folder(cmk_host['extensions']['folder'])
        logger.debug("Checkmk Body: %s", cmk_host)

        etag, ok = self._move_host_if_needed(
            hostname, current_folder, folder, dont_move_host)
        if not ok:
            return

        update_body, update_reasons = self._build_host_update_body(
            cmk_host, labels, additional_attributes, remove_attributes, hostname)

        if update_body:
            self._dispatch_host_update(hostname, update_body, update_reasons, etag)


#.
