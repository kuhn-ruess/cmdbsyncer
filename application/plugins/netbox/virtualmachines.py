"""
Create Devices in Netbox
"""
# pylint: disable=duplicate-code

from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn

from application import logger
from application.helpers.import_hostnames import get_import_hosts, update_import_host

from syncerapi.v1 import (
    cc,
    Host,
)

from .netbox import SyncNetbox
from .utils import parse_import_filter


class SyncVirtualMachines(SyncNetbox):
    """
    Netbox Virutal Machine Operations
    """
    console = None

    set_syncer_id = True

    @staticmethod
    def get_field_config():
        """
        Return Fields needed for Devices
        """
        return {
            'site': {
                'type': 'dcim.sites',
                'has_slug': True,
            },
            'manufacturer': {
                'type': 'dcim.manufacturers',
                'has_slug' : True,
            },
            'cluster': {
                'type': 'virtualization.clusters',
                'has_slug': True,
            },
            'role': {
                'type': 'dcim.device-roles',
                 'has_slug' : True,
            },
            'platform': {
                'type': 'dcim.platforms',
                 'has_slug' : True,
                 'sub_fields' : ['manufacturer'],

            },
            'primary_ip4' : {
                'type': 'ipam.ip-addresses',
                'has_slug': False,
                'name_field': 'id',
            },
            'primary_ip6' : {
                'type': 'ipam.ip-addresses',
                'has_slug': False,
                'name_field': 'id',
            }
        }

    def get_ip_id(self, custom_rules, all_attributes, mode):
        """
        Search if the Host already has infos to his ip addreses saved
        """
        if primary_ip_obj := custom_rules['fields'].get(mode):
            needed_ip = primary_ip_obj['value']
            attr_name = f"{self.config['name']}_ips"
            if not attr_name in all_attributes['all']:
                del custom_rules['fields'][mode]
            else:
                new_value = False
                for ip in all_attributes['all'][attr_name]:
                    if ip['address'] == needed_ip:
                        new_value = ip['netbox_ip_id']
                        break
                if new_value:
                    custom_rules['fields'][mode]['value'] = new_value
                else:
                    del custom_rules['fields'][mode]
        return custom_rules

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def export_virtualmachine(self, object_name, all_attributes, cfg,
                              current_nb_objects, found_hosts):
        """
        Create or update the Netbox virtual machine of one host or list
        row. Returns the virtual machine.
        """
        # Noted before the first API call: an object whose call fails is
        # unknown to this run, not gone, so cleanup has to leave it alone.
        found_hosts.append(object_name)

        cfg = self.get_ip_id(cfg, all_attributes, 'primary_ip4')
        cfg = self.get_ip_id(cfg, all_attributes, 'primary_ip6')

        query = {
            'name': object_name,
        }
        logger.debug("Object Filter Query: %r", query)
        if current_obj := current_nb_objects.get(**query):
            if payload := self.get_update_keys(current_obj, cfg,
                                               ['primary_ip4', 'primary_ip6']):
                self.console(f"* Update Object: {object_name} {payload}")
                current_obj.update(payload)
            else:
                self.console(f"* Object {object_name} already up to date")
        else:
            ### Create
            self.console(f"* Create Object {object_name}")
            payload = self.get_update_keys(False, cfg)
            payload['name'] = object_name
            logger.debug("Create Payload: %r", payload)
            current_obj = self.nb.virtualization.virtual_machines.create(payload)
        return current_obj

#   .--- Sync Virtual Machines
    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
    def sync_virtualmachines(self):
        """
        Update Devices Table in Netbox
        """
        object_filter = self.config['settings'].get(self.name, {}).get('filter')
        db_objects = Host.objects_by_filter(object_filter)
        total = db_objects.count()
        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            self.console = progress.console.print
            task1 = progress.add_task("Updating Objects", total=total)

            current_nb_objects = self.nb.virtualization.virtual_machines
            found_hosts = []
            for db_object in db_objects:
                hostname = db_object.hostname
                # Initialize here so the error branch / post-try checks
                # do not raise UnboundLocalError on an early failure.
                current_obj = None
                try:
                    all_attributes = self.get_attributes(db_object, 'netbox')
                    if not all_attributes:
                        progress.advance(task1)
                        continue
                    cfg = self.get_host_data(db_object, all_attributes['all'])
                    if not cfg:
                        progress.advance(task1)
                        continue
                    current_obj = self.export_virtualmachine(
                        hostname, all_attributes, cfg, current_nb_objects, found_hosts)
                except Exception as error:  # pylint: disable=broad-exception-caught
                    if self.debug:
                        raise
                    self.log_details.append((f'export_error {hostname}', str(error)))
                    print(f" Error in process: {error}")
                    # Failed before export_virtualmachine: unknown, not gone
                    found_hosts.append(hostname)
                if current_obj:
                    attr_name = f"{self.config['name']}_virtualmachine_id"
                    db_object.set_inventory_attribute(attr_name, current_obj.id)

                progress.advance(task1)

            # A row of a list rule is one more virtual machine, named by the row.
            self.export_list_rows(
                lambda row: self.export_virtualmachine(
                    row.name, row.attributes, row.outcomes, current_nb_objects, found_hosts),
                named=True)

            task2 = progress.add_task("Cleanup netbox", total=None)
            for vm in current_nb_objects.filter(cf_cmdbsyncer_id=str(self.account_id)):
                if str(vm.status) == 'Decommissioning' \
                        or not self.created_by_this_account(vm):
                    continue
                if vm.name not in found_hosts:
                    self.console(f"* Set Decommissioning for {vm.name}")
                    vm.update({"status": 'decommissioning'})
                    progress.advance(task2)
#.
    def import_hosts(self):
        """
        Import VMS out of Netbox
        """
        vm_filter = {}
        import_id = self.get_unique_id()
        if import_filter := self.config.get('import_filter'):
            vm_filter = parse_import_filter(import_filter)
        num_seen = 0
        num_errors = 0
        for vm in self.nb.virtualization.virtual_machines.filter(**vm_filter):
            try:
                hostname = vm.name
                if not hostname:
                    continue
                num_seen += 1
                # The device a VM is pinned to, a host the VM runs on
                runs_on = getattr(getattr(vm, 'device', None), 'name', None)
                labels = vm.__dict__
                for what in ['has_details', 'api',
                             'default_ret', 'endpoint',
                             '_full_cache', '_init_cache']:
                    del labels[what]

                hosts = get_import_hosts(hostname, self.config, labels)
                result = self.handle_nb_attributes(labels)
                for hostname, host_obj in hosts:
                    print(f"\n{cc.HEADER}Process VM: {hostname}{cc.ENDC}")
                    if not self.config.get('shadow_mode'):
                        host_obj.set_import_relation('runs_on', runs_on, 'netbox')
                    update_import_host(host_obj, result, self.config, import_id=import_id)
            except Exception as error:  # pylint: disable=broad-exception-caught
                if self.debug:
                    raise
                num_errors += 1
                self.log_details.append((f'import_error {hostname}', str(error)))
        self.archive_hosts_not_imported(import_id, num_seen, num_errors)
