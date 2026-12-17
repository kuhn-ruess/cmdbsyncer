#!/usr/bin/env python3
"""
Handle Rule Matching
"""
# pylint: disable=too-many-return-statements,too-many-locals,too-many-branches
# pylint: disable=too-many-instance-attributes
import ast
import re
from collections import namedtuple
from copy import deepcopy
from rich.console import Console
from rich.table import Table
from rich import box

from application import logger, app
from application.modules.rule.match import match, AGE_CONDITIONS
from application.helpers.syncer_jinja import render_jinja
from application.modules.rule.list_source import (
    is_list_rule,
    parse_rule_list,
    row_context,
    row_name,
)

# One row of a list rule, ready for the export (see Rule.list_rows):
# ``rule`` and ``row_idx`` say where it comes from, ``name`` is the object
# it stands for (see list_source.row_name, may be None), ``attributes``
# has the shape of Plugin.get_attributes ({'all': ..., 'filtered': ...})
# and ``outcomes`` is what the rule's outcomes render to for this row.
ListRow = namedtuple('ListRow', ['rule', 'row_idx', 'name', 'attributes', 'outcomes'])

# Module-level constants to avoid per-call dict/string allocation in the
# rule-engine hot path.
_RULE_DESCRIPTIONS = {
    'any': "ANY can match",
    'all': "ALL must match",
    'anyway': "ALWAYS match",
}

# The two attributes that age on their own: every import stamps them
# without the host data changing, while every other value a rule reads
# only moves together with the host — and that already drops the host
# cache. A rule rendering one of them into its outcome therefore answers
# differently tomorrow.
TIMESTAMP_ATTRIBUTES = ('syncer_last_seen', 'syncer_last_sync')


def rules_depend_on_time(prepared_rules):
    """
    Can any of these rules change its answer while the host document
    stands still?

    Two ways to write such a rule, and both count:

    - one of the age conditions (Older Than / Newer Than), which holds a
      timestamp against the clock;
    - a value rendered from syncer_last_seen / syncer_last_sync, which is
      how the same thing was written before those conditions existed.

    Nobody touches the host when the answer changes, so there is no event
    left to invalidate a cached outcome on — the rule set is kept out of
    the outcome cache instead (see get_outcomes).
    """
    for rule in prepared_rules:
        for condition in rule['conditions']:
            for match_key in ('value_match', 'tag_match', 'hostname_match'):
                if condition.get(match_key) in AGE_CONDITIONS:
                    return True
    # Cheap enough for the once-per-rule-set call this is: the timestamps
    # can sit in an outcome, in a condition value, or inside a Jinja
    # expression in either of them.
    rules_text = str(prepared_rules)
    return any(attribute in rules_text for attribute in TIMESTAMP_ATTRIBUTES)


def format_condition(condition):
    """
    Compact one-line rendering of a FullCondition dict for debug output,
    so the deciding condition of a rule match/miss is readable in a table.
    """
    if not condition:
        return ''
    if condition.get('match_type') == 'tag':
        tag_negate = ' negated' if condition.get('tag_match_negate') else ''
        value_negate = ' negated' if condition.get('value_match_negate') else ''
        return (f"tag {condition.get('tag_match')}{tag_negate} "
                f"'{condition.get('tag')}', "
                f"value {condition.get('value_match')}{value_negate} "
                f"'{condition.get('value', '')}'")
    hostname_negate = ' negated' if condition.get('hostname_match_negate') else ''
    return (f"hostname {condition.get('hostname_match')}{hostname_negate} "
            f"'{condition.get('hostname', '')}'")


_MISSING = object()


def debug_copy(data):
    """
    Detached copy of outcome data for the debug page. The engines keep
    mutating the very lists/dicts a rule put into the outcome, so the
    debug view has to hold a snapshot. Falls back to the original for
    the rare value that cannot be copied — debug output is never worth
    an exception.
    """
    try:
        return deepcopy(data)
    except Exception:  # pylint: disable=broad-exception-caught
        return data


def outcome_delta(before, after):
    """
    What a single rule contributed to the accumulated outcomes.

    Rule engines fold every matching rule into one shared outcome
    object, so the only way to show a per-rule outcome on the debug
    page is to diff the accumulated result before and after the rule
    ran. Engine defaults (a key set to an empty placeholder) are not a
    contribution and are left out.
    """
    if isinstance(before, dict) and isinstance(after, dict):
        delta = {}
        for key, value in after.items():
            old = before.get(key, _MISSING)
            if old is not _MISSING and old == value:
                continue
            if not value and old is _MISSING:
                continue
            # A list the rule appended to: only the new entries are its own
            if (isinstance(old, list) and isinstance(value, list)
                    and value[:len(old)] == old):
                value = value[len(old):]
            delta[key] = value
        return debug_copy(delta)
    if isinstance(before, list) and isinstance(after, list):
        return debug_copy(after[len(before):])
    return debug_copy(after)

class Rule():
    """
    Base Rule Class
    """
    debug = False
    debug_lines = []
    debug_outcomes = {}
    rules = []
    name = ""
    attributes = {}
    hostname = False
    db_host = False
    cache_name = False
    first_matching_tag = None # Is this set here, it can be accessed in Ninja currently for rewrites
    first_matching_value = None
    # (attributes dict, its names state, spellings), see _attribute_spellings
    _spellings_cache = None


    def __init__(self):
        """
        Init
        """
        # Reset Debug Lines in Order for each child
        # of this class having a new log
        self.debug_lines = []
        # Total outcome of the last debug run (see debug_result)
        self.debug_outcomes = {}
        # Why a list rule created no rows in the last list_rows run.
        self.list_errors = []
        # Cached (id(self.rules), [rule objs], [rule.to_mongo() docs],
        # works-with-a-timestamp flag).
        # Invalidated automatically when self.rules is reassigned.
        self._rule_docs_cache = None
        # Default cache key derived from the concrete rule-engine class.
        # Computed once — get_outcomes is otherwise on the hot path.
        self._default_cache_key = self.__class__.__qualname__.replace('.', '')


    @staticmethod
    def replace(input_raw, exceptions=None, regex=None):
        """
        Replace all given inputs
        """
        if regex:
            result = re.sub(regex, '', input_raw.strip())
            return result
        if not exceptions:
            exceptions = []
        input_str = str(input_raw)
        for needle, replacer in app.config['REPLACERS']:
            if needle in exceptions:
                continue
            input_str = input_str.replace(needle, replacer)
        return input_str.strip()

    def _remember_first_match(self, tag, value):
        """Keep what the first matching condition of the rule matched."""
        if self.first_matching_tag is None:
            self.first_matching_tag = tag
            self.first_matching_value = value

    def first_match_variables(self):
        """Template variables of the first match of the rule."""
        return {
            'FIRST_MATCHING_TAG': self.first_matching_tag,
            'FIRST_MATCHING_VALUE': self.first_matching_value,
            # Misspelled name of old, existing rules may use it
            'FIST_MATCHING_VALUE': self.first_matching_value,
        }

    def _attribute_spellings(self):
        """
        The real attribute names per lowercased name, in dict order, so the
        `equal` tag match needs no scan of the attributes. Values are not
        kept, they are always read from self.attributes.

        self.attributes is replaced per host and rules add to it during a
        run, and the same dict is also changed from outside (see
        Plugin._compute_attributes). So this is rebuilt when the dict is
        another one or its names moved: a new name always goes to the end
        of a dict, which the count and the last name show without a scan.
        Names swapped behind that are covered by check_rules, which drops
        the map before every run and after every add_outcomes.
        """
        attributes = self.attributes
        names_state = (len(attributes), next(reversed(attributes), None))
        cached = self._spellings_cache
        if (cached is not None and cached[0] is attributes
                and cached[1] == names_state):
            return cached[2]
        spellings = {}
        for tag in attributes:
            spellings.setdefault(str(tag).lower(), []).append(tag)
        self._spellings_cache = (attributes, names_state, spellings)
        return spellings

    def _tags_equal_to(self, needed_tag):
        """
        Attribute names the `equal` tag match accepts, the exact spelling
        first: it ignores the case, like every other string condition.
        """
        if needed_tag in self.attributes:
            yield needed_tag
        for tag in self._attribute_spellings().get(needed_tag.lower(), ()):
            if tag != needed_tag:
                yield tag

    def _check_attribute_match(self, condition):
        """
        Check if on of the given attributes match the rule
        """
        needed_tag = condition['tag']
        tag_match = condition['tag_match']
        tag_match_negate = condition['tag_match_negate']

        needed_value = condition['value']
        value_match = condition['value_match']
        value_match_negate = condition['value_match_negate']


        # Skip the Jinja render pipeline when the value is plainly literal —
        # that is the common case (concrete strings / numbers from the rule
        # form) and render_jinja is non-trivially hot when called for every
        # condition * every host.
        if (not isinstance(needed_value, str)
                or '{{' in needed_value
                or '{%' in needed_value):
            needed_value = render_jinja(needed_value, **self.attributes)

        if tag_match == 'ignore' and tag_match_negate:
            # This Case Checks that Tag NOT Exists
            if needed_tag not in self.attributes.keys():
                return True
            return False

        # Fast path: `equal` tag match with a concrete target only runs the
        # value match on the attributes of that name, not the full match on
        # every attribute. Skipped when the target is a custom_fields
        # expression because that branch rewrites tag/value mid-iteration
        # below.
        if (tag_match == 'equal' and not tag_match_negate
                and 'custom_fields' not in needed_tag):
            for tag in self._tags_equal_to(needed_tag):
                value = self.attributes[tag]
                if match(value, needed_value, value_match, value_match_negate):
                    if app.config['ADVANCED_RULE_DEBUG']:
                        logger.debug('--> HIT (fast tag lookup)')
                    self._remember_first_match(tag, value)
                    return True
            return False

        # Wee need to find out if tag AND tag value match
        for tag, value in self.attributes.items():
            # Handle special dict key custom_fields
            # @Todo Find out where this is used and add it to the documentation
            # the clue is Idoit.
            if "custom_fields" == tag and isinstance(value, dict):
                for name, content in value.items():
                    if f'custom_fields["{name}"]' == needed_tag:
                        # User writting custom_fields["name"]
                        tag = f'custom_fields["{name}"]'
                        value = content
                    elif f"custom_fields['{name}']" == needed_tag:
                        # User writting custom_fields['name']
                        tag = f"custom_fields['{name}']"
                        value = content

            # Check if Tag matchs
            if app.config['ADVANCED_RULE_DEBUG']:
                logger.debug(
                    "Check Tag: %s vs needed: %s for %s, Negate: %s",
                    tag,
                    needed_tag,
                    tag_match,
                    tag_match_negate,
                )
            # If the Tag with the Name matches, we cann check if the value is allright
            if match(tag, needed_tag, tag_match, tag_match_negate):
                if app.config['ADVANCED_RULE_DEBUG']:
                    logger.debug('--> HIT')
                    logger.debug(
                        "Check Attr Value: %r vs needed: %r for %s, Negate: %s",
                        value,
                        needed_value,
                        value_match,
                        value_match_negate,
                    )
                # Tag had Match, now see if Value Matches too
                if match(value, needed_value, value_match, value_match_negate):
                    if app.config['ADVANCED_RULE_DEBUG']:
                        logger.debug('--> HIT')
                    self._remember_first_match(tag, value)
                    return True
        return False

    @staticmethod
    def _check_hostname_match(condition, hostname):
        """
        Check if Condition Matchs to Hostname
        """
        needed = condition['hostname']
        host_match = condition['hostname_match'].lower()
        negate = condition['hostname_match_negate']

        if host_match == 'regex':
            # Lowercasing a pattern changes its meaning (\D becomes \d),
            # so the regex ignores the case instead.
            needed = f'(?i){needed}'
        else:
            needed = needed.lower()

        if match(hostname.lower(), needed, host_match, negate):
            return True
        return False


    def handle_match(self, condition, hostname):
        """
        Check if a Host or Attribute Condition has a match
        """
        if condition['match_type'] == 'tag':
            return self._check_attribute_match(condition)
        return self._check_hostname_match(condition, hostname)

    def _iter_rule_docs(self):
        """
        Materialise `rule.to_mongo()` once per rules QuerySet and cache
        the result in hot-path-friendly shapes. `self.rules` is typically
        a mongoengine QuerySet that is evaluated repeatedly — one
        `.to_mongo()` per rule per host — even though the rules themselves
        don't change across the run. Cache is invalidated when the
        identity of `self.rules` changes.

        Returns two parallel lists:
        - rule objects (kept for .name access during debug)
        - prepared rule dicts with plain-dict conditions and outcomes so
          the hot loop does cheap dict access instead of SON lookups.

        Whether any of those rules works with a timestamp is answered here
        too (see depends_on_time), because this is the one place that
        already pays for materialising the rule set.
        """
        current_key = id(self.rules)
        cache = self._rule_docs_cache
        if cache is not None and cache[0] == current_key:
            return cache[1], cache[2]
        objs = list(self.rules)
        prepared = []
        for rule_obj in objs:
            doc = rule_obj.to_mongo()
            prepared.append({
                'condition_typ': doc.get('condition_typ'),
                'conditions': [dict(c) for c in doc.get('conditions', [])],
                'outcomes': [dict(o) for o in doc.get('outcomes', [])],
                'last_match': doc.get('last_match', False),
                'name': doc.get('name', ''),
                '_id': doc.get('_id'),
                # Optional Project the rule belongs to (None for rule types
                # without the field) — consumers use it to route the rule by
                # the project's account lists instead of the folder scope.
                'project': doc.get('project'),
                # A rule rendered from its pasted list never applies to a
                # host, see list_rows.
                'list': is_list_rule(rule_obj),
            })
        self._rule_docs_cache = (current_key, objs, prepared,
                                 rules_depend_on_time(prepared))
        return objs, prepared

    def depends_on_time(self):
        """
        Does any rule of this engine work with a timestamp?

        The answer decides whether this engine's outcomes are cached at
        all. It is computed once per rule set, so an installation whose
        rules never mention a time pays a single scan per run and keeps
        its cache exactly as it was.
        """
        self._iter_rule_docs()
        return self._rule_docs_cache[3]

    def rule_hit(self, rule, hostname):
        """
        Do the conditions of one prepared rule (see _iter_rule_docs) match
        the host whose attributes the engine holds?

        Returns (hit, match_reasons, no_match_reason). With debug on, the
        reasons name the conditions that made the rule hit (the matching
        one of an 'any' rule, all of an 'all' rule) or the one that failed
        (the first of an 'all' rule, the last checked of an 'any' rule).
        """
        # Reset per rule, so the hit of a prior rule or host can't leak
        # into this rule's FIRST_MATCHING_TAG/VALUE (the engine instance
        # is reused, and anyway-condition rules never call handle_match).
        self.first_matching_tag = None
        self.first_matching_value = None
        condition_typ = rule['condition_typ']
        conditions = rule['conditions']
        if condition_typ == 'anyway':
            return True, [], None
        if condition_typ == 'any':
            no_match_reason = None
            for condition in conditions:
                if self.handle_match(condition, hostname):
                    return True, [dict(condition)] if self.debug else [], None
                if self.debug:
                    no_match_reason = dict(condition)
            return False, [], no_match_reason
        if condition_typ == 'all':
            for condition in conditions:
                if not self.handle_match(condition, hostname):
                    return False, [], dict(condition) if self.debug else None
            return True, [dict(c) for c in conditions] if self.debug else [], None
        return False, [], None

    # pylint: disable=too-many-branches,too-many-statements
    def check_rules(self, hostname):
        """
        Handle Rule Match logic
        """
        debug_advanced = app.config['ADVANCED_RULE_DEBUG']
        if self.debug:
            title = f"Debug '{self.name}' Rules for {hostname}"

            table = Table(title=title, box=box.ASCII_DOUBLE_HEAD,\
                        header_style="bold blue", title_style="yellow", \
                        title_justify="left", width=130)
            table.add_column("Hit")
            table.add_column("Description")
            table.add_column("Rule Name")
            table.add_column("Rule ID")
            table.add_column("Last Match")
            table.add_column("Deciding Condition")

        outcomes = {}
        self._spellings_cache = None
        rule_objs, prepared_rules = self._iter_rule_docs()
        for rule_obj, rule in zip(rule_objs, prepared_rules):
            if debug_advanced:
                logger.debug('##########################')
                logger.debug('Check Rule: %s', rule_obj.name)
                logger.debug('##########################')
            if rule['list']:
                continue
            debug_data = None
            condition_typ = rule['condition_typ']
            rule_hit, match_reasons, no_match_reason = self.rule_hit(rule, hostname)


            if self.debug:
                debug_data = {
                    "group": self.name,
                    "hit": rule_hit,
                    'no_match_reason': no_match_reason,
                    'match_reasons': match_reasons,
                    "condition_type": _RULE_DESCRIPTIONS[condition_typ],
                    "name": rule['name'],
                    "id": str(rule['_id']),
                    "last_match": str(rule['last_match']),
                }
                self.debug_lines.append(debug_data)
                # Show WHY the rule hit or missed: on a hit every condition
                # that matched (all of them for 'all' rules, the matching one
                # for 'any' rules), on a miss the first failing condition of
                # an 'all' rule or the last checked one of an 'any' rule.
                if rule_hit:
                    deciding = " AND ".join(
                        format_condition(c) for c in match_reasons)
                    if deciding:
                        deciding = f"matched: {deciding}"
                else:
                    deciding = format_condition(no_match_reason)
                    if deciding:
                        deciding = f"failed: {deciding}"
                table.add_row(str(rule_hit), _RULE_DESCRIPTIONS[condition_typ],\
                              rule['name'][:30], str(rule['_id']), str(rule['last_match']),
                              deciding)
            if rule_hit:
                # outcomes were pre-converted to plain dicts in
                # _iter_rule_docs so we don't rebuild them per host.
                before = debug_copy(outcomes) if self.debug else None
                outcomes = self.add_outcomes(rule, rule['outcomes'], outcomes)
                self._spellings_cache = None
                if self.debug and debug_data is not None:
                    debug_data['outcome'] = outcome_delta(before, outcomes)
                # If rule has matched, and option is set, we are done
                if rule['last_match']:
                    break
        if self.debug:
            self.debug_outcomes = debug_copy(outcomes)
            console = Console()
            console.print(table)
            print()
        return outcomes

    def list_rows(self, context=None):
        """
        The rows of this engine's list rules, one ``ListRow`` each, with
        the rule's outcomes rendered for the row instead of for a host.

        The row's columns (see list_source.row_context) and ``context``
        (values every row of the export knows, e.g. the account) are the
        attributes of a row; ``HOSTNAME`` is the row's name. Every row is
        on its own, as one host would be: other rules do not add to it. A
        rule whose list cannot be read creates no row at all, the reason is
        collected in ``list_errors``.
        """
        self.list_errors = []
        rule_objs, prepared_rules = self._iter_rule_docs()
        for rule_obj, rule in zip(rule_objs, prepared_rules):
            if not rule['list']:
                continue
            parsed = parse_rule_list(rule_obj)
            if parsed.errors:
                self.list_errors.append(
                    f"List rule '{rule['name']}' skipped, its list is not "
                    f"valid: {'; '.join(parsed.errors)}")
                continue
            for row_idx, row in enumerate(parsed.rows):
                name = row_name(row)
                attributes = {**(context or {}), **row_context(row, row_idx),
                              'HOSTNAME': name}
                self.attributes = attributes
                self.hostname = name
                self.db_host = None
                self.first_matching_tag = None
                self.first_matching_value = None
                outcomes = self.add_outcomes(rule, rule['outcomes'], {})
                yield ListRow(rule['name'], row_idx, name,
                              {'all': attributes, 'filtered': dict(row)},
                              outcomes)

    def debug_result(self):
        """
        Debug payload for the GUI: the per rule match lines plus the
        total outcome all matching rules of this engine produced
        together.
        """
        return {
            'rules': self.debug_lines,
            'outcomes': self.debug_outcomes,
        }

    def handle_fields(self, _field_name, field_value):
        """
        Default, overwrite if needed
        Rewrites Attributes if needed in get_multilist_outcomes mode
        """
        return field_value

    # pylint: disable=too-many-locals,too-many-nested-blocks,too-many-branches
    def get_multilist_outcomes(self, rule_outcomes, ignore_field):
        """
        Central Function which helps 
        with list based outcomes to prevent the need of to many rules
        """
        outcome_selection = []

        defaults_for_list = {}
        defaults_by_id = {}
        #hostname = self.db_host.hostname

        ignore_list = []
        skip_rule = False

        for outcome in rule_outcomes:
            action_param = outcome['param']
            action = outcome['action']
            if outcome['list_variable_name']:
                varname = outcome['list_variable_name']

                if input_list := self.attributes.get(varname):
                    if isinstance(input_list, str):
                        input_list = ast.literal_eval(input_list.replace('\n',''))
                    for idx, data in enumerate(input_list):
                        defaults_by_id.setdefault(idx, {})

                        if isinstance(action_param, list):
                            new_list = []
                            for entry in action_param:
                                new_value  = render_jinja(entry, mode="nullify",
                                                         LIST_VAR=data,
                                                         **self.attributes)
                                if new_value:
                                    new_list.append(new_value)
                            new_value = new_list
                        else:
                            new_value  = render_jinja(action_param, mode="nullify",
                                                     LIST_VAR=data,
                                                     **self.attributes)

                        new_value = new_value.strip()
                        if new_value.startswith('[') and new_value.endswith(']'):
                            new_value = ast.literal_eval(new_value.replace('\n',''))
                            # Remove empty entries
                            new_value = [x for x in new_value if x]

                        new_value = self.handle_fields(action, new_value)

                        if new_value == 'SKIP_RULE':
                            defaults_by_id[idx] = False
                        elif (new_value != 'SKIP_FIELD'
                              and defaults_by_id[idx] is not False):
                            defaults_by_id[idx][action] = new_value
                        #else:
                        #    defaults_by_id[idx][action] = False
            else:
                new_value  = render_jinja(action_param, mode="nullify", **self.attributes)
                new_value = new_value.strip()
                new_value = self.handle_fields(action, new_value)
                if new_value == 'SKIP_RULE':
                    skip_rule = True
                elif new_value != 'SKIP_FIELD':
                    defaults_for_list[action] = new_value
                #else:
                #    defaults_for_list[action] = False

            if action == ignore_field:
                ignore_list += [x.strip() for x in new_value.split(',')]
                continue


        if skip_rule:
            # A field shared by all entries asked for it, so none is left
            return outcome_selection, ignore_list

        if defaults_by_id:
            for collection_data in defaults_by_id.values():
                if collection_data is False:
                    continue
                collection_data.update(defaults_for_list)
                outcome_selection.append(collection_data)
        else:
            outcome_selection.append(defaults_for_list)

        return outcome_selection, ignore_list


    def add_outcomes(self, rule, rule_outcomes, outcomes):
        """
        Please implement
        """
        raise NotImplementedError

    def check_rule_match(self, db_host):
        """
        Handle Return of outcomes.
        This Function in needed in case a plugin needs to overwrite
        content in the class. In this case the plugin like checkmk rule overwrite this function
        """
        return self.check_rules(db_host.hostname)


    def get_outcomes(self, db_host, attributes, persist_cache=True,
                     use_cache=True):
        """
        Handle Return of outcomes.

        ``use_cache=False`` bypasses the per-host outcome cache entirely
        (neither read nor written). Debug evaluations need this: they run
        with a different rule set than the exports (e.g. all Setup Rules
        instead of the account's project scope) and must not poison the
        export's cache slot — nor return a stale cached result instead of
        producing debug lines.

        A rule set working with a timestamp bypasses it as well, for the
        same reason and permanently: its answer changes with the clock, so
        a stored one is only valid for the day it was computed.
        """
        cache = self.cache_name or self._default_cache_key
        if use_cache and self.depends_on_time():
            # Not read and not written from here on. The cache is keyed per
            # rule set, not per rule, so one rule asking for the sighting
            # date takes this engine's whole outcome out of the cache —
            # which is the point: the outcome is the accumulated answer of
            # all of them and cannot be half cached.
            use_cache = False
            if cache in db_host.cache:
                # A slot from the days before the rule set asked for a
                # timestamp. Nothing would ever read it again — until the
                # timestamp leaves the rule set, and then it would serve an
                # answer from months ago.
                del db_host.cache[cache]
                if persist_cache:
                    db_host.save()
                else:
                    setattr(db_host, '_cache_dirty', True)
        if use_cache and cache in db_host.cache:
            logger.debug("Using Rule Cache for %s", db_host.hostname)
            return db_host.cache[cache]

        self.attributes = attributes
        self.hostname = db_host.hostname
        self.db_host = db_host
        rules = self.check_rule_match(db_host)
        if use_cache:
            db_host.cache[cache] = rules
            if persist_cache:
                db_host.save()
            else:
                setattr(db_host, '_cache_dirty', True)
        return rules
