#!/usr/bin/env python3
"""
ServiceNow Import and Export
"""
import click

from application import app, log
from application.helpers.cron import register_cronjob, register_import
from application.helpers.plugins import register_cli_group
from application.helpers.task_status import task_failed
from application.modules.debug import (
    ColorCodes as CC, attribute_table, apply_debug_rules, clear_host_debug_cache,
)
from application.modules.rule.rewrite import Rewrite

from .syncer import SyncServiceNow
from .export import ServiceNowExport
from .models import ServiceNowCustomAttributes, ServiceNowRewriteAttributeRule
from .rules import ServiceNowVariableRule


_cli_servicenow = register_cli_group(app, 'service_now', 'servicenow',
                                     "ServiceNow Import and Export")


#   .-- Command: import hosts
def import_hosts(account, debug=False):
    """
    Import hosts from ServiceNow
    """
    syncer = SyncServiceNow(account)
    syncer.debug = debug
    syncer.import_hosts()


@_cli_servicenow.command('import_hosts')
@click.argument('account')
@click.option("--debug", default=False, is_flag=True)
def cli_import_hosts(account, debug):
    """
    Import hosts from ServiceNow
    """
    import_hosts(account, debug)
#.


#   .-- Command: inventorize data
def inventorize_data(account, debug=False):
    """
    Attach ServiceNow records to the hosts they belong to
    """
    syncer = SyncServiceNow(account)
    syncer.debug = debug
    syncer.inventorize_data()


@_cli_servicenow.command('inventorize_data')
@click.argument('account')
@click.option("--debug", default=False, is_flag=True)
def cli_inventorize_data(account, debug):
    """
    Attach ServiceNow records to the hosts they belong to
    """
    inventorize_data(account, debug)
#.


#   .-- Command: export hosts
def load_rules():
    """
    Load all rules of the export
    """
    attribute_rewrite = Rewrite()
    attribute_rewrite.cache_name = 'servicenow_rewrite'
    attribute_rewrite.rules = \
        ServiceNowRewriteAttributeRule.objects(enabled=True).order_by('sort_field')

    actions = ServiceNowVariableRule()
    actions.rules = ServiceNowCustomAttributes.objects(enabled=True).order_by('sort_field')

    return {
        'filter': False,
        'rewrite': attribute_rewrite,
        'actions': actions,
    }


def export_hosts(account, debug=False, debug_rules=False, dry_run=False):
    """
    Export hosts as CIs to ServiceNow
    """
    if debug_rules:
        servicenow_host_debug(debug_rules)
        return None
    syncer = None
    try:
        rules = load_rules()
        syncer = ServiceNowExport(account)
        syncer.debug = debug
        syncer.dry_run = dry_run
        syncer.filter = rules['filter']
        syncer.rewrite = rules['rewrite']
        syncer.actions = rules['actions']
        syncer.export_hosts()
    except Exception as error_obj:  # pylint: disable=broad-exception-caught
        if debug:
            raise
        if syncer:
            syncer.record_exception(error_obj)
        else:
            task_failed(error_obj)
            log.log(f"Export to ServiceNow Account: {account} not started",
                    source="servicenow_host_export", details=[('error', str(error_obj))])
        print(f"{CC.FAIL}ServiceNow export failed: {error_obj}{CC.ENDC}")
        return False
    return not syncer.stats['errors']


@_cli_servicenow.command('export_hosts')
@click.argument('account')
@click.option("--debug", default=False, is_flag=True)
@click.option("--debug-rules", default="", help="Only show the rules of this host")
@click.option("--dry-run", default=False, is_flag=True,
              help="Read ServiceNow, but write nothing")
def cli_export_hosts(account, debug, debug_rules, dry_run):
    """
    Export hosts as CIs to ServiceNow, exit code 1 when it failed
    or a host had an error
    """
    if export_hosts(account, debug, debug_rules, dry_run) is False:
        raise SystemExit(1)
#.


#   .-- Debug Data — shared backend for CLI + HTML debug page
def get_servicenow_debug_data(hostname):
    """
    Debug data of a host for the ServiceNow export:
    (attributes, extra_attributes, rule_logs)
    """
    rules = load_rules()
    rule_logs = {}

    syncer = ServiceNowExport(False)
    # No account: the CI preview shows where the account fills in
    syncer.config = {
        '_id': "debugmode",
        'name': "debugmode",
        'export_default_class': "<export_default_class>",
    }
    apply_debug_rules(syncer, rules)

    db_host = clear_host_debug_cache(hostname, 'servicenow')
    if not db_host:
        return None, None, None

    attributes = syncer.get_attributes(db_host, 'servicenow')
    extra_attributes = {}
    if attributes:
        outcomes = syncer.get_host_data(db_host, attributes['all']) or {}
        extra_attributes.update(outcomes)
        if not outcomes.get('ignore_host'):
            payload = syncer.build_payload(hostname, outcomes)
            extra_attributes['CI class'] = payload['class']
            extra_attributes['CI fields'] = payload['values']
            extra_attributes['CI identifier fields'] = payload['identifiers']

    rule_logs['CustomAttributes'] = syncer.custom_attributes.debug_result()
    rule_logs['rewrite'] = rules['rewrite'].debug_result()
    rule_logs['actions'] = rules['actions'].debug_result()
    return attributes, extra_attributes, rule_logs


def servicenow_host_debug(hostname):
    """
    Debug the export rules of a host
    """
    print(f"{CC.HEADER} ***** Run Rules ***** {CC.ENDC}")
    attributes, extra_attributes, _rule_logs = get_servicenow_debug_data(hostname)
    if attributes is None and extra_attributes is None:
        return
    if not attributes:
        print(f"{CC.FAIL}THIS HOST IS IGNORED BY RULE{CC.ENDC}")
        return
    if extra_attributes.get('ignore_host'):
        print(f"{CC.FAIL}THIS HOST IS IGNORED BY local RULE{CC.ENDC}")
    attribute_table("Full Attribute List", attributes['all'])
    attribute_table("Attributes by Rule ", extra_attributes)


@_cli_servicenow.command('debug_host')
@click.argument("hostname")
def cli_servicenow_host_debug(hostname):
    """
    Debug the export rules of a host
    """
    servicenow_host_debug(hostname)
#.


register_cronjob('ServiceNow: Import hosts', import_hosts)
register_cronjob('ServiceNow: Inventorize data', inventorize_data)
register_cronjob('ServiceNow: Export hosts', export_hosts)
register_import('servicenow', import_function=import_hosts,
                inventorize_function=inventorize_data)
