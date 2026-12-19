"""
ServiceNow Export Rule Models
"""
# pylint: disable=too-few-public-methods
from application import db
from application.modules.rule.models import (
    ListSourceMixin, RewriteRuleFields, list_source_fields,
    condition_fields, outcome_fields, rule_state_fields,
)

#   .-- Rewrite Attribute
class ServiceNowRewriteAttributeRule(RewriteRuleFields, db.Document):
    """
    Rule to rewrite existing Attributes before the ServiceNow export
    """

    meta = {
        'strict': False
    }
#.
#   .-- Export Rules (Custom Attributes)
servicenow_outcome_types = [
  ('snow_class', "CI class (table) of the object, e.g. cmdb_ci_ip_switch"),
  ('snow_field', "Field(s): field:value, or a dict like {'field': 'value'}"),
  ('snow_correlation_id', "correlation_id of a created CI (default: prefix, account, hostname)"),
  ('snow_identifier_fields', "Override identifier fields (comma separated)"),
  ('ignore_host', "Ignore host(s)"),
]

class ServiceNowOutcome(db.EmbeddedDocument):
    """
    ServiceNow Export Outcome
    """

    action = db.StringField(choices=servicenow_outcome_types)
    param = db.StringField()
    meta = {
        'strict': False,
    }

class ServiceNowCustomAttributes(ListSourceMixin, db.Document):
    """
    Define rule based ServiceNow CI fields
    """

    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_servicenow_outcome = outcome_fields('ServiceNowOutcome')

    last_match, enabled, sort_field = rule_state_fields()
    meta = {
        'strict': False
    }
#.
