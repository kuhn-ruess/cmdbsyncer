"""
Turn Global Custom Attribute rules into CMDB templates.

Every rule setting the chosen attribute can become a template that
carries the attributes the operator enters and the conditions of the
rule. The template then goes to every host the conditions match (see
application.models.host_templates), and the rule is disabled so the
attribute does not come twice.
"""
from datetime import datetime

from application.helpers.mongo_keys import validate_mongo_key
from application.models.account import CMDB_SOURCE_ACCOUNT_ID, CMDB_SOURCE_ACCOUNT_NAME
from application.models.host import Host
from application.models.host_templates import (condition_attributes, conditions_match,
                                               sync_condition_template)
from application.modules.custom_attributes.models import CustomAttributeRule
from application.modules.rule.list_source import is_list_rule


def _enabled_rules():
    """The enabled rules that apply per host, in the order they run."""
    return [rule for rule in CustomAttributeRule.objects(enabled=True).order_by('sort_field')
            if not is_list_rule(rule)]


def attribute_names():
    """The attributes the enabled rules set, sorted."""
    return sorted({outcome.attribute_name for rule in _enabled_rules()
                   for outcome in rule.outcomes or [] if outcome.attribute_name},
                  key=str.lower)


def _default_name(value):
    """The template name to suggest: the value, unless it is Jinja."""
    value = (value or '').strip()
    return '' if '{{' in value or '{%' in value else value


def _host_counts(rules):
    """
    The number of hosts the conditions of each rule match, and the number
    of hosts more than one of the rules matches.
    """
    prepared = [(rule.condition_typ,
                 [dict(condition.to_mongo()) for condition in rule.conditions or []])
                for rule in rules]
    counts = [0] * len(rules)
    overlap = 0
    hosts = Host.objects(object_type__ne='template', deleted_at__exists=False) \
        .only('hostname', 'labels', 'inventory', 'source_account_name')
    for host in hosts:
        attributes = condition_attributes(host)
        hits = [index for index, (typ, conditions) in enumerate(prepared)
                if conditions_match(typ, conditions, host.hostname, attributes)]
        for index in hits:
            counts[index] += 1
        if len(hits) > 1:
            overlap += 1
    return counts, overlap


def candidates(attribute):
    """
    The rules setting ``attribute``, each with what the form needs and the
    number of hosts its conditions match. ``overlap`` counts the hosts
    matched by more than one of these rules: as templates they would
    carry several of them.
    """
    rules = [rule for rule in _enabled_rules()
             if any(outcome.attribute_name == attribute for outcome in rule.outcomes or [])]
    counts, overlap = _host_counts(rules)
    rows = []
    for rule, count in zip(rules, counts):
        value = next(outcome.attribute_value for outcome in rule.outcomes
                     if outcome.attribute_name == attribute)
        rows.append({
            'rule': rule,
            'value': value,
            'hosts': count,
            'name': _default_name(value),
            'attributes': '\n'.join(f"{outcome.attribute_name}: {outcome.attribute_value}"
                                    for outcome in rule.outcomes
                                    if outcome.attribute_name),
        })
    return rows, overlap


def parse_attributes(text):
    """
    ``name: value`` per line into a dict. Raises ValueError on a line
    without a colon or with a name the database does not take.
    """
    attributes = {}
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        if ':' not in line:
            raise ValueError(f"'{line.strip()}' is not name: value")
        name, value = line.split(':', 1)
        name = name.strip()
        validate_mongo_key(name, 'Attribute')
        attributes[name] = value.strip()
    return attributes


def create_templates(entries):
    """
    Create one template per entry and disable its rule. ``entries`` are
    (rule, template name, attributes text) tuples. Everything is checked
    before anything is written; raises ValueError with all problems.
    Returns (template name, hosts given the template) per entry.
    """
    problems = []
    planned = []
    names = set()
    for rule, name, text in entries:
        name = (name or '').strip()
        if not name:
            problems.append(f"{rule.name}: no template name")
            continue
        if name in names or Host.objects(hostname=name).first():
            problems.append(f"{rule.name}: '{name}' exists already")
            continue
        names.add(name)
        try:
            attributes = parse_attributes(text)
        except ValueError as error:
            problems.append(f"{rule.name}: {error}")
            continue
        planned.append((rule, name, attributes))
    if problems:
        raise ValueError('; '.join(problems))

    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.views.host import _rebuild_cmdb_fields
    result = []
    for rule, name, attributes in planned:
        now = datetime.utcnow()
        template = Host(hostname=name, is_object=True, object_type='template',
                        labels=attributes, no_autodelete=True,
                        source_account_id=CMDB_SOURCE_ACCOUNT_ID,
                        source_account_name=CMDB_SOURCE_ACCOUNT_NAME,
                        last_import_sync=now, last_import_seen=now,
                        cmdb_condition_typ=rule.condition_typ,
                        cmdb_conditions=list(rule.conditions or []))
        template.set_inventory_attributes(CMDB_SOURCE_ACCOUNT_NAME)
        _rebuild_cmdb_fields(template)
        template.save()
        added, _removed = sync_condition_template(template)
        rule.enabled = False
        rule.save()
        result.append((name, added))
    return result
