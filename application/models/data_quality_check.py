"""
Data Quality Check
"""
# pylint: disable=too-few-public-methods
from application import db

SCOPES = (
    ('hosts', "Hosts"),
    ('objects', "Objects"),
    ('all', "Hosts and Objects"),
)

KINDS = (
    ('count', "Number of hosts"),
    ('entries', "Sum of the entries of an attribute"),
)

STATES = (
    ('ok', "OK"),
    ('failed', "Failed"),
    ('error', "Error"),
)


class DataQualityCheck(db.Document):
    """
    A number the Syncer data has to stay within before an export runs.

    The hosts are selected with the syntax of the host search. ``count``
    counts them, ``entries`` adds up the entries of ``attribute`` on them
    (a list, or a string holding a JSON list, counts each entry). The
    ``last_*`` fields hold the result of the last gate run;
    ``last_good_value`` is the base of ``max_change_percent``.
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    enabled = db.BooleanField(default=True)

    search = db.StringField()
    scope = db.StringField(choices=SCOPES, default='hosts')
    include_archived = db.BooleanField(default=False)
    kind = db.StringField(choices=KINDS, default='count')
    attribute = db.StringField()

    minimum = db.IntField()
    maximum = db.IntField()
    max_change_percent = db.FloatField(min_value=0)

    last_value = db.IntField()
    last_good_value = db.IntField()
    last_state = db.StringField(choices=STATES)
    last_message = db.StringField()
    last_run = db.DateTimeField()

    meta = {
        'strict': False,
    }
