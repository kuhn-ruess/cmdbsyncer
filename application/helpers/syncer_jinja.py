"""
Syncers Jinja Functions
"""
# pylint: disable=import-outside-toplevel,logging-fstring-interpolation
# pylint: disable=missing-function-docstring
import ast
import datetime
import ipaddress
import re
from types import SimpleNamespace
import jinja2
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from application import logger
from application.helpers.label_hash import syncer_hash
from application.helpers.get_account import get_account_variable


# render_jinja renders data values (rule conditions, regex patterns,
# config payloads, passwords) that are sent to external APIs — never
# inserted into HTML. Autoescaping here turns regex/config characters
# (`&`, `<`, `>`, `'`, `"`) into HTML entities and breaks rule
# conditions sent to Checkmk. HTML contexts do their own escaping via
# Flask/Jinja at template render time.
JINJA_ENV = SandboxedEnvironment(autoescape=False)

# Template objects are expensive to build (parse + compile) and
# immutable afterwards, so we memoize by (mode, source). Two separate
# envs so StrictUndefined and the default undefined don't collide.
_STRICT_ENV = JINJA_ENV.overlay()
_TEMPLATE_CACHE = {}

def _cmk_cleanup_tag_id(value):
    """
    Lazily import the Checkmk helper to avoid circular imports while still
    exposing the cleanup function to Jinja templates.
    """
    from application.plugins.checkmk.helpers import cmk_cleanup_tag_id as _cleanup

    return _cleanup(value)


def _cmk_cleanup_hostname(value):
    """
    Lazily import the Checkmk helper to avoid circular imports while still
    exposing the cleanup function to Jinja templates.
    """
    from application.plugins.checkmk.helpers import cmk_cleanup_hostname as _cleanup

    return _cleanup(value)


def _cmk_password(name):
    """
    Resolve the name of a global Secret Store entry to its Checkmk ident
    (``cmdbsyncer_<id>``) so rules can reference a stored secret instead of an
    inlined one. Lazily imported to avoid circular imports.
    """
    from application.plugins.checkmk.rule_passwords import password_ident

    return password_ident(name)


def _cmk_site_address(name):
    """
    Server Address of the Checkmk site ``name`` from Site Management.
    Enabled entries come first. A name on several servers is ambiguous:
    that gives an empty string and an error in the log, like an unknown
    name. Lazily imported to avoid circular imports.
    """
    from application.plugins.checkmk.models import CheckmkSite

    if not name or isinstance(name, jinja2.Undefined):
        return ''
    sites = CheckmkSite.objects(name=str(name).strip()).only('server_address', 'enabled')
    addresses = {site.server_address for site in sites if site.enabled} \
        or {site.server_address for site in sites}
    if len(addresses) == 1:
        return addresses.pop()
    if addresses:
        logger.error(f"cmk_site_address({name!r}): site on several servers: "
                     f"{', '.join(sorted(addresses))}")
    else:
        logger.error(f"cmk_site_address({name!r}): no such site in Site Management")
    return ''


@jinja2.pass_context
def _secret(context, key):
    """
    Checkmk password-store ident of Secret Store entry ``key``: the entry
    bound to the host the template renders for, else the global entry of
    that name. The host comes from the context handed to the render, not
    from template variables, so a template cannot reach another host's
    secret by redefining HOSTNAME.
    """
    from application.models.secret import resolve_secret

    entry = resolve_secret(context.parent.get('HOSTNAME'), key)
    if entry is None:
        logger.error(f"secret({key!r}): no Secret Store entry for this host or global")
        return f"cmdbsyncer_missing_{key}"
    return entry.checkmk_ident()


@jinja2.pass_context
def _secret_value(context, key):
    """
    Plaintext of Secret Store entry ``key``, resolved like ``secret``.
    Inside a web or API request it is masked unless the acting user may
    reveal that entry, so a preview or debug page never leaks it.
    """
    from application.models.secret import resolve_secret
    from application.helpers.secret_access import acting_user, can_reveal

    entry = resolve_secret(context.parent.get('HOSTNAME'), key)
    if entry is None:
        logger.error(f"secret_value({key!r}): no Secret Store entry for this host or global")
        return ''
    user = acting_user()
    if user is not None and not can_reveal(user, entry):
        return '******'
    return entry.get_password()


@jinja2.pass_context
def _snmp_credentials(context, key):
    """
    The SNMP Credentials of Secret Store entry ``key`` as Checkmk keeps them
    in a Setup Rule value (ruleset snmp_communities), resolved like
    ``secret``. Masked like ``secret_value`` inside a web or API request.
    """
    from application.models.secret import resolve_secret
    from application.helpers.secret_access import acting_user, can_reveal
    from application.plugins.checkmk.snmp_credentials import (
        RENDERED_SECRETS, SECRET_FIELDS, rule_value,
    )

    entry = resolve_secret(context.parent.get('HOSTNAME'), key)
    value = entry.get_snmp_credentials() if entry else None
    if value is None:
        logger.error(f"snmp_credentials({key!r}): no Secret Store entry of kind "
                     "SNMP Credentials for this host or global")
        return ''
    user = acting_user()
    if user is not None and not can_reveal(user, entry):
        value = {name: '******' if name in SECRET_FIELDS else item
                 for name, item in value.items()}
    else:
        # Masked in the export log
        RENDERED_SECRETS.update(value[name] for name in SECRET_FIELDS if value.get(name))
    return repr(rule_value(value))


def _lookup(table, key, column=None, default=''):
    """
    The value a lookup table (Modules > Lookup Tables) has for ``key``.
    Lazily imported to avoid circular imports.
    """
    from application.helpers.lookup_table import lookup

    return lookup(table, key, column=column, default=default)


def _lookup_rows(table):
    """
    Every row of a lookup table as a list of dicts, to loop over.
    Lazily imported to avoid circular imports.
    """
    from application.helpers.lookup_table import lookup_rows

    return lookup_rows(table)


def syncer_eval(string, default=None):
    """
    Evals given object
    """
    if isinstance(string, str):
        try:
            return ast.literal_eval(string)
        except ValueError:
            return default
    else:
        return string

def syncer_defined(string, default=""):
    """
    Makes String Object True or False
    """
    if isinstance(string, bool):
        return string
    if string.lower() in ["false", "none"]:
        return default
    if not string:
        return default
    return string

def get_ip_network(ip_string):
    """
    Converts 192.178.2.55/255.255.255.0 to 192.178.2.0/24
    """
    if not ip_string:
        return ''
    net = ipaddress.ip_network(ip_string.strip(), strict=False)
    net_part = ip_string.split('/')[1]
    return f"{net.network_address}/{net_part}"

def get_ip_interface(ip_string):
    """
    Converts 192.178.2.55/255.255.255.0 to 192.178.2.55/24
    """
    if not ip_string:
        return ''
    net = ipaddress.ip_interface(ip_string.strip())
    return net

def _string_to_list(input_list):
    """
    The entries a string holds: a Python list literal, or comma separated.
    """
    # fix malformated inputs:
    if input_list.endswith(','):
        input_list = input_list[:-1]
    try:
        # Try a string witch looks like a list
        parsed = ast.literal_eval(input_list.replace('\n',''))
    except (ValueError, SyntaxError):
        return [x.strip() for x in input_list.split(',') if x ]
    if isinstance(parsed, (list, tuple)):
        return list(parsed)
    # A literal that is not a list at all: a single quoted entry
    # ('"web",' — what a {% for %} loop writing quoted entries produces
    # for a one element list) or a number. Handing that back unchanged
    # made the caller iterate a string letter by letter.
    return [parsed]


def get_list(input_list):
    """
    Convert a List which is a
    string to real object

    A missing attribute is a list of nothing: Jinja hands an undefined
    variable in here, and returning it unchanged made the caller fail
    on the next operation — a template that merely names an attribute
    not every host carries would take the whole rule down with it.
    """
    if input_list is None or isinstance(input_list, jinja2.Undefined):
        return []
    if isinstance(input_list, list):
        return input_list
    if isinstance(input_list, tuple):
        return list(input_list)
    if isinstance(input_list, str):
        return _string_to_list(input_list)
    return input_list


def merge_list_of_dicts(input_list):
    """
    Merge a list of dicts to single dict
    """
    if isinstance(input_list, str):
        try:
            input_list = ast.literal_eval(input_list.replace('\n',''))
        except ValueError:
            return {}
    if not input_list:
        return {}
    dict_obj = {k: v for d in input_list for k, v in d.items() if v}
    return dict_obj

_ACCOUNT_MACRO = re.compile(r'\{\{\s*ACCOUNT:[^}]+\}\}')
_ACCOUNT_VALUE_NAME = 'syncer_account_value_'


def replace_account_variables(value):
    """
    Swap each resolvable {{ACCOUNT:...}} macro for a Jinja variable.

    The account values come back as a dict for the render context. They
    must not become part of the template source: a password holding
    `{{`, `{%` or `{#` would be parsed as Jinja and come out mangled or
    empty. A macro whose account cannot be resolved stays as it is.
    """
    values = {}

    def _replace(match):
        try:
            resolved = get_account_variable(match.group(0))
        except ValueError:
            return match.group(0)
        name = f'{_ACCOUNT_VALUE_NAME}{len(values)}'
        values[name] = resolved
        return '{{ ' + name + ' }}'

    return _ACCOUNT_MACRO.sub(_replace, value), values


# Filters have to be registered on both envs — an overlay copies the
# filter map at creation time, it does not keep following the parent.
for _env in (JINJA_ENV, _STRICT_ENV):
    _env.filters['hash'] = syncer_hash


# Keeps the ``datetime.datetime.now()`` spelling of the module without handing
# out the module: up to Python 3.11 its ``sys`` attribute leads out of the
# sandbox, to ``os`` and with that to running commands.
_DATETIME = SimpleNamespace(
    date=datetime.date,
    datetime=datetime.datetime,
    time=datetime.time,
    timedelta=datetime.timedelta,
    timezone=datetime.timezone,
    tzinfo=datetime.tzinfo,
    MINYEAR=datetime.MINYEAR,
    MAXYEAR=datetime.MAXYEAR,
    UTC=datetime.timezone.utc,
)

_GLOBALS = {
    'get_list': get_list,
    'hash_value': syncer_hash,
    'merge_list_of_dicts': merge_list_of_dicts,
    'cmk_cleanup_tag_id': _cmk_cleanup_tag_id,
    'cmk_cleanup_hostname': _cmk_cleanup_hostname,
    'cmk_password': _cmk_password,
    'cmk_site_address': _cmk_site_address,
    'secret': _secret,
    'secret_value': _secret_value,
    'snmp_credentials': _snmp_credentials,
    'lookup': _lookup,
    'lookup_rows': _lookup_rows,
    'get_ip_network': get_ip_network,
    'get_ip4_interface': get_ip_interface,
    'get_ip_interface': get_ip_interface,
    'eval': syncer_eval,
    'defined': syncer_defined,
    'datetime': _DATETIME,
}


# The three sequences that make a string a Jinja template. Everything
# else renders to itself, so it never has to reach the compiler at all.
_JINJA_MARKERS = ('{{', '{%', '{#')


def is_template(source):
    """
    True when the string holds Jinja at all.

    Most values handed to ``render_jinja`` are plain literals — a fixed
    comment, a folder path, an already rendered value passed through a
    second time. Rendering those still cost a context build and a render
    call per host, which is the bulk of what a big export spends in Jinja.
    """
    # Every marker starts with a brace, so one scan settles the common case.
    if '{' not in source:
        return False
    return any(marker in source for marker in _JINJA_MARKERS)


def global_names():
    """Names every rendered template knows without them being passed in."""
    return set(JINJA_ENV.globals) | set(_GLOBALS)


def _compile_template(source, strict):
    """
    Compile and cache a template. Sync runs reuse the same handful of
    rule templates across every host, so caching keeps the expensive
    parse+compile step off the hot path.
    """
    key = (strict, source)
    cached = _TEMPLATE_CACHE.get(key)
    if cached is not None:
        return cached
    env = _STRICT_ENV if strict else JINJA_ENV
    tpl = env.from_string(source)
    tpl.globals.update(_GLOBALS)
    # from_string hands back a ChainMap over the environment globals, and
    # every single render copies that mapping into the new context. A
    # ChainMap copies an order of magnitude slower than a plain dict, and
    # the contents never change after this point.
    tpl.globals = dict(tpl.globals)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


# Use StrictUndefined on the strict env so undefined variables surface
# as `UndefinedError` the same way the old overlay did.
_STRICT_ENV.undefined = StrictUndefined


# {{ACCOUNT:name:field}} macros are resolved before Jinja ever compiles;
# their bare colons are not valid Jinja, so they get neutralised before a
# syntax check looks at a template.
_ACCOUNT_MACRO_RE = re.compile(r'\{\{\s*ACCOUNT:[^}]+\}\}')


def check_jinja_syntax(value):
    """
    Compile a template without rendering it and report a syntax error.

    A template that does not compile renders to an empty string in every
    mode, so whatever it was meant to fill is silently lost at export
    time. Checking it while the value is being saved (or before a run
    starts) turns that into a visible error.

    Returns the error message, or None when the value compiles or holds
    no template at all.
    """
    if not isinstance(value, str) or not value:
        return None
    if '{{' not in value and '{%' not in value:
        return None
    try:
        JINJA_ENV.from_string(_ACCOUNT_MACRO_RE.sub('x', value))
    except jinja2.exceptions.TemplateSyntaxError as exc:
        return exc.message
    return None


def render_jinja(value, mode="ignore", replace_newlines=True, _ctx=None, **kwargs):
    """
    Render given string

    mode:
    - ignore: Just ingnore missing Variables
    - raise: Raise Error if missing Variables
    - nullify: Nullify string in nase of missing Variables

    ``_ctx`` is the same context the keyword arguments carry, handed over
    as one dict. Spelling a host's attributes out as keywords copies the
    whole set on the way in, and the per-host exports pay that several
    times for every rule, so their hot loops pass the dict they already
    hold. The name is underscored because every other keyword of this
    function is a host attribute — one that happens to be called ``_ctx``
    would be read as the context.
    """
    context = kwargs if _ctx is None else _ctx
    # Process ACCOUNT variables anywhere in the string. Whitespace after
    # `{{`, around the colons and before `}}` is tolerated so the natural
    # Jinja spelling `{{ ACCOUNT:name:field }}` resolves like the compact
    # `{{ACCOUNT:name:field}}`.
    if isinstance(value, str) and 'ACCOUNT:' in value:
        value, account_values = replace_account_variables(value)
        if account_values:
            context = {**context, **account_values}

    if replace_newlines and isinstance(value, str):
        value = value.replace('\n', '')

    source = str(value)
    if not is_template(source):
        # Nothing to render: a literal is its own result. Jinja would
        # return the same string after a compile, a context build and a
        # render call.
        return source.strip()
    strict = mode in ("raise", "nullify")
    try:
        value_tpl = _compile_template(source, strict)
    except jinja2.exceptions.TemplateSyntaxError as exc:
        # A malformed template — e.g. an {{ACCOUNT:...}} macro whose
        # account no longer exists, so it survived substitution and reaches
        # Jinja with its literal colons — must not 500 the caller (debug
        # page, inventory export). Only explicit 'raise' mode propagates.
        if mode == 'raise':
            raise
        logger.debug(f"Jinja Exception: Syntax error in {value!r}: {exc}")
        return ""

    # The context is handed over as one mapping instead of as keyword
    # arguments: Jinja turns it back into a dict either way, and the
    # keyword detour copies the host's whole attribute set a second time
    # on every render.
    if mode == 'nullify':
        try:
            final = value_tpl.render(context)
        except (jinja2.exceptions.UndefinedError, TypeError):
            logger.debug(f"JINJA Exception: String {value} full nullifyed")
            return ""
        except SyntaxError as exc:
            logger.debug(f"Jinja Exception: Syntax error: {exc}")
            return ""
    else:
        final = value_tpl.render(context)
    return final.strip()
