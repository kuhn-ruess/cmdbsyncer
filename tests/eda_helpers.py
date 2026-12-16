"""
Helpers shared by the Event Driven Ansible tests
"""
from application.plugins.eda.sender import EdaSender


def bare_sender(**config):
    """A sender with a config but without a database or connection."""
    instance = EdaSender.__new__(EdaSender)
    instance.config = {'address': 'https://eda.example.com/hook'} | config
    instance.account_name = 'eda'
    instance.dry_run = False
    instance.force = False
    instance.log_details = []
    instance.counts = {'sent': 0, 'failed': 0, 'skipped': 0}
    return instance
