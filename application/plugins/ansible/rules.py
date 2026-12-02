#!/usr/bin/env python3
"""
Ansible Rules
"""
from application.modules.rule.rule import Rule
from application.helpers.syncer_jinja import render_jinja

class AnsibleVariableRule(Rule):
    """
    Add custom Variables for Ansible
    """

    name = "Ansible -> Custom Variables"

    def add_outcomes(self, _rule, rule_outcomes, outcomes):
        """
        Filter if Attributes match to a rule
        """
        for outcome in rule_outcomes:
            attr_value = outcome['attribute_value']
            new_value  = render_jinja(attr_value, mode="nullify", **self.attributes).strip()
            outcomes[outcome['attribute_name']] = new_value
        return outcomes


class InventoryHostSelection(Rule):
    """
    The conditions of an Inventory Project: which hosts are in its
    inventory. A project without conditions takes every host.
    """

    name = "Ansible -> Inventory Hosts"

    def __init__(self, project=None):
        super().__init__()
        selects_all = not project or not project.conditions \
            or project.condition_typ not in ('all', 'any')
        self.rules = [] if selects_all else [project]

    def add_outcomes(self, _rule, _rule_outcomes, outcomes):
        """The project's conditions match"""
        outcomes['in_inventory'] = True
        return outcomes

    def selects(self, hostname, attributes):
        """Is the host with these attributes in the inventory?"""
        if not self.rules:
            return True
        self.attributes = attributes
        self.hostname = hostname
        return bool(self.check_rules(hostname).get('in_inventory'))
