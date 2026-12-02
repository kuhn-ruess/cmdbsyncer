"""
Flask-Admin view registration for the Ansible plugin.
"""
# pylint: disable=too-few-public-methods
from application import logger
from application.views.module_overview import register_module_menu
from .models import (
    ensure_default_project,
    AnsibleCustomVariablesRule,
    AnsibleFilterRule,
    AnsiblePlaybookFireRule,
    AnsibleProject,
    AnsibleRewriteAttributesRule,
    AnsibleRunStats,
)
from .views import (
    AnsibleCustomVariablesView,
    AnsibleFilterRuleView,
    AnsiblePlaybookFireRuleView,
    AnsiblePlaybookRunView,
    AnsibleProjectView,
    AnsibleRewriteRuleView,
    AnsibleRunStatsView,
)


def bootstrap_default_project():
    """
    Create the auto-managed Default project and adopt legacy rules that
    still carry no project.

    Runs when the web layer is registered, not on import: a plain
    ``import application`` — every CLI call — must not open a database
    connection, and one that does blocks for the whole server-selection
    timeout when the database is down. Safety-netted, because a transient
    connection blip must not stop the plugin from registering its views.
    """
    try:
        ensure_default_project()
    except Exception as error:  # pylint: disable=broad-except
        logger.warning("Could not ensure Ansible Default project: %s", error)


def register_admin_views(admin):
    """
    Register Flask-Admin views for the Ansible plugin.

    Menu layout follows the workflow: the Inventory Projects hub first, then the two
    run actions, then all four rule types grouped under one 'Rules'
    sub-category (so no single rule type floats at the top level next to
    the actions).

      Ansible
        ├─ Inventory Projects (hub — rules grouped per project)
        ├─ Run Playbook
        ├─ Run History
        └─ Rules
             ├─ Host Attributes (filter rules)
             ├─ Rewrite Attributes
             ├─ Variables
             └─ Automatic Runs (playbook fire rules)
    """
    admin.add_sub_category(name="Ansible", parent_name="Modules")
    register_module_menu(admin, "Ansible")

    admin.add_view(
        AnsibleProjectView(
            AnsibleProject,
            name="Inventory Projects",
            category="Ansible",
            menu_icon_type='fa',
            menu_icon_value='fa-folder',
        )
    )
    admin.add_view(
        AnsiblePlaybookRunView(
            name="Run Playbook",
            endpoint='ansibleplaybookrun',
            category="Ansible",
            menu_icon_type='fa',
            menu_icon_value='fa-play',
        )
    )
    admin.add_view(
        AnsibleRunStatsView(
            AnsibleRunStats,
            name="Run History",
            endpoint='ansiblerunstats',
            category="Ansible",
            menu_icon_type='fa',
            menu_icon_value='fa-history',
        )
    )

    admin.add_sub_category(name="Rules", parent_name="Ansible")
    admin.add_view(
        AnsibleFilterRuleView(
            AnsibleFilterRule,
            name="Host Attributes",
            category="Rules",
            menu_icon_type='fa',
            menu_icon_value='fa-filter',
        )
    )
    admin.add_view(
        AnsibleRewriteRuleView(
            AnsibleRewriteAttributesRule,
            name="Rewrite Attributes",
            category="Rules",
            menu_icon_type='fa',
            menu_icon_value='fa-exchange',
        )
    )
    admin.add_view(
        AnsibleCustomVariablesView(
            AnsibleCustomVariablesRule,
            name="Variables",
            category="Rules",
            menu_icon_type='fa',
            menu_icon_value='fa-tags',
        )
    )
    admin.add_view(
        AnsiblePlaybookFireRuleView(
            AnsiblePlaybookFireRule,
            name="Automatic Runs",
            category="Rules",
            menu_icon_type='fa',
            menu_icon_value='fa-bolt',
        )
    )

    bootstrap_default_project()
