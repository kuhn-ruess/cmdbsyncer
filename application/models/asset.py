"""
Assets: purchased software, licenses, contracts and hardware, assigned
to hosts. They live in a collection of their own, so neither the rule
engine nor an export or a host list ever sees them.
"""
# pylint: disable=too-few-public-methods
from mongoengine import PULL

from application import db
from application.models.host import Host

ASSET_TYPES = (
    ('license', 'License'),
    ('software', 'Software'),
    ('contract', 'Contract'),
    ('hardware', 'Hardware'),
)


class AssetField(db.EmbeddedDocument):
    """A free key/value field of an asset"""
    name = db.StringField(max_length=255)
    value = db.StringField()


class Asset(db.Document):
    """
    One asset. ``hosts`` are the hosts it is assigned to; with ``seats``
    they give the usage of a license. ``match`` names the software the
    compare looks for in the inventory of the hosts: package names,
    comma separated, ``*`` as wildcard. ``match_sources`` limits the
    compare to some inventory sources, empty means all.
    """
    name = db.StringField(required=True, unique=True, max_length=255)
    asset_type = db.StringField(choices=ASSET_TYPES, default='license')
    vendor = db.StringField(max_length=255)
    product = db.StringField(max_length=255)
    version = db.StringField(max_length=120)
    seats = db.IntField(min_value=0)
    order_number = db.StringField(max_length=255)
    purchase_date = db.DateField()
    cost = db.StringField(max_length=120)
    expires = db.DateField()
    owner = db.StringField(max_length=255)
    secret_key = db.StringField(max_length=255)
    notes = db.StringField()
    custom_fields = db.ListField(field=db.EmbeddedDocumentField(document_type='AssetField'))

    match = db.StringField()
    match_sources = db.ListField(field=db.StringField())

    hosts = db.ListField(field=db.ReferenceField(document_type=Host, reverse_delete_rule=PULL))

    meta = {
        'strict': False,
        'indexes': ['hosts'],
    }

    def __str__(self):
        return self.name
