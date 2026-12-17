"""
Checkmk Rules
"""
# Mongoengine Document classes are data carriers; they don't need
# additional public methods to satisfy pylint.
# pylint: disable=too-few-public-methods,too-many-lines
from cryptography.fernet import Fernet
from mongoengine import DENY
from mongoengine.errors import DoesNotExist, ValidationError
from application import db, app
from application.modules.rule.models import (
    ListSourceMixin, list_source_fields, condition_fields, outcome_fields, rule_state_fields,
)
from application.models.account import Account
from application.models.secret import Secret
from application.helpers.stale_indexes import register_stale_index
from .editions import edition_for_version



attriubte_sources = [
    ("cmk_inventory",  "HW/SW Inventory"),
    ("cmk_services", "Service Plugin Output"),
    ("cmk_attributes", "Attributes of Host"),
    ("cmk_labels", "Labels of Host"),
    ("cmk_service_labels", "Labels of Service"),
    ("cmk_service_labels_per_service", "Labels per Service"),
]


class CheckmkHostAttribute(db.EmbeddedDocument):
    """
    Common Checkmk Host Attribute
    """
    attribute_name = db.StringField(max_length=100)
    attribute_value = db.StringField(max_length=100)


class CheckmkInventorizeAttributes(db.Document):
    """
    Attributes to be inventorized from Checkmk
    """
    attribute_names = db.StringField(required=True)
    attribute_source = db.StringField(choices=attriubte_sources)


#   .-- Checkmk Attribute Filter
class CheckmkFilterRule(db.Document):
    """
    Filter Attributes
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_filter_outcome = outcome_fields('FilterAction')

    last_match, enabled, sort_field = rule_state_fields()

    meta = {
        'strict': False,
    }

#.
#   .-- Checkmk Actions
# Warning shown for actions that are on their way out.
DEPRECATION_WARNING = "will removed with 4.4"

# Single source of truth for the outcome actions, grouped into categories and
# carrying a short name, a human description and an optional parameter hint.
# The card picker on the rule form (see admin/model/_action_picker.html) renders
# from this; ``action_outcome_types`` and ``DEPRECATED_ACTIONS`` are derived
# from it so there is only one list to maintain.
#   value      - stored on the outcome
#   name       - short label shown on the card and in the outcome summary
#   desc       - one-line explanation of what the action does
#   param      - placeholder/hint for the action's parameter field ('' = none)
#   deprecated - True keeps the action for legacy rules but blocks new use
ACTION_CATALOG = [
    {
        "group": "Folder placement",
        "actions": [
            {"value": "move_folder", "name": "Move to Folder",
             "desc": "Move the host into the folder you specify.",
             "param": "Folder path, e.g. linux/{{os}}"},
            {"value": "tag_as_folder", "name": "Folder by Attribute Name",
             "desc": "Use the attribute name of the given attribute value as folder.",
             "param": "Attribute name"},
            {"value": "create_folder", "name": "Create Empty Folder",
             "desc": "Create an empty folder by attribute without moving the host "
                     "in. Does not work with objects.",
             "param": "Attribute name"},
        ],
    },
    {
        "group": "Pools",
        "actions": [
            {"value": "folder_pool", "name": "Pool Folder",
             "desc": "Use a pool folder (make sure this matches a host only once).",
             "param": ""},
            {"value": "site_pool", "name": "Site Pool",
             "desc": "Spread the host across the sites of a site pool for load "
                     "balancing. Picks the least-loaded site and stays sticky: the "
                     "host keeps its site once assigned.",
             "param": "Site pool name (Jinja allowed)"},
        ],
    },
    {
        "group": "Attributes",
        "actions": [
            {"value": "custom_attribute", "name": "Custom Checkmk Attribute",
             "desc": "Create a custom Checkmk attribute in key:value form.",
             "param": "key:value"},
            {"value": "remove_attr_if_not_set", "name": "Remove Attribute if unset",
             "desc": "Remove the given attributes from the host if not explicitly set.",
             "param": "Attribute name(s)"},
        ],
    },
    {
        "group": "Built-in Attributes",
        "actions": [
            {"value": "set_ip_address_family", "name": "IP Address Family",
             "desc": "Set the host's IP address family — e.g. no-ip for a host "
                     "monitored without an IP.",
             "param": "Pick a value", "attr": "tag_address_family",
             "values": ["ip-v4-only", "ip-v6-only", "ip-v4v6", "no-ip"]},
            {"value": "set_ipaddress", "name": "IPv4 Address",
             "desc": "Set the host's IPv4 address.",
             "param": "e.g. 192.168.10.5 or {{ip}}", "attr": "ipaddress"},
            {"value": "set_ipv6address", "name": "IPv6 Address",
             "desc": "Set the host's IPv6 address.",
             "param": "e.g. 2001:db8::5 or {{ipv6}}", "attr": "ipv6address"},
            {"value": "set_agent", "name": "Checkmk Agent",
             "desc": "Set how the host is monitored — Checkmk agent, API "
                     "integrations, both, or none.",
             "param": "Pick a value", "attr": "tag_agent",
             "values": ["cmk-agent", "all-agents", "special-agents", "no-agent"]},
            {"value": "set_snmp", "name": "SNMP",
             "desc": "Set the host's SNMP monitoring.",
             "param": "Pick a value", "attr": "tag_snmp_ds",
             "values": ["no-snmp", "snmp-v1", "snmp-v2"]},
            {"value": "set_snmp_credentials", "name": "SNMP Credentials",
             "desc": "Set the host's SNMP credentials from a Secret Store entry "
                     "of kind SNMP Credentials: the entry bound to the host, "
                     "else the global entry of that name.",
             "param": "Secret Store entry name (Jinja allowed)"},
            {"value": "set_piggyback", "name": "Piggyback",
             "desc": "Set the host's piggyback behaviour.",
             "param": "Pick a value", "attr": "tag_piggyback",
             "values": ["auto-piggyback", "piggyback", "no-piggyback"]},
            {"value": "set_criticality", "name": "Criticality",
             "desc": "Set the host's criticality (Checkmk default tag group; "
                     "values may differ if customized).",
             "param": "Pick or type a value", "attr": "tag_criticality",
             "values": ["prod", "critical", "test", "offline"]},
            {"value": "set_networking", "name": "Networking Segment",
             "desc": "Set the host's networking segment (Checkmk default tag "
                     "group; values may differ if customized).",
             "param": "Pick or type a value", "attr": "tag_networking",
             "values": ["lan", "wan", "dmz"]},
            {"value": "set_alias", "name": "Alias",
             "desc": "Set the host's alias.",
             "param": "e.g. {{description}}", "attr": "alias"},
            {"value": "set_site", "name": "Monitored on Site",
             "desc": "Set which Checkmk site monitors the host.",
             "param": "Checkmk site id, e.g. cmk", "attr": "site"},
        ],
    },
    {
        "group": "Cluster & Parents",
        "actions": [
            {"value": "create_cluster", "name": "Create Cluster",
             "desc": "Create a cluster. Specify nodes as wildcard (*) and/or "
                     "comma separated.",
             "param": "Node tags, e.g. node-*"},
            {"value": "set_parent", "name": "Set Parents",
             "desc": "Comma separated list of parents.",
             "param": "parent1,parent2"},
        ],
    },
    {
        "group": "Labels",
        "actions": [
            {"value": "prefix_labels", "name": "Prefix Labels",
             "desc": "Prefix all labels with the given string.",
             "param": "Prefix"},
            {"value": "only_update_prefixed_labels", "name": "Update only Prefixed Labels",
             "desc": "Only update labels that carry the given prefix.",
             "param": "Prefix"},
            {"value": "dont_update_prefixed_labels", "name": "Don't update Prefixed Labels",
             "desc": "Do not update labels that carry the given prefix.",
             "param": "Prefix"},
        ],
    },
    {
        "group": "Opt-outs",
        "actions": [
            {"value": "dont_move", "name": "Don't Move",
             "desc": "Don't move the host to another folder after initial creation.",
             "param": ""},
            {"value": "dont_update", "name": "Don't Update",
             "desc": "Don't update host attributes after initial creation.",
             "param": ""},
            {"value": "dont_create", "name": "Don't Create",
             "desc": "Don't create the host if missing, but still update it.",
             "param": ""},
            {"value": "dont_delete", "name": "Don't Delete",
             "desc": "Never delete the host from Checkmk, also when the export "
                     "leaves it out. Works while the host exists in the Syncer.",
             "param": ""},
        ],
    },
    {
        "group": "Deprecated",
        "actions": [
            {"value": "value_as_folder", "name": "Value as Folder",
             "desc": "Use Move to Folder with Jinja instead.",
             "param": "", "deprecated": True},
            {"value": "attribute", "name": "Attribute",
             "desc": "Migrate to a Custom Checkmk Attribute: key:{{yourattribute}}.",
             "param": "", "deprecated": True},
            {"value": "multiple_custom_attribute", "name": "Multiple Custom Attribute",
             "desc": "Just switch to a normal Custom Attribute.",
             "param": "", "deprecated": True},
        ],
    },
]

# Flat (value, label) choices for the model field and the outcome summary.
action_outcome_types = [
    (action["value"], action["name"])
    for group in ACTION_CATALOG for action in group["actions"]
]

# Built-in convenience actions -> the Checkmk host attribute they set. These
# just make common attributes (IP, address family, agent, SNMP) easy to pick
# without knowing the attribute key; at export they populate custom_attributes.
BUILTIN_ATTRIBUTE_ACTIONS = {
    action["value"]: action["attr"]
    for group in ACTION_CATALOG for action in group["actions"]
    if action.get("attr")
}

# The same built-in attributes keyed by their Checkmk attribute, offered as
# suggestions where a form takes a host attribute by name (DCD creation rules).
HOST_ATTRIBUTE_SUGGESTIONS = [
    {"value": action["attr"], "name": action["name"],
     "param": action["param"], "values": action.get("values", [])}
    for group in ACTION_CATALOG for action in group["actions"]
    if action.get("attr")
]

# Actions no longer selectable for new rules. Legacy rules may still carry
# them, but such rules can no longer be saved until the action is migrated.
DEPRECATED_ACTIONS = {
    action["value"]
    for group in ACTION_CATALOG for action in group["actions"]
    if action.get("deprecated")
}

class CheckmkRuleOutcome(db.EmbeddedDocument):
    """
    ## Checkmk Rule Outcome

    Pick an **action** and its **parameter**. Most parameters support Jinja,
    so you can reference host attributes like `{{hostname}}` or `{{os}}`.

    ### Folder Options (Attributes & WATO permissions)

    The `Move to Folder` and `Create Folder` actions accept **folder options**:
    append `|{...}` (a Python dict) to any folder segment to set that folder's
    Checkmk attributes. Every key is a normal Checkmk folder attribute.

    The button **Edit folder attributes** below the value opens an editor with
    one card per folder level, so you do not have to write the dict by hand.

    Examples (parameter of a `Move to Folder` action):

    ```
    linux|{'title': 'Linux Servers'}
    linux/prod|{'tag_criticality': 'prod', 'site': 'remote_1'}
    ```

    #### Contact groups / WATO permissions

    Contact groups are the folder attribute `contactgroups`. Its value is a
    dict; `groups` is the list of contact groups, `use` grants those groups
    permission on the folder:

    ```
    linux/{{customer}}|{'contactgroups': {'groups': ['team_{{customer}}'], 'use': True}}
    ```

    Optional flags inside `contactgroups`: `recurse_use` (also add the groups
    as contacts to hosts in all sub-folders) and `recurse_perms` (also grant
    permission on sub-folders).

    #### Merging across hosts

    When several hosts land in the **same folder** but define **different**
    contact groups, the syncer **unions** their `groups` (duplicates removed)
    so the folder ends up with the contact groups of all its hosts. Scalar
    options like `title` or `site` keep the first host's value. The syncer is
    the source of truth: the merged group list replaces whatever is set on the
    folder in Checkmk.
    """
    action = db.StringField(choices=action_outcome_types)
    action_param = db.StringField()
    meta = {
        'strict': False,
    }

class CheckmkRule(db.Document):
    """
    Checkmk Actions
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_checkmk_outcome = outcome_fields('CheckmkRuleOutcome')

    last_match, enabled, sort_field = rule_state_fields()

    meta = {
        'strict': False,
    }

#.
#   .-- Checkmk Groups
cmk_groups = [
 ('contact_groups', "Contact Groups"),
 ('host_groups', "Host Groups"),
 ('service_groups', "Service Groups"),
]

foreach_types = [
 ('label', "Foreach Attribute"),
 ('value', "Foreach Attribute Value"),
 ('object', "Foreach Object from Account (empty for all)"),
 ('list', "Foreach Value in List for given Attribute"),
 ('lookup', "Foreach Row of a Lookup Table"),
]

class ForeachListMixin:  # pylint: disable=too-few-public-methods
    """
    Moves the single Foreach of a rule saved before the Foreach list
    existed into that list, so such rules and their exports still load.
    The class sets ``foreach_class``, the document of one list entry.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if (self.foreach_type or self.foreach) and not self.foreach_list:
            entry_class = getattr(type(self), 'foreach_class')
            self.foreach_list = [entry_class(foreach_type=self.foreach_type,
                                             foreach=self.foreach)]
        self.foreach_type = None
        self.foreach = None


class CmkGroupForeach(db.EmbeddedDocument):
    """
    One source of a group rule: its type and the names it reads.
    """
    foreach_type = db.StringField(choices=foreach_types)
    foreach = db.StringField(required=False)

    meta = {
        'strict': False,
    }


class CmkGroupOutcome(ForeachListMixin, db.EmbeddedDocument):
    """
    ## Group Managment Options

    ### Group Name
    You have to choose which kind of group you want to create

    ### Foreach
    One or more sources, each with a Foreach Type and the names it reads.
    All of them go through the same rewrites. A group name found twice
    is created once, the first source wins.

    Foreach Type: do you want to iterate over the Attribute Names, or Attribute Values.
    Example: if you have Attributes like: Firewall:service, DNS:service you wan't
    to use "Foreach Attribute". Is you strcture like service:Firewall, you wan't to go by Value.
    "Foreach Row of a Lookup Table" creates one group per row of the table.

    Name of the Attribute or Attribute Value we should search for.
    Use * at the  end of the String, if you wan't to match all Strings beginning with this.
    Several names can be given, separated by comma.
    For a Lookup Table, give the name of the table. The first column is the {{name}},
    every column can be used in the rewrites by its name.

    ### Rewrite (optional)
    You can rewrite the groups Name with Jinja Syntax
    Leave blank if not needed. The RAW Value will be used.
    Else, use {{name}} as Placeholder for the seleted attribute.

    ### Rewrite Title (optional)
    You can rewrite the groups Title with Jinja Syntax
    Leave blank if not needed. Then Title and Name will be same.
    Otherwise use {{name}} as Placeholder for the seleted attribute.
    """
    group_name = db.StringField(choices=cmk_groups)
    foreach_list = db.ListField(field=db.EmbeddedDocumentField(document_type="CmkGroupForeach"))
    # The single Foreach of rules saved before the list existed, moved
    # into foreach_list on load (ForeachListMixin).
    foreach_type = db.StringField(choices=foreach_types)
    foreach = db.StringField(required=False)
    rewrite = db.StringField(default='{{name}}')
    rewrite_title = db.StringField(default='{{name}}')

    foreach_class = CmkGroupForeach

    meta = {
        'strict': False,
    }


class CheckmkGroupRule(db.Document):
    """
    Checkmk Ruleset generation
    """


    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    outcome = db.EmbeddedDocumentField(document_type="CmkGroupOutcome")
    render_checkmk_group_outcome = db.StringField()
    enabled = db.BooleanField()

    meta = {
        'strict': False,
    }
#.
#   .-- Checkmk Rule Mngmt


class RuleMngmtOutcome(db.EmbeddedDocument):
    """
    ### Ruleset
    The needed Value can be found as "Ruleset name" within the
    Checkmk "Rule Properties" part for the needed Rule. You may need to enable
    "Show More" for the block.

    ### Folder
    Full path to the Checkmk Folder where the rule is to be placed.
    Use / for Main Folder. Jinja works here as well, and {{ HOST_FOLDER }}
    is the folder the host lands in by the Export Rules (Move to Folder or
    Pool Folder), so a rule can follow its host. Only for rules rendered per
    host: a rule from a pasted list or a Static Rule has no host.

    ### Folder Index
    Numeric position for the Rule in side the Folder

    ### Comment
    Custom Comment placed with the created rule

    ### Value Template
    The Value Template need to be looked up in Checkmk.
    Create an rule as Example, then click "Export Rule for API"
    Copy the shown string and replace the needed Values with placeholders.
    Available is {{HOSTNAME}} and all other Host Attributes. It's possible to
    use the full Jinja2 Template Syntax.


    ### Condition Label Template
    Defines which label has to match.
    The form asks for key and value per label (+ adds another one) and
    suggests both from the existing labels; stored is key:value, several
    labels comma separated, all of them must match. You can Hardcode
    something or use the same Placeholders like in the Value Templates
    (Jinja2). Service labels work the same way.

    ### Condition Host
    It's possible to define a Host Condition. Placeholder is {{ hostname }}

    ### Create missing Hosts
    Hosts named in the Host Condition which the Syncer does not know yet are
    created as CMDB hosts by the export of the rules, with the CMDB Templates
    given in Templates of created Hosts.

    ### Keep manual Value
    When enabled the Value is only written once, on rule creation. On later
    syncs the Syncer keeps the rule but no longer overwrites its Value, so an
    operator can adjust it in Checkmk. A hint is added to the rule's
    description and comment in Checkmk.

    ### Enforce exact Value
    By default keys which exist only in Checkmk are accepted as defaults of
    the ruleset, so removing a key from the Value Template is not applied.
    Enable this to compare both values exactly, which pushes removed keys
    too. Only enable it when needed: if Checkmk adds defaults to this
    ruleset on save, the rule is rewritten on every run.
    """

    ruleset = db.StringField()
    folder = db.StringField(required=True)
    folder_index = db.IntField(default=0)
    comment = db.StringField()
    keep_value = db.BooleanField(default=False)
    enforce_value = db.BooleanField(default=False)
    loop_over_list = db.BooleanField(default=False)
    list_to_loop = db.StringField()
    value_template = db.StringField(required=True)
    condition_label_template = db.StringField()
    condition_host = db.StringField()
    create_condition_hosts = db.BooleanField(default=False)
    create_host_templates = db.ListField(field=db.StringField())
    condition_service = db.StringField()
    condition_service_label = db.StringField()

    meta = {
        'strict': False,
    }

class CheckmkRuleMngmt(ListSourceMixin, db.Document):
    """
    Manage Checkmk Rules
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes = db.ListField(field=db.EmbeddedDocumentField(document_type="RuleMngmtOutcome"))
    # Denormalised first-outcome ruleset so the admin list can sort and
    # group by it directly (and search hits it via a top-level field).
    # Maintained by `CheckmkMngmtRuleView.on_model_change`.
    primary_ruleset = db.StringField()
    render_cmk_rule_mngmt = db.StringField()
    last_match = db.BooleanField(default=False)
    # Host-independent rule: its outcome templates and conditions never
    # reference host data, so it resolves to the same Checkmk rule(s) for
    # every host. The export renders it exactly once against an empty
    # context (host match conditions are ignored) instead of recomputing
    # it per host and de-duplicating the identical copies.
    static_rule = db.BooleanField(default=False)
    # Evaluated once per CMDB template of the host, each time with only
    # that template's labels, so values of two templates sharing the same
    # keys never mix in one Checkmk rule. See
    # ``CheckmkRuleSync._calculate_template_rules``.
    per_template = db.BooleanField(default=False)
    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()
    # Name of the Project this rule belongs to (or empty for a
    # free/global rule). Referenced by name — not as a ReferenceField — so a
    # project and its rules survive a JSON im-/export between separate syncer
    # instances without ObjectId remapping. Project rules take part in the
    # normal ``export_rules`` run, but only for the accounts the project
    # allows (see ``projects_for_account`` in inits.py).
    project = db.StringField()
    enabled = db.BooleanField()
    meta = {
        'strict': False,
        'indexes': ['primary_ruleset', 'project'],
    }

#.


#.
#   .-- Checkmk Notification Rules

class NotificationRuleOutcome(db.EmbeddedDocument):
    """
    ## Notification Rule Outcome

    Each outcome turns into one Checkmk notification rule per matching
    host (after de-duplication of identical rendered bodies). All
    template fields support Jinja and have access to the host's
    attributes. Empty fields disable the corresponding condition.
    """
    notification_method = db.StringField(default='mail')
    # Parameter list a third-party notification script is called with.
    # Checkmk requires it for a custom plug-in; a built-in plug-in takes
    # its parameters from its own, admin-owned parameter set instead and
    # ignores this field.
    notification_parameters = db.StringField()

    # Loop: build one rule per entry of a list instead of one per host.
    # The current entry is available to every field below as {{name}}.
    multiply_by_list = db.BooleanField(default=False)
    multiply_list = db.StringField()

    # Recipients, same names as the contact_selection slots in Checkmk
    # except the contact groups.
    contact_group_recipients = db.StringField()
    all_contacts_of_the_notified_object = db.BooleanField(default=False)
    all_users = db.BooleanField(default=False)
    all_users_with_an_email_address = db.BooleanField(default=False)
    the_following_users = db.StringField()
    explicit_email_addresses = db.StringField()
    # Restrictions of the recipients: only those who are also members of
    # these contact groups, or whose custom macros match.
    restrict_by_contact_groups = db.StringField()
    restrict_by_custom_macros = db.StringField()

    # Match: groups
    match_contact_groups = db.StringField()
    match_host_groups = db.StringField()
    match_service_groups = db.StringField()

    # Match: event types — choices are enforced by the form widget
    # (see CheckmkNotificationRuleView), kept off the field itself so
    # `models.py` stays free of presentation constants.
    match_host_event_types = db.ListField(field=db.StringField())
    match_service_event_types = db.ListField(field=db.StringField())

    # Match: scope
    match_sites = db.StringField()
    match_folder = db.StringField()
    match_hosts = db.StringField()
    match_exclude_hosts = db.StringField()
    match_services = db.StringField()
    match_exclude_services = db.StringField()
    match_host_labels = db.StringField()
    match_service_labels = db.StringField()
    match_host_tags = db.StringField()
    match_check_types = db.StringField()
    match_plugin_output = db.StringField()
    match_only_during_time_period = db.StringField()
    match_service_levels = db.StringField()
    match_contacts = db.StringField()

    disable_rule = db.BooleanField(default=False)

    meta = {
        'strict': False,
    }


class CheckmkNotificationRule(ListSourceMixin, db.Document):
    """
    Generate Checkmk notification rules from host attributes.
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_cmk_notification_rule = outcome_fields('NotificationRuleOutcome')

    last_match, enabled, sort_field = rule_state_fields()

    meta = {
        'strict': False,
    }

#.
#   .-- Checkmk Tag Managment

class CheckmkTagMngmt(db.Document):
    """
    Manage Checkmk Tags
    """
    documentation = db.StringField()
    group_topic_name = db.StringField()
    group_title = db.StringField()
    group_id = db.StringField()
    group_help = db.StringField()
    group_multiply_by_list = db.BooleanField(default=False)
    group_multiply_list = db.StringField()


    filter_by_account = db.StringField(required=False)

    rewrite_id = db.StringField(default="{{name}}")
    rewrite_title = db.StringField(default="{{name}}")

    enabled = db.BooleanField(default=False)
    meta = {
        'strict': False
    }


#.
#   .-- Folder Pools
class CheckmkFolderPool(db.Document):
    """
    Folder Pool
    """


    documentation = db.StringField()
    name = db.StringField(unique=True, sparse=True)
    folder_name = db.StringField(required=True, unique=True, max_length=255)
    folder_title = db.StringField(max_length=255)
    folder_seats = db.IntField(required=True)
    folder_seats_taken = db.IntField(default=0)

    assigned_site_id = db.StringField(max_length=255)

    enabled = db.BooleanField()


    meta = {
        'strict': False,
    }

    def has_free_seat(self):
        """
        Check if the Pool has a free Seat
        """
        if self.folder_seats_taken < self.folder_seats:
            return True
        return False

    @classmethod
    def free_seat_of_folder(cls, folder):
        """
        A host left ``folder``: give its seat back, if the folder has a pool
        """
        try:
            pool = cls.objects.get(folder_name__iexact=folder)
        except DoesNotExist:
            return
        if pool.folder_seats_taken > 0:
            pool.folder_seats_taken -= 1
            pool.save()
#.
#   .-- Site Pools
class CheckmkSitePoolMember(db.EmbeddedDocument):
    """
    One Checkmk site inside a Site Pool
    """
    site_id = db.StringField(required=True) # Checkmk site id, e.g. berlin_1
    hosts_taken = db.IntField(default=0) # Managed by the engine, read-only in the form

    meta = {
        'strict': False,
    }

class CheckmkSitePool(db.Document):
    """
    Site Pool

    A named group of Checkmk sites hosts are spread across for load balancing.
    Used via the ``site_pool`` rule action. Assignment is least-loaded (the
    site with the fewest hosts wins) and sticky (a host keeps its site until
    the rule stops matching).
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    member_sites = db.ListField(
        field=db.EmbeddedDocumentField(document_type="CheckmkSitePoolMember"))
    enabled = db.BooleanField()

    meta = {
        'strict': False,
    }
#.
#   .-- Rewrite Attributes
analysis_states = [
    ('running', "Running"),
    ('done', "Done"),
    ('failed', "Failed"),
]


class CheckmkRuleAnalysis(db.Document):
    """
    State and result of the last 'analyse_rules' run.

    The analysis walks every host twice, far too long for a web request,
    so the web interface starts it in the background and reads the result
    from here.

    One document per account (empty name = a run without one), replaced
    on every run. A snapshot, not a history — it cannot grow.
    """
    account = db.StringField(default='', unique=True)
    state = db.StringField(choices=analysis_states, default='running')
    error = db.StringField()
    started_at = db.DateTimeField()
    finished_at = db.DateTimeField()
    min_hosts = db.IntField(default=10)
    findings = db.ListField(field=db.DictField())

    meta = {
        'strict': False,
    }


class CheckmkRewriteAttributeRule(db.Document):
    """
    Rewrite all Attributes
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    condition_typ, conditions, render_full_conditions = condition_fields()
    outcomes, render_attribute_rewrite = outcome_fields('AttributeRewriteAction')
    last_match, enabled, sort_field = rule_state_fields()
    meta = {'strict': False}
#.
#   .-- Checkmk Settings

# The edition suffix of the omd version (2.4.0p12.cee, 2.5.0p1.pro).
# Checkmk 2.5 renamed the editions and with them the suffixes.
editions = [
    ('cee', "Checkmk Enterprise Edition (up to 2.4)"),
    ('cre', "Checkmk RAW Edition (up to 2.4)"),
    ('cce', "Checkmk Cloud Edition (up to 2.4)"),
    ('cme', "Checkmk MSP Edition (up to 2.4)"),
    ('pro', "Checkmk Pro (2.5 and later)"),
    ('community', "Checkmk Community (2.5 and later)"),
    ('ultimate', "Checkmk Ultimate (2.5 and later)"),
    ('ultimatemt', "Checkmk Ultimate with Multi-Tenancy (2.5 and later)"),
]
schedule_weekdays = [
    ('mon', 'Monday'),
    ('tue', 'Tuesday'),
    ('wed', 'Wednesday'),
    ('thu', 'Thursday'),
    ('fri', 'Friday'),
    ('sat', 'Saturday'),
    ('sun', 'Sunday'),
]

schedule_hours = [(str(hour), f'{hour:02d}:00') for hour in range(24)]

schedule_statuses = [
    ('success', 'Success'),
    ('failure', 'Failure'),
    ('skipped', 'Skipped'),
]


class CheckmkSettings(db.Document):
    """
    Checkmk Settings
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()
    # Disabled settings take their sites out of the inventory and runs
    enabled = db.BooleanField(default=True)
    server_user = db.StringField()
    # SSH private key for the connection to the servers, Fernet encrypted
    server_ssh_key_crypted = db.StringField()
    # Run Playbook asks for the SSH password of the Server User
    ask_ssh_password = db.BooleanField(default=False)
    cmk_version = db.StringField()
    cmk_edition = db.StringField(choices=editions)
    cmk_version_filename = db.StringField()
    installation_staging_path = db.StringField()
    inital_password = db.StringField()

    subscription_username = db.StringField()
    subscription_password = db.StringField()
    # Proxy for the download of the installation file from checkmk.com
    download_proxy = db.StringField()

    # CheckMK API Credentials for automation
    cmk_user = db.StringField()
    cmk_secret = db.StringField()
    cmk_server_address = db.StringField()
    # Key of the agent bakery, for the sites that bake after their update
    bakery_key_id = db.StringField()
    bakery_passphrase = db.StringField()

    # Called before the update of a site, a VM snapshot for example: the
    # update of that server goes on only after a successful answer. See
    # pre_update_call.yml of the role cmk_server_mngmt.
    pre_update_url = db.StringField()
    pre_update_token = db.StringField()
    pre_update_body = db.StringField()
    pre_update_success_field = db.StringField()
    pre_update_success_value = db.StringField()
    pre_update_timeout = db.IntField(default=600)
    # A failed call is only reported, the update goes on
    pre_update_continue_on_failure = db.BooleanField(default=False)

    webserver_certificate = db.StringField()
    webserver_certificate_private_key = db.StringField()
    webserver_certificate_intermediate = db.StringField()

    # Weekly run on its own weekday and hour, see server_schedule.py
    schedule_weekday = db.StringField(choices=schedule_weekdays)
    schedule_hour = db.StringField(choices=schedule_hours, default='0')
    schedule_update_version = db.BooleanField(default=False)
    schedule_run_playbook = db.BooleanField(default=False)
    # Runs only after a success of these settings, with their version
    schedule_depends_on = db.ReferenceField(document_type='CheckmkSettings')
    schedule_last_run = db.DateTimeField()
    schedule_last_status = db.StringField(choices=schedule_statuses)
    schedule_last_message = db.StringField()
    # The CMK Version the last successful run ended with
    schedule_last_version = db.StringField()
    # Run on the next cron pass, whatever weekday and hour say
    schedule_run_now = db.BooleanField(default=False)

    meta = {
        'strict': False
    }

    def clean(self):
        """The edition follows the version, Checkmk 2.5 renamed them"""
        self.cmk_edition = edition_for_version(self.cmk_edition, self.cmk_version)

    def set_server_ssh_key(self, key):
        """Store the SSH private key encrypted, an empty key removes it"""
        if not key:
            self.server_ssh_key_crypted = None
            return
        fernet = Fernet(app.config['CRYPTOGRAPHY_KEY'])
        self.server_ssh_key_crypted = fernet.encrypt(key.encode()).decode('utf-8')

    def get_server_ssh_key(self):
        """The SSH private key in plain text, None when none is stored"""
        if not self.server_ssh_key_crypted:
            return None
        fernet = Fernet(app.config['CRYPTOGRAPHY_KEY'])
        return fernet.decrypt(self.server_ssh_key_crypted.encode()).decode('utf-8')

    def __str__(self):
        """
        Self representation
        """
        return self.name
#.
#   .-- Checkmk Sites


class AnsibleVariable(db.EmbeddedDocument):
    """
    Ansible Variable
    """
    variable_name = db.StringField(required=True, max_length=160)
    variable_value = db.StringField(required=True, max_length=160)

class CheckmkSite(db.Document):
    """
    Checkmk Site
    """
    # omd knows a site name once per server
    name = db.StringField(required=True, unique_with='server_address')
    documentation = db.StringField()
    server_address = db.StringField(required=True)
    settings_master = db.ReferenceField(document_type="CheckmkSettings", required=True)


    custom_ansible_variables = \
            db.ListField(field=db.EmbeddedDocumentField(document_type="AnsibleVariable"))

    enabled = db.BooleanField()
    # The central site bakes the agents after its update
    bake_agents_after_update = db.BooleanField(default=False)

    meta = {
        'strict': False,
    }

    def clean(self):
        """
        A server has one site per settings: the inventory of a settings
        entry carries one site per server.
        """
        others = CheckmkSite.objects(server_address=self.server_address,
                                     settings_master=self.settings_master)
        if self.pk:
            others = others.filter(pk__ne=self.pk)
        other = others.first()
        if other:
            raise ValidationError(
                f"Server {self.server_address} already has the site {other.name} "
                f"with these settings, use other settings for a second site")


# Superseded by the (name, server_address) unique index.
register_stale_index('checkmk_site', 'name_1')
# Left over from before 2024-10, when a server address was unique; it
# refuses a second site on the same server.
register_stale_index('checkmk_site', 'server_address_1')
#.
#   .-- Checkmk BI Aggregations

class BiAggregationOutcome(db.EmbeddedDocument):
    """
    BI Aggregation
    """
    description = db.StringField()
    rule_template = db.StringField()



class CheckmkBiAggregation(ListSourceMixin, db.Document):
    """
    BI Aggregation
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_cmk_bi_rule = outcome_fields('BiAggregationOutcome')
    last_match = db.BooleanField(default=False)
    enabled = db.BooleanField()
    meta = {
        'strict': False
    }
#.
#   .-- Checkmk Passwords
# The Checkmk password store became the global Secret Store. The model lives
# in application.models.secret and keeps this collection; the old name stays
# importable for the password export, rule import/export and plugins.
CheckmkPassword = Secret
#.
#   .-- Checkmk DCD Rules


class DCDCreationRule(db.EmbeddedDocument):
    """
    DCD Creation Rule
    """
    folder_path = db.StringField(max_length=100)
    host_attributes = \
            db.ListField(field=db.EmbeddedDocumentField(document_type="CheckmkHostAttribute"))
    delete_hosts = db.BooleanField()
    host_filters = db.ListField(field=db.StringField(max_length=100))


class DCDTimerange(db.EmbeddedDocument):
    """
    DCD Timerange
    """
    start_hour = db.IntField()
    start_minute = db.IntField()
    end_hour = db.IntField()
    end_minute = db.IntField()


class DCDRuleOutcome(db.EmbeddedDocument):
    """
    DCD Rule Outcome
    """
    dcd_id = db.StringField(required=True, max_length=100)
    title = db.StringField(required=True, max_length=100)
    comment = db.StringField()
    documentation_url = db.StringField(max_length=100)
    disabled = db.BooleanField(default=False)
    site = db.StringField(required=True, max_length=100)
    connector_type = db.StringField(required=True, default="piggyback", max_length=100)
    restricted_source_hosts = db.ListField(field=db.StringField(max_length=100))
    interval = db.IntField(default=60)
    creation_rules = db.ListField(field=db.EmbeddedDocumentField(document_type="DCDCreationRule"))
    activate_changes_interval = db.IntField(required=True, default=600)
    discover_on_creation = db.BooleanField()
    exclude_time_ranges = db.ListField(field=db.EmbeddedDocumentField(document_type="DCDTimerange"))
    no_deletion_time_after_init = db.IntField(default=6000, required=True)
    max_cache_age = db.IntField(default=3600, required=True)
    validity_period = db.IntField(default=60, required=True)

    meta = {
        'strict': False
    }


class CheckmkDCDRule(ListSourceMixin, db.Document):
    """
    DCD Rule
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_cmk_dcd_rule = outcome_fields('DCDRuleOutcome')
    last_match = db.BooleanField(default=False)

    # Host-independent DCD rule: a DCD connection rarely depends on host data, so
    # a static rule is rendered once (against an empty host context, ignoring the
    # match conditions) instead of once per host and de-duplicated — the same
    # optimisation CheckmkRuleMngmt.static_rule provides for Setup rules.
    static_rule = db.BooleanField(default=False)
    # Per host or from a pasted list, see ``list_source_fields``. A list
    # rule creates its DCD connections once per row.
    rule_source, list_source = list_source_fields()

    # Name of the Project this DCD rule belongs to (or empty).
    # Referenced by name to match CheckmkRuleMngmt.project. A DCD rule assigned
    # to a project follows that project's account filter (limit_by_accounts) on
    # export, just like a Setup rule — it is only exported to the accounts the
    # project allows. A rule without a project stays global.
    project = db.StringField()

    enabled = db.BooleanField()
    sort_field = db.IntField(default=0)

    meta = {
        'strict': False,
        'indexes': ['project'],
    }

#.
#   .-- Checkmk BI Rules

class BiRuleOutcome(db.EmbeddedDocument):
    """
    BI Aggregation
    """
    documentation = db.StringField()
    description = db.StringField()
    rule_template = db.StringField()

    meta = {
        'strict': False
    }


class CheckmkBiRule(ListSourceMixin, db.Document):
    """
    BI Rule
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_cmk_bi_rule = outcome_fields('BiRuleOutcome')
    last_match = db.BooleanField(default=False)
    enabled = db.BooleanField()
    meta = {
        'strict': False
    }

#.
#   .-- Checkmk Downtimes

downtime_repeats = [
   ('', 'From template'),
   ('once', 'Only once'),
   ('day', 'Every day'),
   ('workday', 'Every workday (Mon to Fri)'),
   ('week', 'Every week'),
   ('1.', 'Monthly, 1st of the weekday'),
   ('2.', 'Monthly, 2nd of the weekday'),
   ('3.', 'Monthly, 3rd of the weekday'),
   ('4.', 'Monthly, 4th of the weekday'),
   ('5.', 'Monthly, 5th of the weekday'),
]

days = [
    ('', 'From template'),
    ('today', "Today"),
    ('mon', 'Monday'),
    ('tue', 'Tuesday'),
    ('wed', 'Wednesday'),
    ('thu', 'Thursday'),
    ('fri', 'Friday'),
    ('sat', 'Saturday'),
    ('sun', 'Sunday'),
]


offsets = [
    ('', "Not moved"),
    ('1', "1 day later"),
    ('2', "2 days later"),
    ('3', "3 days later"),
    ('4', "4 days later"),
    ('5', "5 days later"),
    ('6', "6 days later"),
    ('7', "7 days later"),
]


downtime_types = [
    ('', 'Scheduled'),
    ('instant', 'Instant: starts at the export, set once per host'),
]


class DowtimeRuleOutcome(db.EmbeddedDocument):
    """
    Checkmk Downtime
    """
    # Empty (also on rules saved before) is a scheduled downtime
    downtime_type = db.StringField(choices=downtime_types)
    instant_days = db.StringField(max_length=255)
    instant_hours = db.StringField(max_length=255)
    start_day = db.StringField(choices=days)
    start_day_template = db.StringField(max_length=120)
    every = db.StringField(choices=downtime_repeats)
    every_template = db.StringField(max_length=120)
    offset_days = db.StringField(choices=offsets)
    offset_days_template = db.StringField()
    start_time_h = db.StringField(max_length=255, default=0)
    start_time_m = db.StringField(max_length=255, default=0)
    end_time_h = db.StringField(max_length=255, default=0)
    end_time_m = db.StringField(max_length=255, default=0)
    downtime_comment = db.StringField(max_length=120, required=True)
    duration_h =db.StringField(max_length=255)

    meta = {
        'strict': False
    }


class CheckmkDowntimeRule(ListSourceMixin, db.Document):
    """
    Downtime Rule
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_cmk_downtime_rule = outcome_fields('DowtimeRuleOutcome')
    last_match = db.BooleanField(default=False)
    enabled = db.BooleanField()
    meta = {
        'strict': False
    }
#.
#   .-- Checkmk Service Discovery

class CheckmkDiscoveryOutcome(db.EmbeddedDocument):
    """
    What the service discovery of a matching host may change
    """
    add_new_services = db.BooleanField(default=True)
    remove_vanished_services = db.BooleanField(default=False)
    update_host_labels = db.BooleanField(default=True)

    meta = {
        'strict': False
    }


class CheckmkDiscoveryRule(db.Document):
    """
    Service Discovery Rule: the hosts checkmk discover_hosts discovers
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_discovery_outcomes = outcome_fields('CheckmkDiscoveryOutcome')
    last_match, enabled, sort_field = rule_state_fields()
    meta = {
        'strict': False
    }
#.
#   .-- Checkmk Service Labels

class ServiceLabelOutcome(db.EmbeddedDocument):
    """
    One service label to set on the services a pattern matches
    """
    service_pattern = db.StringField(required=True)
    label_name = db.StringField(required=True)
    label_value = db.StringField(required=True)
    folder = db.StringField(default='/')
    # Host the labels go to (Jinja), empty: the host or the list row itself.
    host_name = db.StringField()

    meta = {
        'strict': False
    }


class CheckmkServiceLabelRule(ListSourceMixin, db.Document):
    """
    Service Label Rule
    """
    name = db.StringField(required=True, unique=True)
    documentation = db.StringField()

    # Per host or from a pasted list, see ``list_source_fields``.
    rule_source, list_source = list_source_fields()

    condition_typ, conditions, render_full_conditions = condition_fields()

    outcomes, render_service_labels = outcome_fields('ServiceLabelOutcome')
    last_match, enabled, sort_field = rule_state_fields()
    meta = {
        'strict': False
    }
#.
#   .-- Object Cache

class CheckmkObjectCache(db.Document):
    """
    DB Object Cache
    """

    cache_group = db.StringField()
    account = db.ReferenceField(document_type=Account, reverse_delete_rule=DENY)
    content = db.DictField()

    meta = {
        'strict': False
    }

#.
