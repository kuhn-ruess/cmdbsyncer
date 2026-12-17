"""
Service discovery of the hosts a Checkmk Service Discovery rule matches.

Only hosts the host export of the account takes are considered, and of
them the ones in Checkmk. Checkmk runs the discovery as a bulk discovery job; afterwards the
result of every host is read back from Checkmk and written to its
inventory under ``cmk_discovery__``. A host whose last discovery succeeded
is not discovered again, unless the run is forced.
"""
from collections import Counter
from datetime import datetime

from application import log
from application.helpers.run_lock import exclusive_per_account
from application.helpers.task_status import task_failed
from application.models.host import Host
from application.modules.debug import ColorCodes as CC
from application.plugins.checkmk.cmk2 import CmkException
from application.plugins.checkmk.config_checks import discovery
from application.plugins.checkmk.syncer import SyncCMK2, is_unreadable_folder_error

INVENTORY_KEY = 'cmk_discovery'


def discovery_result(check_table, job_failed):
    """
    Pure: the inventory of a host after its discovery, from the check
    table Checkmk shows for it. ``ok`` when the job did not fail and the
    host monitors at least one service. Undecided and vanished services
    are counted, but do not fail it: Checkmk may keep some on purpose,
    and the host would then be discovered again on every run.
    """
    phases = Counter((entry.get('extensions') or {}).get('service_phase')
                     for entry in (check_table or {}).values())
    ok = not job_failed and phases['monitored'] > 0
    return {
        'status': 'ok' if ok else 'failed',
        'last_run': datetime.now().isoformat(timespec='seconds'),
        'monitored': phases['monitored'],
        'undecided': phases['undecided'],
        'vanished': phases['vanished'],
    }


class DiscoverHosts(SyncCMK2):  # pylint: disable=too-many-instance-attributes
    """Run the service discovery on the hosts the Service Discovery rules ask for"""

    def __init__(self, account=False, rules=None):
        super().__init__(account)
        self.force = False
        # Hosts with the status ok / failed after this run
        self.results = Counter()
        if rules:
            self.filter, self.rewrite, self.actions = rules

    def candidates(self):
        """
        ``{options: [hostnames]}`` of the hosts in Checkmk a Service
        Discovery rule matches that have no successful discovery yet
        (with ``force`` regardless of it). Only hosts the host export of
        the account takes: its filter rules, account and project scope.
        """
        try:
            self.fetch_checkmk_folders()
        except CmkException as exc:
            if not is_unreadable_folder_error(exc):
                raise
            self._continue_without_folder_list(exc)
        self.fetch_checkmk_hosts()
        groups = {}
        for db_host in Host.objects_by_filter(self._export_filter()):
            if db_host.hostname not in self.checkmk_hosts \
                    or not self.use_host(db_host.hostname, db_host.source_account_name) \
                    or self.project_denied_for_account(db_host.project):
                continue
            attributes = self.get_attributes(db_host, 'checkmk')
            if not attributes:
                continue
            options = tuple(self.actions.get_outcomes(
                db_host, attributes['all'], use_cache=False).get('service_discovery') or ())
            if not options:
                continue
            if not self.force and \
                    db_host.inventory.get(f'{INVENTORY_KEY}__status') == 'ok':
                print(f"{CC.OKBLUE} *{CC.ENDC} {db_host.hostname}: discovered before, skipped")
                continue
            groups.setdefault(options, []).append(db_host.hostname)
        return groups

    def discover(self, hosts, options):
        """Run one bulk discovery and write the result of every host"""
        print(f"{CC.OKBLUE} -- {CC.ENDC}Discovery on {len(hosts)} host(s): "
              f"{', '.join(options)}")
        job_failed = False
        try:
            job_id = discovery.start(self, hosts, options)
            failed, lines = discovery.summarize(discovery.wait(self, job_id))
            job_failed = failed
            for line in lines:
                print(f"   {line}")
            self.log_details.append(('job', f"{job_id}: {'failed' if failed else 'done'}"))
        except (CmkException, TimeoutError) as error:
            job_failed = True
            print(f"{CC.FAIL} *{CC.ENDC} Discovery failed: {error}")
            self.log_details.append(('error', f"Discovery of {', '.join(hosts)}: {error}"))
        for hostname in hosts:
            self.write_result(hostname, job_failed)

    def write_result(self, hostname, job_failed):
        """Read the discovery result of the host from Checkmk into its inventory"""
        try:
            data, _headers = self.request(f"objects/service_discovery/{hostname}",
                                          method="GET")
            check_table = (data.get('extensions') or {}).get('check_table')
        except CmkException as error:
            self.log_details.append(('error', f"Result of {hostname}: {error}"))
            check_table = {}
            job_failed = True
        result = discovery_result(check_table, job_failed)
        db_host = Host.get_host(hostname, create=False)
        if db_host:
            db_host.update_inventory(INVENTORY_KEY, result)
            db_host.save()
        self.results[result['status']] += 1
        self.log_details.append((hostname, f"{result['status']}: {result['monitored']} "
                                           f"monitored, {result['undecided']} undecided, "
                                           f"{result['vanished']} vanished"))
        print(f"{CC.OKGREEN if result['status'] == 'ok' else CC.WARNING} *{CC.ENDC} "
              f"{hostname}: {result['status']}, {result['monitored']} monitored, "
              f"{result['undecided']} undecided, {result['vanished']} vanished")

    def run(self):  # pylint: disable=arguments-differ
        """Pick the hosts, discover them group by group"""
        # The object filter of the host export is keyed by its name
        self.name = f"Sync Hosts to Account: {self.account_name}"
        groups = self.candidates()
        self.name = f"Service Discovery on Account: {self.account_name}"
        self.source = "cmk_service_discovery"
        if not groups:
            print(f"{CC.OKBLUE} -- {CC.ENDC}No host to discover")
        for options, hosts in groups.items():
            if self.dry_run:
                print(f"{CC.OKBLUE} -- {CC.ENDC}Would discover {', '.join(hosts)}: "
                      f"{', '.join(options)}")
                continue
            self.discover(hosts, options)
        self.log_details.append(('num_ok', str(self.results['ok'])))
        self.log_details.append(('num_failed', str(self.results['failed'])))


@exclusive_per_account('Checkmk: Service Discovery')
def discover_hosts(account, debug=False, dry_run=False, force=False):
    """
    Service discovery on the hosts a Checkmk Service Discovery rule
    matches, the result goes to their inventory
    """
    # pylint: disable=import-outside-toplevel
    from application.modules.rule.filter import Filter
    from application.modules.rule.rewrite import Rewrite
    from application.plugins.checkmk.models import (
        CheckmkFilterRule, CheckmkRewriteAttributeRule, CheckmkDiscoveryRule)
    from application.plugins.checkmk.rules import CheckmkDiscoveryRuleEngine
    syncer = None
    try:
        rule_filter = Filter()
        rule_filter.cache_name = 'checkmk_filter'
        rule_filter.rules = CheckmkFilterRule.objects(enabled=True).order_by('sort_field')
        rewrite = Rewrite()
        rewrite.cache_name = 'checkmk_rewrite'
        rewrite.rules = CheckmkRewriteAttributeRule.objects(enabled=True).order_by('sort_field')
        actions = CheckmkDiscoveryRuleEngine()
        actions.rules = CheckmkDiscoveryRule.objects(enabled=True).order_by('sort_field')
        syncer = DiscoverHosts(account, (rule_filter, rewrite, actions))
        syncer.debug = debug
        syncer.dry_run = dry_run
        syncer.force = force
        syncer.run()
    except CmkException as error:
        if debug:
            raise
        print(f"{CC.FAIL}CMK Connection Error: {error}{CC.ENDC}")
        if syncer is not None:
            syncer.record_exception(error)
        else:
            log.log(f"Service Discovery on Account {account} not started",
                    source='cmk_service_discovery', details=[('error', str(error))])
            task_failed(error)
