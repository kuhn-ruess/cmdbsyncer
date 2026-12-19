"""
Import objects from ServiceNow
"""
# pylint: disable=too-many-lines
import re
import time

from requests.exceptions import RequestException
from requests.auth import HTTPBasicAuth
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn

from application.helpers.import_hostnames import import_hostnames, update_import_host
from application.helpers.inventory import run_inventory
from application.helpers.syncer_jinja import global_names
from application.models.account import Account
from application.models.host import Host
from application.modules.debug import ColorCodes as CC
from application.modules.plugin import Plugin
from application.modules.rule.list_source import template_variables


class ServiceNowError(Exception):
    """Raised on ServiceNow API errors."""


class AuthError(ServiceNowError):
    """ServiceNow refused the credentials of the account."""


# Headers of every Table API request
REQUEST_HEADERS = {'Accept': 'application/json'}

AUTH_BASIC = 'basic'
AUTH_OAUTH_CLIENT_CREDENTIALS = 'oauth_client_credentials'
AUTH_TYPES = (AUTH_BASIC, AUTH_OAUTH_CLIENT_CREDENTIALS)

# A throttled request (429) was refused and is safe to repeat. A busy
# node (503) may have done the work before answering, so only a read is
# repeated then. How often, and the longest Retry-After waited for.
RETRY_ATTEMPTS = 3
RETRY_MAX_WAIT = 30

# Prefix of the correlation_id the export stamps on the CIs it creates
DEFAULT_CORRELATION_PREFIX = 'cmdbsyncer:'

# How many records are read before the spinner says so again. A table of
# a large instance has hundreds of thousands of them, so the update must
# not cost anything per record.
PROGRESS_STEP = 500

# How many sys_ids one narrowed read asks for. They travel in the URL of
# a GET, so the list has to stay short enough for every gateway in front
# of the instance to pass it on.
SYS_ID_CHUNK = 50


def read_progress():
    """
    The spinner a paged read runs under. The Table API never says how
    many records are still to come, so there is no total to count to —
    what the spinner shows is that the read is still going.
    """
    return Progress(SpinnerColumn(), *Progress.get_default_columns(), TimeElapsedColumn())


# Headers ServiceNow answers a throttled request with. They also travel
# on a successful answer, which is what makes a run's remaining quota
# visible before it runs out.
RATE_LIMIT_HEADERS = ('X-RateLimit-Limit', 'X-RateLimit-Remaining',
                      'X-RateLimit-Reset', 'X-RateLimit-Rule', 'Retry-After')


def rate_limit_info(response):
    """
    The rate limit headers of an answer as {header: value}, empty when
    the instance sent none.
    """
    headers = getattr(response, 'headers', None) or {}
    return {name: headers[name] for name in RATE_LIMIT_HEADERS if name in headers}


def rate_limit_hint(response):
    """
    The rate limit headers as one parenthesised line for an error
    message, empty when there are none.
    """
    info = rate_limit_info(response)
    if not info:
        return ''
    return ' (' + ', '.join(f"{name}: {value}" for name, value in info.items()) + ')'


def answer_excerpt(response, length=300):
    """
    The beginning of an answer as one readable line.

    An instance that does not answer with JSON answers with a login page
    or a proxy error instead — the start of it is what says which of the
    two it is, so it belongs in the error message.
    """
    text = ' '.join((response.text or '').split())
    if len(text) > length:
        text = text[:length] + ' …'
    return text or '(empty answer)'


def no_json_message(response):
    """
    The error of an answer that is no JSON: the request never reached the
    Table API — a wrong instance address, a path already in the address,
    or something in front of the instance answering instead.
    """
    return (f"{response.status_code} from {response.url} — the answer is no JSON, "
            f"so nothing answers the Table API under this path. Check the address "
            f"and the API path of the account: a plain instance uses "
            f"https://instance.service-now.com with /api/now, a gateway in front "
            f"of it uses its own context path. Answer: {answer_excerpt(response)}")


def retry_wait(response, attempt):
    """
    Seconds to wait before repeating a request: its Retry-After in
    seconds, else a doubling backoff.
    """
    try:
        return max(float(response.headers.get('Retry-After')), 0)
    except (AttributeError, TypeError, ValueError):
        return 2 ** attempt


# The table ServiceNow keeps its CI relationships in, and the matcher
# that says a table's records find their host through it instead of
# through a reference field of their own
RELATION_TABLE = 'cmdb_rel_ci'
RELATION_MATCH = 'rel'

# The field naming the class of a CI, read along in a comparison
CLASS_FIELD = 'sys_class_name'


# Records of one name a comparison keeps, to show their fields
RECORDS_PER_NAME = 5
# Syncer hosts looked up outside the query per request
OUTSIDE_QUERY_CHUNK = 40


def short_name(name):
    """ A hostname without its domain, lower case """
    return name.split('.', 1)[0].lower()


def query_fields(query):
    """
    The fields the conditions of an encoded query test, e.g.
    ['monitor', 'location.name'] for monitor=true^ORlocation.name=X
    """
    fields = []
    for part in re.split(r'\^(?:OR(?!DERBY)|NQ)?', query or ''):
        if part.startswith('ORDERBY') or part in ('EQ', ''):
            continue
        if (found := re.match(r'[A-Za-z0-9_.]+', part)) and found[0] not in fields:
            fields.append(found[0])
    return fields


def compare_names(in_snow, classes, hostnames, class_labels=None, records=None):  # pylint: disable=too-many-locals
    """
    The number of Syncer hosts, the names found on both sides and on
    one side only, each with the classes of its ServiceNow records, and
    per class its names and how many of them have a Syncer host.
    `in_snow` and `classes` are keyed by the lower case name, `classes`
    holds the class ids, `class_labels` their display names, `records`
    the table and sys_id of the records of a name.
    A name of one side only gets a note when the other side has it under
    another domain.
    """
    class_labels = class_labels or {}
    records = records or {}
    in_syncer = {name.lower(): name for name in hostnames}
    short_snow = {}
    for key, name in in_snow.items():
        short_snow.setdefault(short_name(key), []).append(key)
    short_syncer = {}
    for key, name in in_syncer.items():
        short_syncer.setdefault(short_name(key), []).append(name)
    per_class = {}
    for key, found in classes.items():
        status = 'matched' if key in in_syncer else 'extra'
        for class_id in found:
            entry = per_class.setdefault(class_id, {
                'class': class_id, 'label': class_labels.get(class_id) or class_id,
                'matched': 0, 'extra': 0, 'names': []})
            entry[status] += 1
            entry['names'].append({'name': in_syncer.get(key) or in_snow[key],
                                   'host': status == 'matched'})
    for entry in per_class.values():
        entry['total'] = entry['matched'] + entry['extra']
        entry['names'].sort(key=lambda x: (not x['host'], x['name'].lower()))

    def listed(key, name, snow_key=None, note=''):
        """ One name with the classes and records of its ServiceNow name """
        snow_key = key if snow_key is None else snow_key
        return {'name': name, 'note': note, 'records': records.get(snow_key, []),
                'class': ', '.join(sorted(class_labels.get(c) or c
                                          for c in classes.get(snow_key, set()) - {''}))}

    def by_class(found):
        return sorted(found, key=lambda x: (x['class'], x['name']))

    missing_in_snow = []
    for key in in_syncer.keys() - in_snow.keys():
        # The same host in ServiceNow under another domain
        others = short_snow.get(short_name(key), [])
        missing_in_snow.append(listed(
            key, in_syncer[key], others[0] if others else '',
            f"Other domain in ServiceNow: {', '.join(in_snow[x] for x in others)}"
            if others else ''))
    missing_in_syncer = []
    for key in in_snow.keys() - in_syncer.keys():
        others = short_syncer.get(short_name(key), [])
        missing_in_syncer.append(listed(
            key, in_snow[key],
            note=f"Other domain in the Syncer: {', '.join(others)}" if others else ''))
    return {
        'syncer_hosts': len(in_syncer),
        'matched': by_class(listed(x, in_syncer[x]) for x in in_snow.keys() & in_syncer.keys()),
        'missing_in_snow': by_class(missing_in_snow),
        'missing_in_syncer': by_class(missing_in_syncer),
        # The classes with the most names first
        'by_class': sorted(per_class.values(), key=lambda x: (-x['total'], x['class'])),
    }


def pick_values(record, raw):
    """
    A record read with sysparm_display_value=all the way the account
    reads it: the raw values with `raw`, else the display values
    """
    return {key: value.get('value' if raw else 'display_value')
            if isinstance(value, dict) else value
            for key, value in record.items()}


def class_of(record):
    """
    The class id and display name of a record read with
    sysparm_display_value=all, where every field is a dict of both
    """
    value = record.get(CLASS_FIELD)
    if isinstance(value, dict):
        return value.get('value') or '', value.get('display_value') or ''
    return value or '', value or ''


def compared_names(syncer, record):
    """ The names of a record read with sysparm_display_value=all """
    raw = syncer.config.get('sysparm_display_value', 'true') == 'false'
    return syncer.record_hostnames(syncer.flatten_record(pick_values(record, raw)))


def keep_record(kept, table, record):
    """ Remember table and sys_id of a record in the list `kept` """
    sys_id = pick_values(record, True).get('sys_id')
    if sys_id and len(kept) < RECORDS_PER_NAME:
        kept.append({'table': table, 'sys_id': sys_id})


def note_outside_query(syncer, tables, missing):
    """
    Look up the Syncer hosts ServiceNow did not deliver without the
    query of the account: a record of the same short name that the
    query leaves out gets noted with the values of the fields the query
    tests, e.g. monitor=false. `missing` are entries of the comparison,
    those with a note already are not looked up. One request per
    OUTSIDE_QUERY_CHUNK hosts and table, so the list page asks for a
    chunk at a time.
    """
    query = syncer.config.get('sysparm_query')
    todo = {short_name(x['name']): x for x in missing if not x['note']}
    if not query or not todo:
        return
    field = syncer.config.get('hostname_field') or 'name'
    tested = query_fields(query)
    fields = ','.join(dict.fromkeys(
        [field, CLASS_FIELD, 'sys_id'] + tested
        + split_tables(syncer.config.get('sysparm_fields') if syncer.config.get(
            'rewrite_hostname') else '')))
    shorts = sorted(todo)
    for start in range(0, len(shorts), OUTSIDE_QUERY_CHUNK):
        lookup = '^OR'.join(f"{field}STARTSWITH{x}"
                            for x in shorts[start:start + OUTSIDE_QUERY_CHUNK])
        for table in split_tables(tables):
            for record in syncer.get_table(table, query=lookup, fields=fields, display='all'):
                note_record(syncer, todo, table, record, tested)


def note_record(syncer, todo, table, record, tested):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """ Note a record found outside the query at its Syncer host in `todo` """
    values = pick_values(record, False)
    for name in compared_names(syncer, record):
        entry = todo.get(short_name(name))
        if entry is None:
            continue
        if not entry['note']:
            where = '' if name.lower() == entry['name'].lower() else f" as {name}"
            shown = ', '.join(f"{x}={values.get(x) or ''}" for x in tested)
            entry['note'] = f"Outside the query{where}: {shown}"
        keep_record(entry['records'], table, record)


def get_record(syncer, table, sys_id):
    """ Every field of one record of `table`, empty ones included """
    found = syncer.read_page(table, syncer.table_params(1, query=f"sys_id={sys_id}",
                                                        fields=''))
    return syncer.flatten_record(found[0], keep_empty=True) if found else None


def relation_types(config):
    """ The relation types an account inventorizes with, empty for all """
    return [x.strip() for x in str(config.get('inventorize_relation_types') or '').split(',')
            if x.strip()]


def record_relations(syncer, sys_id):
    """
    The relations of one CI, read from the relationship table with the
    sys_id on either end. Every relation, whatever its type: a type the
    account leaves out is marked, since a relation inventorize does not
    use is what a debug view has to show. Per relation the type, the
    role of the other CI (`parent` or `child`), its name, class and
    sys_id.
    """
    types = relation_types(syncer.config)
    relations = []
    for record in syncer.get_table(
            RELATION_TABLE, query=f"parent={sys_id}^ORchild={sys_id}",
            fields='type,parent,child,parent.sys_class_name,child.sys_class_name',
            display='all'):
        values, names = pick_values(record, True), pick_values(record, False)
        other = 'child' if values.get('parent') == sys_id else 'parent'
        relations.append({
            'type': names.get('type') or '',
            'direction': other,
            'name': names.get(other) or '',
            'sys_id': values.get(other) or '',
            'class': values.get(f"{other}.sys_class_name") or '',
            'class_label': names.get(f"{other}.sys_class_name") or '',
            'inventorized': not types or names.get('type') in types,
        })
    return sorted(relations, key=lambda x: (x['type'], x['direction'], x['name'].lower()))


def split_tables(value):
    """
    The tables of a comma separated list. An empty custom field arrives
    as False, so it cannot be split as it is.
    """
    return [x.strip() for x in str(value or '').split(',') if x.strip()]


def parse_inventorize_tables(value):
    """
    The tables whose records are attached to an existing host, as
    [(table, matcher)].

    Written as `table:matcher` pairs, comma separated. The matcher is
    either the field of the record that names its host, or `rel` — then
    the host is looked up in the relationship table, which is how
    ServiceNow links a CI that carries no reference of its own:

    `cmdb_ci_network_adapter:cmdb_ci, cmdb_ci_db_instance:rel`

    A malformed pair raises instead of being skipped: the list is short
    and written by hand, so a typo must not silently drop a table.
    """
    tables = []
    for part in str(value or '').split(','):
        part = part.strip()
        if not part:
            continue
        table, separator, field = part.partition(':')
        if not separator or not table.strip() or not field.strip():
            raise ServiceNowError(
                f"Invalid entry {part!r} in 'inventorize_tables', "
                f"expected 'table:field'")
        tables.append((table.strip(), field.strip()))
    return tables


class SyncServiceNow(Plugin):  # pylint: disable=too-many-public-methods
    """
    ServiceNow sync options
    """

    name = "ServiceNow: Import hosts"

    # The OAuth token of this run, see _oauth_token
    _token = None
    # correlation_id prefixes of the own exports, see own_prefixes
    _own_prefixes = None

#   .-- Flatten a record
    @staticmethod
    def flatten_record(record, keep_empty=False):
        """
        Turn a single ServiceNow table record into a flat label dict.

        With ``sysparm_display_value=true`` every field is a plain string,
        but reference fields can still arrive as ``{"link": ..., "value":
        ...}`` dicts (e.g. when display values are off). Fold those down to
        the display value / value so labels stay simple key=value pairs.

        The import drops the fields a record leaves empty — an empty
        label has nothing to export. A query keeps them: seeing that a
        field exists but is empty on this record is exactly what answers
        why the hostname field or a query finds nothing.
        """
        labels = {}
        for key, value in record.items():
            if isinstance(value, dict):
                value = value.get('display_value', value.get('value', ''))
            if value in (None, ''):
                if not keep_empty:
                    continue
                value = ''
            labels[key] = str(value)
        return labels

#.
#   .-- One Table API request
    def table_url(self, table):
        """
        Table API endpoint of one table.

        The path in front of `/table/<name>` is configurable because the
        instance is not always talked to directly: an API gateway in
        front of it publishes the same tables under its own context path.
        An account without the field keeps the `/api/now` of a plain
        instance, an empty field puts the table straight behind the
        address.
        """
        address = self.config['address'].rstrip('/')
        api_path = (self.config.get('api_path', '/api/now') or '').strip('/')
        if api_path:
            return f"{address}/{api_path}/table/{table}"
        return f"{address}/table/{table}"

    @property
    def auth_type(self):
        """ basic or oauth_client_credentials, basic when the account sets none """
        value = str(self.config.get('auth_type') or AUTH_BASIC).strip().lower()
        if value not in AUTH_TYPES:
            raise ServiceNowError(f"Unknown auth_type '{value}', use "
                                  f"{' or '.join(AUTH_TYPES)}")
        return value

    def _oauth_token(self, renew=False):
        """
        The OAuth access token of the client credentials grant, fetched
        once per run. read_only, so a dry run gets a real token too.
        Client id in oauth_client_id, client secret in the password.
        """
        if self._token and not renew:
            return self._token
        address = self.config['address'].rstrip('/')
        path = str(self.config.get('oauth_token_path') or '/oauth_token.do').strip()
        url = f"{address}/{path.lstrip('/')}"
        form = {'grant_type': 'client_credentials',
                'client_id': str(self.config.get('oauth_client_id') or '').strip(),
                'client_secret': self.config.get('password') or ''}
        if not form['client_id'] or not form['client_secret']:
            raise AuthError("auth_type oauth_client_credentials needs oauth_client_id and "
                            "the client secret in the password of the account")
        try:
            response = self.inner_request('POST', url=url, data=form, read_only=True,
                                          headers=REQUEST_HEADERS)
        except RequestException as error:
            raise ServiceNowError(f"Could not reach ServiceNow: {error}") from error
        try:
            token = response.json().get('access_token')
        except (ValueError, AttributeError):
            token = None
        if response.status_code >= 400 or not token:
            raise AuthError(
                f"{response.status_code} from {url}: no OAuth token for client "
                f"{form['client_id']} — check client id and secret, the OAuth Application "
                f"User of the client and the system property "
                f"glide.oauth.inbound.client.credential.grant_type.enabled. "
                f"Answer: {answer_excerpt(response)}")
        self._token = token
        return token

    def api_request(self, method, url, params=None, json=None):
        """
        One request to the Table API with the credentials of the account,
        through inner_request, so dry run, certificate check, proxy and
        timeouts of the account apply. Returns the response of a success.

        A refused OAuth token is renewed once, then a 401 raises AuthError.
        A 429 is repeated after its Retry-After, a 503 only for a GET —
        a write may already be done. Any other error raises ServiceNowError.
        """
        renewed = False
        attempt = 0
        while True:
            headers = dict(REQUEST_HEADERS)
            kwargs = {'url': url, 'headers': headers, 'params': params}
            if json is not None:
                kwargs['json'] = json
            if self.auth_type == AUTH_OAUTH_CLIENT_CREDENTIALS:
                headers['Authorization'] = f"Bearer {self._oauth_token(renew=renewed)}"
            else:
                kwargs['auth'] = HTTPBasicAuth(self.config['username'], self.config['password'])
            try:
                response = self.inner_request(method, **kwargs)
            except RequestException as error:
                raise ServiceNowError(f"Could not reach ServiceNow: {error}") from error

            # Kept for the query view, which shows what is left of the quota
            self.last_rate_limit = rate_limit_info(response)
            status = response.status_code
            if status == 401 and not renewed and self.auth_type != AUTH_BASIC:
                renewed = True
                continue
            if (status == 429 or (status == 503 and method.upper() == 'GET')) \
                    and attempt < RETRY_ATTEMPTS \
                    and (wait := retry_wait(response, attempt)) <= RETRY_MAX_WAIT:
                attempt += 1
                print(f"{CC.WARNING} -- {CC.ENDC}ServiceNow answered {status}, "
                      f"try {attempt} of {RETRY_ATTEMPTS} again in {wait:g}s")
                time.sleep(wait)
                continue
            if status < 400:
                return response
            raise self._request_error(response)

    def _request_error(self, response):
        """
        The ServiceNowError of an answer that is no success
        """
        limits = rate_limit_hint(response)
        if response.status_code == 429:
            return ServiceNowError(
                f"429 from {response.url}: ServiceNow is rate limiting this account"
                f"{limits}. Wait for the reset, lower sysparm_limit so a run does "
                f"fewer requests, or raise the limit of the inbound REST rule. "
                f"Answer: {answer_excerpt(response)}")
        if response.status_code == 401:
            # The body is the difference between wrong credentials, a
            # locked user and a gateway that answers 401 while throttling
            return AuthError(
                f"401 from {response.url}: invalid login for ServiceNow — check "
                f"the credentials of the account ({self.auth_type}) and the roles of "
                f"the user{limits}. Answer: {answer_excerpt(response)}")
        try:
            payload = response.json()
        except ValueError:
            return ServiceNowError(no_json_message(response))
        error_payload = payload.get('error') if isinstance(payload, dict) else None
        if not error_payload:
            return ServiceNowError(f"{response.status_code} from {response.url}{limits}: "
                                   f"{answer_excerpt(response)}")
        message = error_payload.get('message', error_payload) \
                    if isinstance(error_payload, dict) else error_payload
        detail = error_payload.get('detail') if isinstance(error_payload, dict) else ''
        return ServiceNowError(f"{response.status_code} from {response.url}{limits}: "
                               f"{message}{' — ' + detail if detail else ''}")

    def page_size(self):
        """
        How many records one request asks the instance for, None when
        the account leaves sysparm_limit empty: then no limit is sent and
        a table is read in one request, the instance's own limit applies.
        An account without the field keeps the 1000 it always had.
        """
        value = str(self.config.get('sysparm_limit', 1000) or '').strip()
        if not value:
            return None
        try:
            return int(value) if int(value) > 0 else None
        except ValueError:
            return 1000

    def table_params(self, limit, offset=0, query=None, fields=None,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                     display=None):
        """
        Query parameters of one Table API request, built from the
        account. `query`, `fields` and `display` replace the account's own
        ones — a read of the relationship table narrows itself that way.
        """
        params = {
            'sysparm_display_value': display or self.config.get('sysparm_display_value',
                                                                'true'),
            'sysparm_exclude_reference_link': 'true',
            # Nothing here reads the total number of records, and the
            # count query the instance does for it is what makes every
            # page of a large table slow
            'sysparm_no_count': 'true',
        }
        if limit:
            params['sysparm_limit'] = limit
            params['sysparm_offset'] = offset
        if query := (self.config.get('sysparm_query') if query is None else query):
            params['sysparm_query'] = query
        if fields := (self.config.get('sysparm_fields') if fields is None else fields):
            params['sysparm_fields'] = fields
        return params

    def read_page(self, table, params):
        """
        Records of one Table API request. Raises ServiceNowError with the
        reason the instance gave when the table could not be read — in
        debug mode together with the whole request, proxy and headers
        included, since a refusing proxy or gateway rarely says why.
        """
        try:
            return self._read_page(table, params)
        except ServiceNowError as error:
            if not self.debug:
                raise
            details = self.request_details('GET', self.table_url(table), params,
                                           REQUEST_HEADERS)
            raise ServiceNowError('\n'.join([str(error), *details])) from error

    def _read_page(self, table, params):
        """
        Records of one Table API request, see read_page
        """
        response = self.api_request('GET', self.table_url(table), params=params)
        try:
            payload = response.json()
        except ValueError as error:
            raise ServiceNowError(no_json_message(response)) from error
        if 'error' in payload:
            raise self._request_error(response)
        return payload.get('result', [])

#.
#   .-- Read one table (paged)
    def get_table(self, table, query=None, fields=None, display=None):
        """
        Yield all records of a ServiceNow table, paging through the
        Table API with sysparm_limit/sysparm_offset until exhausted.
        Without a page size the table is read in one request.
        """
        limit = self.page_size()
        offset = 0
        while True:
            results = self.read_page(
                table, self.table_params(limit, offset, query, fields, display))
            if not results:
                break

            yield from results

            if not limit or len(results) < limit:
                break
            offset += limit

#.
#   .-- Hostnames of a record
    def record_hostnames(self, labels):
        """
        The hostnames a record would be imported under, none when the
        record carries no value in the hostname field of the account.
        Usually one, several when `rewrite_hostname` renders a list.
        """
        hostname = labels.get(self.config.get('hostname_field') or 'name')
        if not hostname:
            return []
        return [x for x in import_hostnames(hostname, self.config, labels) if x]

#.
#   .-- Relationship table
    def relation_query(self, table=None):
        """
        The encoded query that narrows the relationship table.

        Two things narrow it, and both are asked of the instance instead
        of read and thrown away here. The relation types of the account,
        and — the one that decides how long a run takes — the class of
        the table being inventorized: a relation with that class on
        neither of its ends can never be looked up, so reading it means
        paging through hundreds of thousands of rows for nothing.
        """
        conditions = []
        if types := relation_types(self.config):
            conditions.append(f"type.nameIN{','.join(types)}")
        if table:
            # INSTANCEOF instead of '=': the Table API of a base table
            # answers with the records of its subclasses too, and their
            # relations have to be found the same way. The 'OR' binds to
            # the condition right in front of it, so the class matches
            # on either end while the types still have to match.
            conditions.append(f"child.sys_class_nameINSTANCEOF{table}")
            conditions.append(f"ORparent.sys_class_nameINSTANCEOF{table}")
        return '^'.join(conditions)

    def _read_relations(self, query):
        """
        Every CI of the relationship table mapped to the CIs it is
        related to, for the relations the query lets through.

        Both directions are indexed on purpose: whether the syncer's
        host stands in `parent` or in `child` depends on the relation
        type ("Contains" vs "Contained by"), and looking at both sides
        finds the partner either way — one setting less to get wrong.
        """
        index = {}
        count = 0
        with read_progress() as progress:
            task = progress.add_task(f"Reading {RELATION_TABLE}", total=None)
            # Only the two ends of a relation are used, so only they are
            # asked for: a full record of every relation is what made
            # this read take minutes on a large instance
            for record in self.get_table(RELATION_TABLE, query=query, fields='parent,child'):
                count += 1
                if count % PROGRESS_STEP == 0:
                    progress.update(task, description=f"Reading {RELATION_TABLE} "
                                                      f"({count} relations)")
                labels = self.flatten_record(record)
                parent, child = labels.get('parent'), labels.get('child')
                if not parent or not child:
                    continue
                index.setdefault(parent.lower(), set()).add(child)
                index.setdefault(child.lower(), set()).add(parent)
        print(f"{CC.OKGREEN} -- {CC.ENDC}{count} relation(s) read, "
              f"{len(index)} object(s) with a relation")
        return index

    def _relations_for(self, query):
        """
        The relationship index of one query, read once per run and then
        kept. Keyed by the query and not by the table so that every
        table narrowing the same way shares the read — above all the
        unnarrowed fallback below, which is the expensive one.
        """
        if self._relation_index is None:
            self._relation_index = {}
        if query not in self._relation_index:
            if query:
                print(f"{CC.OKGREEN} -- {CC.ENDC}ServiceNow: Reading {RELATION_TABLE} "
                      f"with '{query}'")
            self._relation_index[query] = self._read_relations(query)
        return self._relation_index[query]

    def relation_index(self, table=None):
        """
        The relationship index used for one inventorized table.

        An instance that does not answer the narrowed query the way it
        is meant to would leave every record of the table without a
        host. So an empty answer is not believed: the table is then read
        the unnarrowed way once, which is slow but never wrong.
        """
        index = self._relations_for(self.relation_query(table))
        if not index and table:
            print(f"{CC.WARNING} -- {CC.ENDC}No relation matched — reading "
                  f"{RELATION_TABLE} without the class of {table}")
            index = self._relations_for(self.relation_query())
        return index

#.
#   .-- Hosts of this account by their ServiceNow name
    def _load_hosts(self):
        """
        Read the hosts this account imported once, into the two indexes
        the inventorize run looks them up with: by the name ServiceNow
        knows them under, and by their sys_id.

        A relation and a reference field name the CI, while the import
        may have created the host under a different name — with the
        domain appended, for example. The CI name is on the host as the
        label the import wrote it to, so that label is what identifies
        it: `ldom-s02` finds `ldom-s02.munich-airport.de`. A CI the
        import turned into several hosts finds all of them.
        """
        if self._host_index is not None:
            return
        index = {}
        sys_ids = set()
        label = self.config.get('inventorize_host_label')
        for host in Host.objects(source_account_id=self.account_id)\
                        .only('hostname', 'labels'):
            labels = host.labels or {}
            if label and (value := labels.get(label)):
                index.setdefault(value, []).append(host.hostname)
            if sys_id := labels.get('sys_id'):
                sys_ids.add(sys_id)
        if label:
            print(f"{CC.OKGREEN} -- {CC.ENDC}{len(index)} host(s) known by their "
                  f"'{label}'")
        self._host_index = index
        self._host_sys_ids = sys_ids

    def host_index(self):
        """
        The hosts of this account by the name ServiceNow knows them under
        """
        self._load_hosts()
        return self._host_index

    def host_sys_ids(self):
        """
        The sys_ids ServiceNow knows this account's hosts under, taken
        from the label the import wrote them to
        """
        self._load_hosts()
        return self._host_sys_ids

#.
#   .-- Hosts a record belongs to
    def record_hosts(self, labels, matcher, table=None):
        """
        The hosts a record of a child table belongs to — none when it
        references nothing, more than one when a relationship puts it on
        several servers.

        The found CI name is resolved to the host the import created
        for it, see `host_index`. Only a name no host carries falls back
        to `inventorize_rewrite_parent`, which adapts it the way
        `rewrite_hostname` adapts an imported one.
        """
        if matcher == RELATION_MATCH:
            found = self.relation_index(table).get((labels.get('name') or '').lower(), set())
        else:
            found = {labels[matcher]} if labels.get(matcher) else set()

        index = self.host_index()
        rewrite = self.config.get('inventorize_rewrite_parent')
        hosts = []
        for name in sorted(found):
            # The label lookup knows the real hostname; only a CI the
            # import never created falls through to the rewrite, and
            # then run_inventory reports it as unknown
            if name in index:
                hosts.extend(index[name])
            elif rewrite:
                hosts.append(Host.rewrite_hostname(name, rewrite, labels))
            else:
                hosts.append(name)
        return hosts

#.
#   .-- Attach child tables to their hosts
    def inventorize_queries(self, matcher):
        """
        The encoded queries one inventorized table is read with, and
        whether they were derived rather than configured.

        The account's own `inventorize_query` wins when it is set.
        Without it the read narrows itself to the records that reference
        one of this account's hosts, by the sys_ids ServiceNow knows
        them under: a table holds the records of every CI of the
        instance — the network adapters of every tablet sit in the same
        table as the ones of the servers — and only the ones pointing at
        a host can ever be attached to one.

        The sys_id is what the reference really holds, so this asks the
        exact question and needs nothing to be true about the CMDB's
        class hierarchy. It goes out in chunks because it travels in the
        URL of a GET.
        """
        if custom := str(self.config.get('inventorize_query') or '').strip():
            return [custom], False
        sys_ids = sorted(self.host_sys_ids())
        if matcher == RELATION_MATCH or not sys_ids:
            # A relation is narrowed on the relationship table itself,
            # and hosts imported without their sys_id cannot be asked for
            return [''], False
        return [f"{matcher}IN{','.join(sys_ids[at:at + SYS_ID_CHUNK])}"
                for at in range(0, len(sys_ids), SYS_ID_CHUNK)], True

    def _group_record(self, grouped, record, matcher, table):
        """
        Put one record under every host it belongs to. Says whether it
        found one — a record naming no CI belongs nowhere.
        """
        labels = self.flatten_record(record)
        hosts = self.record_hosts(labels, matcher, table)
        for host in hosts:
            grouped.setdefault(host, []).append(labels)
        return bool(hosts)

    def _read_table_records(self, table, matcher, queries):
        """
        The records of one table grouped under the host they belong to,
        as (grouped, records read, records naming no CI). A narrowed
        read asks for its records in more than one go, which is why this
        takes a list of queries and not one.

        A table of a large instance is read page by page, which takes
        long enough that the read runs under a spinner — without it a
        run looks like it is doing nothing.
        """
        grouped = {}
        count = 0
        without_host = 0
        # The query and the field list of the account belong to the
        # import; an inventorized table is a different table and has its
        # own, so neither is inherited here
        fields = str(self.config.get('inventorize_fields') or '').strip()
        with read_progress() as progress:
            task = progress.add_task(f"Reading {table}", total=None)
            for number, query in enumerate(queries, start=1):
                part = f" [{number}/{len(queries)}]" if len(queries) > 1 else ""
                for record in self.get_table(table, query=query, fields=fields):
                    count += 1
                    if count % PROGRESS_STEP == 0:
                        progress.update(task,
                                        description=f"Reading {table}{part} ({count} records, "
                                                    f"{len(grouped)} host(s) matched)")
                    if not self._group_record(grouped, record, matcher, table):
                        without_host += 1
        return grouped, count, without_host

    def group_table_records(self, table, matcher):
        """
        The records of one table grouped under the host they belong to.

        A derived query is not believed when it finds nothing: a
        matcher that is no reference field, or hosts imported without
        their sys_id, would otherwise silently inventorize nothing at
        all. The table is then read unnarrowed once, which is slow but
        never wrong.
        """
        if matcher == RELATION_MATCH:
            # Read before the spinner below starts: the relationship
            # table runs under a spinner of its own, and rich allows
            # only one live display at a time
            self.relation_index(table)
        queries, derived = self.inventorize_queries(matcher)
        if derived:
            print(f"{CC.OKGREEN} -- {CC.ENDC}Reading {table} for the "
                  f"{len(self.host_sys_ids())} host(s) of this account, "
                  f"in {len(queries)} request(s)")
        elif queries != ['']:
            print(f"{CC.OKGREEN} -- {CC.ENDC}Reading {table} with '{queries[0]}'")
        grouped, count, without_host = self._read_table_records(table, matcher, queries)
        if not count and derived:
            print(f"{CC.WARNING} -- {CC.ENDC}No record matched — reading {table} "
                  f"without the sys_ids of the hosts")
            grouped, count, without_host = self._read_table_records(table, matcher, [''])
        print(f"{CC.OKGREEN} -- {CC.ENDC}{count} record(s) read from {table}")
        if without_host:
            # Counted, not logged one by one: a table holds the records
            # of every CI of the instance, and a log entry per skipped
            # record let the log of a run grow without an end
            print(f"{CC.WARNING} -- {CC.ENDC}{without_host} record(s) name no CI "
                  f"in '{matcher}'")
            self.log_details.append((f'{table}_records_without_ci', without_host))
        return grouped

    def drop_unknown_hosts(self, grouped, table):
        """
        The groups whose host the Syncer really has.

        An inventorized table holds the records of every CI of the
        instance, not only of the imported ones — the network adapters
        of every phone sit in the same table as the ones of the servers.
        Asking once which of the named CIs are hosts drops the rest here
        instead of doing a database query and a line of output for each
        of them.
        """
        if not grouped or self.config.get('inventorize_match_by_domain'):
            # Then a host is found by the end of its name, so an exact
            # lookup cannot say whether it exists
            return grouped
        wanted = sorted(set(grouped) | {x.lower() for x in grouped})
        known = set(Host.objects(hostname__in=wanted).distinct('hostname'))
        found = {x: records for x, records in grouped.items()
                 if x in known or x.lower() in known}
        if unknown := sorted(set(grouped) - set(found)):
            print(f"{CC.WARNING} -- {CC.ENDC}{len(unknown)} named CI(s) have no host in "
                  f"the Syncer, e.g. {', '.join(unknown[:3])}")
            self.log_details.append((f'{table}_ci_without_host', len(unknown)))
        return found

    def inventorize_data(self):
        """
        Attach the records of the configured tables to the hosts they
        belong to, instead of importing them as hosts of their own.

        Every record becomes one numbered group of inventory attributes
        below its table's key, so a server with three network cards
        carries all three.
        """
        if not self.config.get('inventorize_key'):
            raise ServiceNowError("The account has no 'inventorize_key' set")
        tables = parse_inventorize_tables(self.config.get('inventorize_tables'))
        if not tables:
            raise ServiceNowError("The account has no table in 'inventorize_tables'")

        # The hostname rewrite of the account belongs to the import; the
        # parent name has its own, so run_inventory must not apply that
        # one on top of it
        config = dict(self.config, rewrite_hostname='')

        for table, matcher in tables:
            print(f"{CC.OKGREEN} -- {CC.ENDC}ServiceNow: Processing table {table}")
            grouped = self.drop_unknown_hosts(self.group_table_records(table, matcher), table)
            objects = [(parent, self.number_records(records))
                       for parent, records in grouped.items()]
            print(f"{CC.OKGREEN} -- {CC.ENDC}{len(objects)} host(s) matched in {table}")
            run_inventory(config, objects, sub_key=table)

    @staticmethod
    def number_records(records):
        """
        Records of one host as one flat attribute dict, every field
        prefixed with the number of the record it came from. Flat on
        purpose: a nested dict only becomes usable in rules when
        LABELS_ITERATE_FIRST_LEVEL is switched on, this shape always is.
        """
        return {f"{index}_{field}": value
                for index, labels in enumerate(records)
                for field, value in labels.items()}

#.
#   .-- Query one table
    last_rate_limit = None

    # The relationship index of every query an inventorized table
    # matched through, read once per query
    _relation_index = None

    # The account's hosts by the label carrying their ServiceNow name,
    # and the sys_ids ServiceNow knows them under
    _host_index = None
    _host_sys_ids = None

    def query_table(self, tables, limit=25):
        """
        Read at most `limit` records of each of `tables`, comma separated,
        the way the import reads them, without touching a single object
        of the syncer. Returns the requests it did, what the instance said
        about the rate limit and the records of all tables as {'urls':,
        'params':, 'limits':, 'records': [{'table':, 'hostname':,
        'labels':, 'sys_id':}]}. The hostname is empty for records the
        import would skip.

        The sys_id is asked for even when the field list leaves it out,
        the relations of a record are read by it; it is then not shown
        among the fields.
        """
        params = self.table_params(limit)
        asked = split_tables(params.get('sysparm_fields'))
        if asked and 'sys_id' not in asked:
            params['sysparm_fields'] = ','.join(asked + ['sys_id'])
        records = []
        for table in split_tables(tables):
            records += [{'table': table, 'labels': self.flatten_record(x, keep_empty=True)}
                        for x in self.read_page(table, params)]
        for record in records:
            labels = record['labels']
            shown = not asked or 'sys_id' in asked
            record['sys_id'] = labels.get('sys_id', '') if shown else labels.pop('sys_id', '')
            record['hostname'] = '' if self.own_record(labels) else \
                ', '.join(self.record_hostnames(labels))
        return {
            'urls': [self.table_url(x) for x in split_tables(tables)],
            'params': params,
            'limits': self.last_rate_limit or {},
            'records': records,
        }

    def compare_hosts(self, tables, hostnames):
        """
        Read every record of `tables`, comma separated, the way the import
        does and compare the names of all of them together with
        `hostnames`, the hosts of the syncer.
        Names are compared without case, ServiceNow often keeps them in
        capitals. Changes nothing.

        Without a hostname rewrite only the hostname field and the class
        are asked for, which keeps the read of a large table short. A
        rewrite may use any field, so then the field list of the account
        applies, with the class added.

        Every ServiceNow name comes with the class of its records, and
        `by_class` lists per class its names and how many of them have a
        Syncer host, the classes with most names first. The read asks for
        display value and value of every field: the class shows under
        both its name and its id, and the hostname is taken the way the
        account's sysparm_display_value takes it.
        """
        fields = self._compare_fields()
        in_snow = {}
        classes = {}
        class_labels = {}
        found = {}
        counts = {'records': 0, 'unnamed': 0}
        for table in split_tables(tables):
            for record in self.get_table(table, fields=fields or None, display='all'):
                counts['records'] += 1
                class_id, class_labels[class_id] = class_of(record)
                names = compared_names(self, record)
                if not names:
                    counts['unnamed'] += 1
                for name in names:
                    in_snow.setdefault(name.lower(), name)
                    classes.setdefault(name.lower(), set()).add(class_id)
                    keep_record(found.setdefault(name.lower(), []), table, record)
        result = compare_names(in_snow, classes, hostnames, class_labels, found)
        return {
            'urls': [self.table_url(x) for x in split_tables(tables)],
            'params': self.table_params(self.page_size(), fields=fields or None,
                                        display='all'),
            'limits': self.last_rate_limit or {},
            'snow_names': len(in_snow),
            **counts,
        } | result

    def _compare_fields(self):
        """
        The fields a comparison reads. Without a hostname rewrite only the
        hostname field, the class and the sys_id, a rewrite may use any
        field, so then the field list of the account with both added.
        """
        fields = self.config.get('sysparm_fields')
        if not self.config.get('rewrite_hostname'):
            return f"{self.config.get('hostname_field') or 'name'},{CLASS_FIELD},sys_id"
        if fields:
            have = [x.strip() for x in fields.split(',')]
            fields = ','.join([fields] + [x for x in (CLASS_FIELD, 'sys_id') if x not in have])
        return fields

#.
#   .-- Records the Syncer exported itself
    def correlation_prefix(self):
        """ The prefix of the correlation_id of an exported CI """
        return str(self.config.get('export_correlation_prefix') or '').strip() \
            or DEFAULT_CORRELATION_PREFIX

    def excludes_own_records(self):
        """
        Whether the import leaves out the CIs an export of this Syncer
        created, on unless the account switches it off
        """
        return str(self.config.get('import_exclude_own_records', True)).strip().lower() \
            not in ('', 'false', '0', 'no', 'off', 'none')

    def own_prefixes(self):
        """
        The correlation_id prefixes of the CIs the ServiceNow accounts of
        this Syncer export: <prefix><account>:. Only these, a CI someone
        else marks with the prefix alone stays in the import.
        """
        if self._own_prefixes is None:
            prefix = self.correlation_prefix()
            self._own_prefixes = tuple(
                f"{prefix}{name}:" for name in Account.objects(type='servicenow').scalar('name')
                if name and ':' not in name)
        return self._own_prefixes

    def own_record(self, labels):
        """
        True for a record an export of this Syncer created, by the
        prefix of its correlation_id
        """
        return self.excludes_own_records() and \
            str(labels.get('correlation_id') or '').startswith(self.own_prefixes())

#.
#   .-- Import hosts
    def _import_fields(self):
        """
        The field list the import asks for and the fields it asks for
        only to name the host. A field list without the hostname field,
        or without a field the hostname rewrite reads, would leave the
        records without their name and the import would skip them, so
        those fields are added; they become labels only when the list
        names them. The check for records of the own export also needs
        the correlation_id. (None, ()) keeps the account's own list.
        """
        asked = split_tables(self.config.get('sysparm_fields'))
        if not asked:
            return None, ()
        rewrite = template_variables(self.config.get('rewrite_hostname') or '')
        needed = [self.config.get('hostname_field') or 'name'] + sorted(
            rewrite - global_names() - {'HOSTNAME'})
        if self.excludes_own_records():
            needed.append('correlation_id')
        unlisted = tuple(dict.fromkeys(x for x in needed if x not in asked))
        if not unlisted:
            return None, ()
        return ','.join(asked + list(unlisted)), unlisted

    def import_hosts(self):
        """
        Import objects from ServiceNow tables into the Syncer
        """
        tables = split_tables(self.config.get('tables'))
        if not tables:
            raise ServiceNowError("The account has no table in 'tables'")

        fields, unlisted = self._import_fields()
        for table in tables:
            print(f"{CC.OKGREEN} -- {CC.ENDC}ServiceNow: Processing table {table}")
            count = 0
            unnamed = 0
            own = 0

            for record in self.get_table(table, fields=fields):
                labels = self.flatten_record(record)
                if self.own_record(labels):
                    own += 1
                    continue

                hostnames = self.record_hostnames(labels)
                for key in unlisted:
                    labels.pop(key, None)
                if not hostnames:
                    unnamed += 1
                    continue

                for hostname in hostnames:
                    print(f"{CC.HEADER}Process Object: {hostname}{CC.ENDC}")

                    if update_import_host(Host.get_host(hostname), labels, self.config):
                        count += 1
                    else:
                        print(f"{CC.WARNING} * {CC.ENDC} Managed by different master")

            if own:
                self.log_details.append(('skipped_own_records', f"{table}: {own} records"))
            if unnamed:
                # One entry per table, a line per record floods the log.
                self.log_details.append(
                    ('skipped_without_hostname', f"{table}: {unnamed} records"))
            skipped = f", left out {own} created by this Syncer" if own else ''
            print(f"{CC.OKGREEN} -- {CC.ENDC}Imported {count} objects from {table}{skipped}\n")
