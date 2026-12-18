"""
Create Devices in Netbox
"""
# pylint: disable=duplicate-code
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn

from application.models.host import Host
from application.helpers.import_hostnames import get_import_hosts, update_import_host
from application.modules.debug import ColorCodes as CC

from .netbox import SyncNetbox
from .utils import parse_import_filter


class SyncDevices(SyncNetbox):
    """
    Netbox Device Operations
    """

    console = None
    set_syncer_id = True

    @staticmethod
    def get_field_config():
        """
        Return Fields needed for Devices
        """
        return {
            'manufacturer': {
                'type': 'dcim.manufacturers',
                'has_slug' : True,
                #'sub_fields' : ['manufacturer'],
            },
            'site': {
                'type': 'dcim.sites',
                'has_slug': True,
            },
            'device_type': {
                'type': 'dcim.device-types',
                'has_slug': True,
                'sub_fields' : ['manufacturer', 'model'],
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
            },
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

#   .--- Export Devices
    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
    def export_hosts(self):
        """
        Update Devices Table in Netbox
        """
        current_netbox_devices = self.nb.dcim.devices

        object_filter = self.config['settings'].get(self.name, {}).get('filter')
        db_objects = Host.objects_by_filter(object_filter)
        total = db_objects.count()
        found_hosts = []
        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            self.console = progress.console.print
            task1 = progress.add_task("Updating Objects", total=total)
            for db_host in db_objects:
                device = False
                try:
                    hostname = db_host.hostname
                    all_attributes = self.get_attributes(db_host, 'netbox')
                    if not all_attributes:
                        progress.advance(task1)
                        continue
                    custom_rules = self.get_host_data(db_host, all_attributes['all'])
                    if not custom_rules:
                        progress.advance(task1)
                        continue

                    device = self.export_device(hostname, all_attributes, custom_rules,
                                                current_netbox_devices, found_hosts)

                except Exception as error:  # pylint: disable=broad-exception-caught
                    if self.debug:
                        raise
                    self.log_details.append((f'export_error {hostname}', str(error)))
                    self.console(f" Error in process: {error}")
                    # Failed before export_device: unknown, not gone
                    found_hosts.append(hostname)
                progress.advance(task1)

                if device:
                    attr_name = f"{self.config['name']}_device_id"
                    db_host.set_inventory_attribute(attr_name, device.id)

            # A row of a list rule is one more device, named by the row.
            self.export_list_rows(
                lambda row: self.export_device(row.name, row.attributes, row.outcomes,
                                               current_netbox_devices, found_hosts),
                named=True)

            task2 = progress.add_task("Cleanup netbox", total=None)
            for device in current_netbox_devices.filter(cf_cmdbsyncer_id=str(self.account_id)):
                if str(device.status) == 'Decommissioning' \
                        or not self.created_by_this_account(device):
                    continue
                if device.name not in found_hosts:
                    self.console(f"* Set Inactive for {device.name}")
                    device.update({"status": 'decommissioning'})
                    progress.advance(task2)
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def export_device(self, hostname, all_attributes, custom_rules,
                      current_netbox_devices, found_hosts):
        """
        Create or update the Netbox device of one host or list row.
        Returns the device, or None when the rules ignore it.
        """
        if custom_rules.get('ignore_host'):
            return None

        # Noted before the first API call: a device whose call fails is
        # unknown to this run, not gone, so cleanup has to leave it alone.
        found_hosts.append(hostname)

        custom_rules = self.get_ip_id(custom_rules, all_attributes, 'primary_ip4')
        custom_rules = self.get_ip_id(custom_rules, all_attributes, 'primary_ip6')

        if device := current_netbox_devices.get(name=hostname):
            # Update
            if update_keys := self.get_update_keys(device, custom_rules,
                                                   ['primary_ip4', 'primary_ip6']):
                self.console(f" * Update Device {hostname}: {update_keys}")
                device.update(update_keys)
            else:
                self.console(f" * Already up to date {hostname}")
        else:
            ### Create
            self.console(f" * Create Device {hostname}")
            payload = self.get_update_keys(False, custom_rules)
            payload['name'] = hostname
            device = self.nb.dcim.devices.create(payload)
        return device
#.
#   .--- Import Devices
    def import_hosts(self):
        """
        Import Objects from Netbox to the Syncer
        """
        import_id = self.get_unique_id()
        device_filter = {}
        if import_filter := self.config.get('import_filter'):
            device_filter = parse_import_filter(import_filter)
        num_seen = 0
        num_errors = 0
        for device in self.nb.dcim.devices.filter(**device_filter):
            try:
                hostname = device.name
                if not hostname:
                    continue
                num_seen += 1
                # A device in a device bay is part of its parent device
                member_of = getattr(getattr(device, 'parent_device', None), 'name', None)
                labels = device.__dict__
                for what in ['has_details', 'api',
                             'default_ret', 'endpoint',
                             '_full_cache', '_init_cache']:
                    del labels[what]
                hosts = get_import_hosts(hostname, self.config, labels)
                rendered_labels = self.handle_nb_attributes(labels)
                for hostname, host_obj in hosts:
                    print(f"\n{CC.HEADER}Process Device: {hostname}{CC.ENDC}")
                    if not self.config.get('shadow_mode'):
                        host_obj.set_import_relation('member_of', member_of, 'netbox')
                    update_import_host(host_obj, rendered_labels, self.config,
                                       import_id=import_id)
            except Exception as error:  # pylint: disable=broad-exception-caught
                if self.debug:
                    raise
                num_errors += 1
                self.log_details.append((f'import_error {hostname}', str(error)))
        self.archive_hosts_not_imported(import_id, num_seen, num_errors)
#.
