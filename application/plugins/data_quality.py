"""
Data Quality Gate: stop an export when the Syncer data looks wrong
"""
import sys

import click

from application import app
from application.helpers.cron import register_cronjob
from application.helpers.data_quality_checks import (
    DataQualityGateError, gate_task, run_gate,
)


@app.cli.group(name='data_quality')
def _cli_data_quality():
    """Data Quality commands"""


@_cli_data_quality.command('gate')
@click.option("--check", "checks", multiple=True,
              help="Run only this check, can be given several times")
@click.option("--debug", default=False, is_flag=True)
def cli_gate(checks, debug):  # pylint: disable=unused-argument
    """
    Run the Data Quality Checks and store their values. Exits with
    code 1 when a check failed, so a script can stop before the export.

    ### Example
    _./cmdbsyncer data_quality gate && ./cmdbsyncer checkmk export_hosts ACCOUNT_
    """
    try:
        failed = run_gate(checks)
    except DataQualityGateError as error:
        print(error)
        sys.exit(2)
    if failed:
        sys.exit(1)


register_cronjob("Syncer: Data Quality Gate", gate_task)
