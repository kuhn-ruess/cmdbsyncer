"""
SNMP credentials from the Secret Store for the Checkmk attribute snmp_community

Checkmk takes them only in plain text, and Checkmk 3.0 no longer returns the
community and the pass phrases. Whether Checkmk has the current secrets is
therefore decided by a hash of what the export last sent, kept per account:
the same hash is not sent again, a new hash overwrites the value in Checkmk.
"""
import hashlib
import json

from application import logger

ATTRIBUTE = 'snmp_community'
# Folder option that names a Secret Store entry instead of a value
FOLDER_OPTION = 'snmp_credentials'
# Cache group of the hashes sent, see CheckmkObjectCache
STATE_GROUP = 'snmp_credentials'
# What the export log shows instead of the value
MASK = '******'
# The parts Checkmk 3.0 no longer returns (as SNMP_SECRET_FIELDS in the model)
SECRET_FIELDS = ('community', 'auth_password', 'privacy_password')


def resolve(name, hostname=None):
    """
    The snmp_community value of Secret Store entry ``name``: the entry of
    the host, else the global one. None, logged, when there is no such
    SNMP entry.
    """
    # pylint: disable-next=import-outside-toplevel
    from application.models.secret import resolve_secret
    entry = resolve_secret(hostname, name) if name else None
    value = entry.get_snmp_credentials() if entry and entry.enabled else None
    if value is None:
        logger.error("SNMP credentials %r: no enabled Secret Store entry of kind "
                     "SNMP Credentials%s", name, f" for {hostname}" if hostname else "")
    return value


# REST names of the protocols -> the names Checkmk keeps in a rule value
# (AUTH_PROT_MAP / PRIV_PROT_MAP in cmk/gui/fields/attributes.py)
RULE_AUTH_PROTOCOLS = {
    'MD5-96': 'md5', 'SHA-1-96': 'sha', 'SHA-2-224': 'SHA-224',
    'SHA-2-256': 'SHA-256', 'SHA-2-384': 'SHA-384', 'SHA-2-512': 'SHA-512',
}
RULE_PRIVACY_PROTOCOLS = {
    'CBC-DES': 'DES', 'AES-128': 'AES', '3DES-EDE': '3DES-EDE',
    'AES-192': 'AES-192', 'AES-256': 'AES-256',
    'AES-192-Blumenthal': 'AES-192-Blumenthal',
    'AES-256-Blumenthal': 'AES-256-Blumenthal', 'AES-256-C': 'AES-256-C',
}


def rule_value(value):
    """
    An snmp_community value as Checkmk keeps it in a Setup Rule value
    (ruleset snmp_communities): the community, or a tuple for SNMPv3.
    """
    kind = value['type']
    if kind == 'v1_v2_community':
        return value['community']
    if kind == 'v3_no_auth_no_privacy':
        return ('noAuthNoPriv', value['security_name'])
    auth = (RULE_AUTH_PROTOCOLS[value['auth_protocol']], value['security_name'],
            value['auth_password'])
    if kind == 'v3_auth_no_privacy':
        return ('authNoPriv', *auth)
    return ('authPriv', *auth, RULE_PRIVACY_PROTOCOLS[value['privacy_protocol']],
            value['privacy_password'])


# Secrets snmp_credentials() put into a rule value in this process, so the
# export log can mask them (see hide)
RENDERED_SECRETS = set()


def hide(text):
    """``text`` with every secret rendered into a rule value masked."""
    text = str(text)
    for secret in sorted(RENDERED_SECRETS, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return text


def text_hash(text):
    """Hash of a value as text, e.g. a rule value."""
    return hashlib.sha256(str(text).encode()).hexdigest()


def value_hash(value):
    """Hash of an snmp_community value, secrets included."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def public_part(value):
    """The value without its secrets, what every Checkmk version returns."""
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key not in SECRET_FIELDS}


def masked(attributes):
    """``attributes`` for a log or the console, the SNMP secrets masked."""
    value = attributes.get(ATTRIBUTE) if isinstance(attributes, dict) else None
    if not isinstance(value, dict):
        return attributes
    shown = {key: (MASK if key in SECRET_FIELDS else item)
             for key, item in value.items()}
    return {**attributes, ATTRIBUTE: shown}


class SentState:
    """
    The hashes of the SNMP credentials an account last sent, per host and
    folder. Loaded once per export, written once at its end.
    """

    def __init__(self, account_ref):
        self.account_ref = account_ref
        self.entry = None
        self.hashes = {}
        self.pending = {}
        if not account_ref:
            return
        # pylint: disable-next=import-outside-toplevel
        from application.plugins.checkmk.models import CheckmkObjectCache
        self.entry = CheckmkObjectCache.objects(
            cache_group=STATE_GROUP, account=account_ref).first()
        # Pairs: host names and folder paths are no valid Mongo keys
        for kind, name, sent in (self.entry.content.get('sent', []) if self.entry else []):
            self.hashes[(kind, name)] = sent

    def unchanged(self, kind, name, wanted, current):
        """
        True when Checkmk already has ``wanted``: the parts without secret
        match and the hash of the last send is the one of ``wanted``.
        """
        if not isinstance(current, dict) or public_part(current) != public_part(wanted):
            return False
        return self.sent(kind, name) == value_hash(wanted)

    def sending(self, kind, name, value):
        """Note a value as sent, kept only once the write worked."""
        self.note(kind, name, value_hash(value))

    def note(self, kind, name, sent_hash):
        """Note the hash of something sent, see ``save``."""
        self.pending[(kind, name)] = sent_hash

    def sent(self, kind, name):
        """The hash last sent for ``name``, None when unknown."""
        return self.pending.get((kind, name), self.hashes.get((kind, name)))

    def save(self, failed=()):
        """Keep the hashes of what was sent, except for the failed names."""
        changed = False
        for (kind, name), sent in self.pending.items():
            if name in failed or self.hashes.get((kind, name)) == sent:
                continue
            self.hashes[(kind, name)] = sent
            changed = True
        self.pending = {}
        if not changed or not self.account_ref:
            return
        if self.entry is None:
            # pylint: disable-next=import-outside-toplevel
            from application.plugins.checkmk.models import CheckmkObjectCache
            self.entry = CheckmkObjectCache(cache_group=STATE_GROUP,
                                            account=self.account_ref)
        self.entry.content = {'sent': [[kind, name, sent] for (kind, name), sent
                                       in sorted(self.hashes.items())]}
        self.entry.save()
