"""
Command checkmk discover_hosts, see service_discovery
"""
import click

from .cmk2 import cli_cmk
from .service_discovery import discover_hosts


@cli_cmk.command('discover_hosts')
@click.argument('account')
@click.option("--debug", is_flag=True)
@click.option("--dry-run", is_flag=True, help="Only list the hosts to discover.")
@click.option("--force", is_flag=True, help="Also hosts whose last discovery succeeded.")
def cli_discover_hosts(account, debug=False, dry_run=False, force=False):
    """
    Service discovery on the hosts of the Checkmk Service Discovery rules

    ### Example
    _./cmdbsyncer checkmk discover_hosts SITEACCOUNT_
    """
    discover_hosts(account, debug, dry_run, force)
