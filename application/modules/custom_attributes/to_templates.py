"""
Turn Global Custom Attribute rules into CMDB templates.

Every rule setting the chosen attribute can become a template that
carries the attributes the operator enters and the conditions of the
rule. Rules given the same template name become one template that
matches the conditions of any of them. The template then goes to every
host the conditions match (see application.models.host_templates), and
the rule is disabled so the attribute does not come twice.
"""
from datetime import datetime

from application.helpers.mongo_keys import validate_mongo_key
from application.models.account import CMDB_SOURCE_ACCOUNT_ID, CMDB_SOURCE_ACCOUNT_NAME
from application.models.host import Host, TemplateConditionBlock
from application.models.host_templates import (condition_attributes, conditions_match,
                                               stored_conditions)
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
    prepared = [(rule.condition_typ, stored_conditions(rule.conditions or []))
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


class TemplateProblems(ValueError):
    """
    The entries that cannot become templates. ``problems`` maps the rule
    id to (text, acceptable): an acceptable one goes through when the
    rule id is passed as accepted.
    """

    def __init__(self, problems):
        self.problems = {str(rule.id): (text, acceptable)
                         for rule, text, acceptable in problems}
        super().__init__('; '.join(f"{rule.name}: {text}" for rule, text, _ in problems))


def _format(attributes):
    """Attributes as name: value, comma separated."""
    return ', '.join(f"{key}: {value}" for key, value in attributes.items()) or 'none'


def _plan(entries, accepted):
    """
    Group the entries by template name. Returns {name: (attributes,
    rules, existing template or None)} and the problems found. A rule in
    ``accepted`` joins a template of its name with other attributes, the
    template keeps its own.
    """
    problems = []
    groups = {}
    for rule, name, text in entries:
        name = (name or '').strip()
        if not name:
            problems.append((rule, "no template name", False))
            continue
        try:
            attributes = parse_attributes(text)
        except ValueError as error:
            problems.append((rule, str(error), False))
            continue
        accept = str(rule.id) in accepted
        if name in groups:
            if groups[name][0] != attributes and not accept:
                problems.append((rule, f"'{name}' gets the attributes of "
                                       f"{groups[name][1][0].name}: "
                                       f"{_format(groups[name][0])}", True))
                continue
            groups[name][1].append(rule)
            continue
        existing = Host.objects(hostname=name).first()
        if existing and (existing.object_type != 'template' or existing.deleted_at):
            problems.append((rule, f"'{name}' exists already", False))
            continue
        if existing:
            labels = dict(existing.labels or {})
            if labels != attributes and not accept:
                problems.append((rule, f"Template '{name}' exists with the "
                                       f"attributes {_format(labels)}", True))
                continue
            attributes = labels
        groups[name] = (attributes, [rule], existing)
    return groups, problems


def _blocks(rules):
    """The conditions of the rules as condition blocks of a template."""
    return [TemplateConditionBlock(condition_typ=rule.condition_typ,
                                   conditions=list(rule.conditions or []))
            for rule in rules]


def create_templates(entries, accepted=()):
    """
    Create a template per template name and disable the rules. ``entries``
    are (rule, template name, attributes text) tuples. Rules with the same
    name and attributes become one template with a condition block per
    rule; a template of that name with these attributes gets their
    conditions added. Everything is checked before anything is written;
    raises TemplateProblems with all problems. Rule ids in ``accepted``
    join a template of their name that has other attributes. Returns the
    templates; their hosts are assigned by start_condition_sync.
    """
    groups, problems = _plan(entries, set(accepted))
    if problems:
        raise TemplateProblems(problems)

    # pylint: disable-next=import-outside-toplevel,cyclic-import
    from application.views.host import _rebuild_cmdb_fields
    result = []
    for name, (attributes, rules, template) in groups.items():
        if template:
            template.cmdb_condition_blocks = list(template.cmdb_condition_blocks or []) \
                + _blocks(rules)
        else:
            now = datetime.utcnow()
            template = Host(hostname=name, is_object=True, object_type='template',
                            labels=attributes, no_autodelete=True,
                            source_account_id=CMDB_SOURCE_ACCOUNT_ID,
                            source_account_name=CMDB_SOURCE_ACCOUNT_NAME,
                            last_import_sync=now, last_import_seen=now,
                            cmdb_condition_blocks=_blocks(rules))
            template.set_inventory_attributes(CMDB_SOURCE_ACCOUNT_NAME)
            _rebuild_cmdb_fields(template)
        template.save()
        for rule in rules:
            rule.enabled = False
            rule.save()
        result.append(template)
    return result
