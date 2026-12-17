"""
Event Driven Ansible: send rule based events to an EDA event stream
"""
import json

import click

from application import app
from application.helpers.cron import register_cronjob
from application.helpers.plugins import register_cli_group
from application.models.host import Host
from application.modules.debug import ColorCodes as CC

from .sender import EdaSender, build_payload

cli_eda = register_cli_group(app, 'eda', 'eda', "Event Driven Ansible")


#   .-- Command: send events
def send_events(account, dry_run=False, debug=False, force=False, hostname=None):
    """
    Evaluate the EDA rules for every host, or only `hostname`, and post
    their events to the event stream of the account. `force` sends them
    even when they were sent within their resend time.
    """
    sender = EdaSender(account)
    sender.dry_run = dry_run
    sender.force = force
    sender.debug = debug
    try:
        counts = sender.send_events(hostname)
    except Exception as error:  # pylint: disable=broad-except
        sender.record_exception(error)
        raise
    print(f"{CC.OKGREEN}Sent {counts['sent']}, failed {counts['failed']}, "
          f"skipped as recently sent {counts['skipped']}{CC.ENDC}")


@cli_eda.command('send_events')
@click.argument('account')
@click.option('--dry-run', is_flag=True, default=False,
              help='Only print the events, send and record nothing.')
@click.option('--force', is_flag=True, default=False,
              help='Send every matching event now, also when it was sent '
                   'within its Resend After Hours.')
@click.option('--host', 'hostname', default=None,
              help='Only this host. Other hosts and their streaks stay untouched.')
@click.option('--debug', is_flag=True, default=False)
def cli_send_events(account, dry_run, force, hostname, debug):
    """
    Send the events of the EDA rules to the event stream of ACCOUNT
    """
    send_events(account, dry_run=dry_run, debug=debug, force=force, hostname=hostname)
#.


#   .-- Command: debug host
@cli_eda.command('debug_host')
@click.argument('hostname')
@click.option('--debug', is_flag=True, default=False)
def cli_debug_host(hostname, debug):  # pylint: disable=unused-argument
    """
    Show which EDA rules match HOSTNAME and the events it would send
    """
    db_host = Host.objects(hostname=hostname).first()
    if not db_host:
        print(f"{CC.FAIL}Host not found{CC.ENDC}")
        return
    sender = EdaSender(False)
    sender.actions.debug = True
    events = sender.host_events(db_host)
    if not events:
        print(f"{CC.WARNING}No events for this host{CC.ENDC}")
    for event in events:
        if event['error']:
            print(f"{CC.FAIL}{event['rule_name']}: {event['error']}{CC.ENDC}")
            continue
        print(json.dumps(build_payload(hostname, event), indent=2))
#.


#   .-- GUI debug
def get_eda_debug_data(hostname):
    """
    The host debug page: (attributes, outcomes, rule_logs) like the other
    targets. Outcomes are the events the host would send, with masked
    secrets, keyed by rule and event. Nothing is sent or recorded.
    """
    db_host = Host.objects(hostname=hostname).first()
    if not db_host:
        return None, None, None
    sender = EdaSender(False)
    sender.actions.debug = True
    attributes = sender.get_attributes(db_host, False)
    outcomes = {}
    if attributes:
        events = sender.actions.get_outcomes(
            db_host, attributes['all'], use_cache=False).get('events', [])
        for event in events:
            key = f"{event['rule_name']} | {event['event']}"
            outcomes[key] = (f"Error: {event['error']}" if event['error']
                             else build_payload(hostname, event, shown=True))
    return attributes, outcomes, {'actions': sender.actions.debug_result()}
#.


register_cronjob('EDA: Send Events', send_events)
