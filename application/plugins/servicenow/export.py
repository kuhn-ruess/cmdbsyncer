"""
Export hosts to the ServiceNow CMDB
"""
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn

from application.models.account import Account
from application.models.host import Host
from application.modules.debug import ColorCodes as CC

from .syncer import SyncServiceNow, ServiceNowError, AuthError, CLASS_FIELD


# The class every CI table extends, read when a stored sys_id is not
# found in the class the rules ask for
BASE_CLASS = 'cmdb_ci'

STAT_KEYS = ('created', 'updated', 'unchanged', 'errors')

# Key of the display values in a record read by the export
DISPLAY = '_display'


class AmbiguousCIError(ServiceNowError):
    """More than one CI matches a host, the export does not guess."""


def query_value(value):
    """ A value for an encoded query, where ^ separates the conditions """
    return str(value).replace('^', '^^')


def unpack_record(record):
    """
    A record read with sysparm_display_value=all as its raw values, with
    the display values under DISPLAY
    """
    raw, display = {}, {}
    for key, value in record.items():
        if isinstance(value, dict):
            raw[key], display[key] = value.get('value'), value.get('display_value')
        else:
            raw[key] = display[key] = value
    raw[DISPLAY] = display
    return raw


def is_unchanged(record, key, value):
    """
    Whether a field of a record already holds value: as raw value, or as
    display value, like the name of a reference or the label of a choice
    """
    return value in (str(record.get(key) or ''),
                     str((record.get(DISPLAY) or {}).get(key) or ''))


class ServiceNowExport(SyncServiceNow):
    """
    Export the hosts of the Syncer as CIs into the ServiceNow CMDB
    with the Table API
    """

    name = "ServiceNow: Export hosts"
    source = "servicenow_host_export"

    def __init__(self, account=False):
        super().__init__(account)
        self.console = print
        self.stats = dict.fromkeys(STAT_KEYS, 0)
        self._account_types = {}
        # sys_id of every CI written in this run, with its host
        self._written = {}

#   .-- Account settings
    @property
    def default_class(self):
        """ CI class of a host no rule sets one for """
        return str(self.config.get('export_default_class') or '').strip()

    @property
    def identifier_fields(self):
        """ Fields an existing CI is looked up by, in order """
        fields = str(self.config.get('export_identifier_fields') or '').split(',')
        return [x.strip() for x in fields if x.strip()] or ['correlation_id']

    @property
    def inventory_key(self):
        """ Inventory attribute of a host keeping the sys_id of its CI """
        return f"{self.config['name']}_servicenow_sys_id"

    def correlation_id(self, hostname):
        """
        The correlation_id of a CI this account creates:
        <export_correlation_prefix><account>:<hostname>. The import of
        every account with the same prefix leaves these CIs out.
        """
        return f"{self.correlation_prefix()}{self.config['name']}:{hostname}"

    def created_by_this_account(self, record):
        """ Whether this account created a CI, by its correlation_id """
        return str(record.get('correlation_id') or '').startswith(
            f"{self.correlation_prefix()}{self.config['name']}:")
#.
#   .-- Payload
    def build_payload(self, hostname, outcomes):
        """
        The CI of a host from its rule outcomes: class, field values and
        the identifier fields it is looked up by
        """
        ci_class = outcomes.get('snow_class') or self.default_class
        if not ci_class:
            raise ServiceNowError("No CI class: set export_default_class or a snow_class rule")
        values = {'name': hostname,
                  'correlation_id': outcomes.get('snow_correlation_id')
                                    or self.correlation_id(hostname)}
        values.update(outcomes.get('snow_fields') or {})
        return {
            'class': ci_class,
            'values': {key: '' if value is None else str(value) for key, value in values.items()},
            'identifiers': list(outcomes.get('snow_identifier_fields') or self.identifier_fields),
        }
#.
#   .-- Find the CI of a host
    def read_records(self, table, query, fields, limit):
        """
        Records of one read of a table, raw values. The display values
        are kept under DISPLAY: a reference or choice field the rules set
        by its name compares equal to its display value.
        """
        params = {
            'sysparm_query': query,
            'sysparm_fields': ','.join(fields),
            'sysparm_display_value': 'all',
            'sysparm_exclude_reference_link': 'true',
            'sysparm_no_count': 'true',
            'sysparm_limit': limit,
        }
        response = self.api_request('GET', self.table_url(table), params=params)
        try:
            result = response.json().get('result')
        except (ValueError, AttributeError) as error:
            raise ServiceNowError(f"No JSON answer from {self.table_url(table)}") from error
        return [unpack_record(x) for x in result] if isinstance(result, list) else []

    def find_ci(self, payload, fields, db_host=None):
        """
        The CI of a host: by the sys_id the last run stored on the host,
        else by the identifier fields in order. None when there is none
        yet. Raises AmbiguousCIError when an identifier matches several.
        """
        ci_class = payload['class']
        if db_host is not None and (stored := (db_host.inventory or {}).get(self.inventory_key)):
            query = f"sys_id={query_value(stored)}"
            if records := self.read_records(ci_class, query, fields, 1):
                return records[0]
            if other := self.read_records(BASE_CLASS, query, ['sys_id', CLASS_FIELD], 1):
                raise ServiceNowError(
                    f"CI {stored} is of class {other[0].get(CLASS_FIELD)}, the rules "
                    f"ask for {ci_class}. Reclassify it in ServiceNow or fix the rule.")
            # Deleted in ServiceNow meanwhile: found again or created anew
        for field in payload['identifiers']:
            if not (value := payload['values'].get(field)):
                continue
            query = f"{field}={query_value(value)}"
            records = self.read_records(ci_class, query, fields, 2)
            if len(records) > 1:
                raise AmbiguousCIError(
                    f"More than one {ci_class} has {field}={value}, nothing written. "
                    f"Clean up the duplicates or use other export_identifier_fields.")
            if records:
                return records[0]
            # A CI of another class would become a duplicate in this one
            if other := self.read_records(BASE_CLASS, query, ['sys_id', CLASS_FIELD], 1):
                raise ServiceNowError(
                    f"CI {other[0].get('sys_id')} with {field}={value} is of class "
                    f"{other[0].get(CLASS_FIELD)}, the rules ask for {ci_class}. "
                    f"Reclassify it in ServiceNow or fix the rule.")
        return None
#.
#   .-- Export one object
    def export_table(self, hostname, payload, db_host=None):
        """
        Create or update the CI of one host, writing only the fields that
        differ. The correlation_id of a found CI is only set when empty
        or created by this account, like after a rename: a CI found by
        serial or name may belong to Discovery or SCCM.
        """
        ci_class = payload['class']
        values = payload['values']
        url = self.table_url(ci_class)
        params = {'sysparm_fields': 'sys_id'}
        record = self.find_ci(payload, sorted(set(values) | {'sys_id'}), db_host)
        if record:
            sys_id = record.get('sys_id')
            if (first := self._written.get(sys_id)) and first != hostname:
                raise ServiceNowError(
                    f"CI {sys_id} was already written for {first} in this run, nothing "
                    f"written. Two hosts with the same serial or identifier, maybe an "
                    f"old host left over after a rename.")
            if record.get('correlation_id') and not self.created_by_this_account(record):
                values = {key: value for key, value in values.items()
                          if key != 'correlation_id'}
            # A field the record lacks is not on the class, ServiceNow
            # would drop it on every write
            changes = {key: value for key, value in values.items()
                       if key in record and not is_unchanged(record, key, value)}
            if changes:
                self.console(f" * Update {ci_class} {hostname}: {', '.join(sorted(changes))}")
                self.show_dry_run(changes)
                self.api_request('PATCH', f"{url}/{sys_id}", params=params, json=changes)
                self.stats['updated'] += 1
            else:
                self.console(f" * Already up to date {ci_class} {hostname}")
                self.stats['unchanged'] += 1
        else:
            self.console(f" * Create {ci_class} {hostname}")
            self.show_dry_run(values)
            response = self.api_request('POST', url, params=params, json=values)
            try:
                sys_id = (response.json().get('result') or {}).get('sys_id')
            except (ValueError, AttributeError):
                # The mock answer of a dry run has no body
                sys_id = None
            self.stats['created'] += 1
        if sys_id:
            self._written[sys_id] = hostname
        if sys_id and db_host is not None and not self.dry_run:
            db_host.set_inventory_attribute(self.inventory_key, sys_id)

    def show_dry_run(self, values):
        """ A dry run shows the fields it would write """
        if self.dry_run:
            for key, value in sorted(values.items()):
                self.console(f"     {key}: {value!r}")

    def export_object(self, hostname, outcomes, db_host=None):
        """
        Export one host or list row with its rule outcomes. A failing
        object is counted and the next one goes on, unless ServiceNow
        refused the login (AuthError): that stops the run.
        """
        if not outcomes or outcomes.get('ignore_host'):
            return
        try:
            self.export_table(hostname, self.build_payload(hostname, outcomes), db_host)
        except AuthError:
            raise
        except Exception as error:  # pylint: disable=broad-exception-caught
            self.stats['errors'] += 1
            self.record_export_error(hostname, error)

    def imported_from_servicenow(self, db_host):
        """
        Whether a host comes from a ServiceNow account: exported, it would
        come back as a second CI
        """
        name = db_host.source_account_name
        if name and name not in self._account_types:
            account = Account.objects(name=name).first()
            self._account_types[name] = account.type if account else None
        return bool(name) and self._account_types[name] == 'servicenow'

    def export_db_host(self, db_host):
        """
        Export one host of the Syncer, unless a rule ignores it
        """
        hostname = db_host.hostname
        if self.imported_from_servicenow(db_host):
            if self.debug:
                self.console(f" * Skip {hostname}: imported from ServiceNow")
            return
        try:
            attributes = self.get_attributes(db_host, 'servicenow')
            if not attributes:
                return
            outcomes = self.get_host_data(db_host, attributes['all'])
        except Exception as error:  # pylint: disable=broad-exception-caught
            self.stats['errors'] += 1
            self.record_export_error(hostname, error)
            return
        self.export_object(hostname, outcomes, db_host)
#.
#   .-- Export hosts
    def summary(self):
        """ The counters of the run as one line """
        return ', '.join(f"{key}: {value}" for key, value in self.stats.items())

    def export_hosts(self):
        """
        Export all hosts and list rule rows to ServiceNow. A refused
        login stops the run and is raised after the summary.
        """
        if ':' in self.config['name']:
            # The account name is part of the correlation_id, <prefix><account>:<host>
            raise ServiceNowError(f"Account {self.config['name']}: a ServiceNow account "
                                  "that exports must not have ':' in its name")
        db_objects = Host.objects_by_filter(self._export_filter())
        aborted = None
        try:
            with Progress(SpinnerColumn(), MofNCompleteColumn(),
                          *Progress.get_default_columns(), TimeElapsedColumn()) as progress:
                # Values like [1] are no Rich markup
                self.console = lambda text: progress.console.print(
                    text, markup=False, highlight=False)
                task = progress.add_task("Exporting to ServiceNow", total=db_objects.count())
                for db_host in db_objects:
                    self.export_db_host(db_host)
                    progress.advance(task)
                # A row of a list rule is one more CI, named by the row
                for row in self.list_rows(named=True):
                    self.export_object(row.name, row.outcomes)
        except AuthError as error:
            aborted = error
        finally:
            self.console = print
        dry = ' (dry run, nothing written)' if self.dry_run else ''
        if aborted:
            dry += ' (ABORTED, login refused)'
        print(f"{CC.OKGREEN} -- {CC.ENDC}ServiceNow export{dry}: {self.summary()}")
        self.log_details.append(('summary', f"{dry.strip()} {self.summary()}".strip()))
        if aborted:
            raise aborted
#.
