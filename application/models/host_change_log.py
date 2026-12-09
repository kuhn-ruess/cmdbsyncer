"""
Host log written where the host is saved

A host records what it is when it is loaded, and right before it is saved
the differences go into its log: labels, inventory, templates, account,
lifecycle and the other fields below. Every path that saves a host, an
import, the CSV import of the GUI, the form, the API or a plugin, so
writes the log without doing anything for it.

Updates on many hosts at once bypass the save; they add their line with
``log_push()`` in the same update.
"""
import datetime

from application import app

# Fields whose change goes into the log, with the name it shows
_SCALARS = (
    ('hostname', 'Hostname'),
    ('source_account_name', 'Account'),
    ('lifecycle_state', 'Lifecycle'),
    ('folder', 'Folder'),
    ('pool_site', 'Site pool'),
    ('object_type', 'Object type'),
    ('is_object', 'Object'),
    ('no_autodelete', 'Protected from autodelete'),
)
_DICTS = (('labels', 'Label Change'), ('inventory', 'Inventory Change'))

# Written by every import run, they would fill the log with timestamps
_QUIET_INVENTORY = {'syncer_last_seen', 'syncer_last_sync'}

# A value is cut after this many characters in the log
_VALUE_LENGTH = 200


def log_line(entry):
    """A host log entry with the current time in front"""
    date = datetime.datetime.utcnow().strftime(app.config['TIME_STAMP_FORMAT'])
    return f"{date} {entry}"


def log_push(*entries):
    """
    The ``$push`` of ``entries`` into the host log, newest first, for an
    update of many hosts: ``Host.objects(...).update(__raw__=log_push(...))``.
    """
    return {'$push': {'log': {
        '$each': [log_line(entry) for entry in reversed(entries)],
        '$position': 0,
        '$slice': app.config['HOST_LOG_LENGTH'],
    }}}


def _template_ids(document):
    """The ids of the templates of the host, without loading them"""
    ids = []
    for ref in document._data.get('cmdb_templates') or []:  # pylint: disable=protected-access
        ref_id = getattr(ref, 'id', None) or getattr(ref, 'pk', None) or ref
        ids.append(ref_id)
    return ids


def _snapshot(document):
    """What the logged fields of the host hold now"""
    data = document._data  # pylint: disable=protected-access
    snap = {name: data.get(name) for name, _label in _SCALARS}
    for name, _label in _DICTS:
        snap[name] = dict(data.get(name) or {})
    snap['cmdb_templates'] = _template_ids(document)
    snap['deleted_at'] = data.get('deleted_at')
    return snap


def take_snapshot(_sender, document, **_kwargs):
    """
    Wired to ``Host`` post_init and post_save: remember the logged fields
    of a host read from the database, or just written.
    """
    if document.pk is not None:
        document._log_snapshot = _snapshot(document)  # pylint: disable=protected-access


def _short(value):
    text = str(value)
    return text if len(text) <= _VALUE_LENGTH else text[:_VALUE_LENGTH] + '...'


def _dict_change(label, before, after, quiet=()):
    """'Label Change: a to 1,removed b' for the keys that changed"""
    parts = [f"{key} to {_short(value)}" for key, value in after.items()
             if key not in quiet and before.get(key) != value]
    parts += [f"removed {key}" for key in before
              if key not in quiet and key not in after]
    return f"{label}: {','.join(parts)}" if parts else None


def _template_change(before, after):
    """'Templates: +a -b' with the names of the templates"""
    added = [tid for tid in after if tid not in before]
    removed = [tid for tid in before if tid not in after]
    if not added and not removed:
        return None
    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.models.host import Host
    names = dict(Host.objects(id__in=added + removed).scalar('id', 'hostname'))
    parts = [f"+{names.get(tid, tid)}" for tid in added]
    parts += [f"-{names.get(tid, tid)}" for tid in removed]
    return f"Templates: {' '.join(parts)}"


def changes(document):
    """
    The log entries for what changed since the host was loaded or saved.
    A new host gets one entry for its creation and its labels.
    """
    now = _snapshot(document)
    before = getattr(document, '_log_snapshot', None)
    if before is None:
        account = now['source_account_name']
        entries = [f"Created ({'object' if now['is_object'] else 'host'}"
                   f"{', account ' + account if account else ''})"]
        before = {name: None for name, _label in _SCALARS}
        before.update({name: {} for name, _label in _DICTS})
        before.update({'cmdb_templates': [], 'deleted_at': None})
        quiet_scalars = {name for name, _label in _SCALARS}
    else:
        entries = []
        quiet_scalars = set()
    # Archive and restore write their own entry with the reason
    if before['deleted_at'] != now['deleted_at']:
        quiet_scalars.add('lifecycle_state')
    for name, label in _SCALARS:
        if name not in quiet_scalars and before[name] != now[name]:
            entries.append(f"{label}: {before[name]} -> {now[name]}")
    for name, label in _DICTS:
        quiet = _QUIET_INVENTORY if name == 'inventory' else ()
        entries.append(_dict_change(label, before[name], now[name], quiet))
    entries.append(_template_change(before['cmdb_templates'], now['cmdb_templates']))
    return [entry for entry in entries if entry]


def log_changes(_sender, document, **_kwargs):
    """
    Wired to ``Host`` pre_save: write what changed into the host log, with
    the user who changed it when the GUI or the API names one.
    """
    user = getattr(document, '_label_change_user', None)
    for entry in changes(document):
        document.add_log(f"{entry} (by {user})" if user else entry)
