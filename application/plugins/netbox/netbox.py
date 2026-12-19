"""
Central Brain for Netbox Operations
"""
from rich.progress import Progress, SpinnerColumn, TimeElapsedColumn, MofNCompleteColumn


from application.models.host import Host
from application.modules.plugin import Plugin
from application import logger, app

try:
    import pynetbox
    from slugify import slugify
except ImportError:
    logger.info("Info: Netbox Plugin was not able to load required modules")

class SyncNetbox(Plugin):
    """
    Netbox Base Class
    """
    set_syncer_id = False

#   . -- Init
    def __init__(self, account):
        """ INIT """
        self.console = print # Fallback

        super().__init__(account)
        if self.config:
            # Not needed in Debug_host Mode
            self.nb = pynetbox.api(self.config['address'], token=self.config['password'])
            self.nb.http_session.verify = self.verify
#.
#   . -- Helpers
    @staticmethod
    def get_field_config():
        """
        Return Fields needed for Devices
        """
        return {}


    @staticmethod
    def get_nested_attr(obj, attr_chain):
        """
        Parse nested Object
        """
        try:
            attributes = attr_chain.split('.')
            for attr in attributes:
                obj = getattr(obj, attr)
            return obj
        except AttributeError:
            logger.debug("Attribute Error: %s -> %s", obj, attr_chain)
        return False

    @staticmethod
    def get_slug(name):
        """
        Return Slag Version of String
        """
        return slugify(name)
#.
#   . -- Get Name or ID
    def get_name_or_id(self, field, field_value, config):
        """
        Get Netbox Object ID of given Object
        """
        translation = self.get_field_config()

        is_sub_model = False
        if '.' in field:
            is_sub_model, field = field.split('.')[:2]

        logger.debug("B0) Working on %s", field)
        sub_obj = translation.get(field)
        if not sub_obj:
            # It's no reference, so direct value return
            logger.debug("B11) Returning original Value %s", field_value)
            return field_value
        obj_type = sub_obj['type']
        if not field_value or obj_type == 'string':
            return field_value

        ## Create the SUB Field
        name_field = sub_obj.get('name_field', 'name')
        create_obj = {name_field: field_value}
        logger.debug("B1) Obj: %s, Type: %s", create_obj, obj_type)
        if not sub_obj.get('allow_default_value', True) and \
                field_value in ['CMDB Syncer Not defined', 'Unknown', 'unknown', None]:
            logger.debug("B1a) Ditched value since its a default")
            return None
        if sub_obj['has_slug']:
            logger.debug("B2) Field has slug")
            create_obj['slug'] = self.get_slug(field_value)
        if current := self.get_nested_attr(self.nb, obj_type).get(**create_obj):
            logger.debug("B3) Found current ID value  %s", current.id)
            outer_id = current.id
        elif name_field != 'id':
            # ID Fields mean reference, they are not created if not existing
            logger.debug("B4) Need to create a new id, did not find %s", create_obj)
            for extra_field in sub_obj.get('sub_fields') or []:
                create_obj[extra_field] = self.get_name_or_id(extra_field, field_value, config)
            new_obj = self.get_nested_attr(self.nb, obj_type).create(create_obj)
            logger.debug("B4b) New id is %s", new_obj.id)
            outer_id = new_obj.id
        else:
            return False

        ## Sub Field was a subfield, so thats the first level
        if is_sub_model:
            return self._get_sub_model_id(is_sub_model, field, outer_id, config)
        logger.debug("B10) Returning First created ID %s", outer_id)
        return outer_id

    def _get_sub_model_id(self, sub_model, field, outer_id, config):
        """
        ID of the object of the sub model that references outer_id
        in field, created or updated if needed
        """
        sub_sub_obj = self.get_field_config()[sub_model]
        sub_obj_type = sub_sub_obj['type']
        logger.debug("B5) Working with Submodel %s", sub_obj_type)
        new_name = config['fields'][sub_model]['value']
        if new_name == '':
            new_name = "CMDB Syncer Undefined"
        create_obj = {'name': new_name}
        if sub_sub_obj['has_slug']:
            create_obj['slug'] = self.get_slug(new_name)
        if current := self.get_nested_attr(self.nb, sub_obj_type).get(**create_obj):
            logger.debug("B7) Found current Sub Field")
            # Update the reference also if needed here
            if getattr(current, field) != outer_id:
                logger.debug("B8) Need to Update reference field")
                current.update({field: outer_id})
            return current.id
        # Add reference to first field
        create_obj[field] = outer_id
        for extra_field in sub_sub_obj.get('sub_fields') or []:
            create_obj[extra_field] = config['sub_fields'].get(
                extra_field, {'value': 'CMDB Syncer Undefined'})['value']
        logger.debug("B9) Creating object %s", create_obj)
        new_obj = self.get_nested_attr(self.nb, sub_obj_type).create(create_obj)
        logger.debug("B9 a) Returning New created Sub ID %s", new_obj.id)
        return new_obj.id
#.
    def created_by_this_account(self, nb_object):
        """
        Whether this account exported a Netbox object, by its custom
        field cmdbsyncer_id. Netbox ignores the filter on a custom field
        that does not exist and returns every object, the cleanup must
        not decommission those.
        """
        custom_fields = getattr(nb_object, 'custom_fields', None) or {}
        return str(custom_fields.get('cmdbsyncer_id') or '') == str(self.account_id)

#   . -- Get Update Keys

    def get_update_keys(self, current_obj, config, compare_ids=False):
        """
        Get Keys which need a Update
        """
        logger.debug("A0) Working with %s", config)
        if 'fields' not in config:
            return {}
        if self.set_syncer_id:
            config.setdefault('custom_fields', {})
            config['custom_fields']['cmdbsyncer_id'] = {'value': str(self.account_id)}

        update_fields = self._update_fields(current_obj, config, compare_ids or [])
        if config.get('custom_fields'):
            if custom_fields := self._update_custom_fields(current_obj, config):
                update_fields['custom_fields'] = custom_fields
        logger.debug("A7) Final Keys to update %s", update_fields)
        return update_fields

    def _current_field(self, current_obj, field):
        """
        Value of field in the current object, False without one
        """
        if isinstance(current_obj, dict):
            # This is the Case when the Dataflow Plugin is used,
            # there we have no object but a dict.
            return current_obj.get(field)
        if current_obj:
            logger.debug("A2 a) Have current_object: %s", current_obj)
            return self.get_nested_attr(current_obj, field)
        logger.debug("A2 b) Dont Have current_object, check for subfield")
        return False

    def _update_fields(self, current_obj, config, compare_ids):
        """
        The fields of config that differ from current_obj
        """
        update_fields = {}
        for field, field_data in config['fields'].items():
            field_value = field_data['value']

            logger.debug("A1) update_keys: %s, %s", field, field_value)
            if field in config.get('do_not_update_keys', []):
                continue

            current_field = self._current_field(current_obj, field)

            if field_value == '':
                logger.debug("A3) Field Undefied Fallback")
                field_value = 'CMDB Syncer Not defined'
            if field_data.get('is_list') or isinstance(current_field, list):
                logger.debug("A4) Is list field")
                if not current_field:
                    current_field = []

                if field_value not in [x['id'] for x in current_field]:
                    logger.debug("A5) Added id %s to list", field_value)
                    current_field.append({'id': field_value})
                    update_fields[field] = current_field
                continue

            if field in compare_ids and current_field:
                logger.debug('A5) %s compared %s->%s', field, current_field, current_field.id)
                current_field = current_field.id
            if str(field_value).lower() == str(current_field).lower():
                continue
            logger.debug('A6) %s: %r -> %r', field, current_field, field_value)
            if field_value in [None, 'Unknown', 'unknown',
                               'CMDB Syncer Not defined'] and current_field:
                continue
            field_value = self.get_name_or_id(field, field_value, config)
            if field_value is False:
                continue
            update_fields[field.split('.')[0]] = field_value
        return update_fields

    @staticmethod
    def _update_custom_fields(current_obj, config):
        """
        The custom fields of config that differ from current_obj
        """
        current_custom = {}
        if isinstance(current_obj, dict):
            # This is the Case when the Dataflow Plugin is used,
            # there we have no object but a dict.
            current_custom = current_obj.get('custom_fields', {})
        elif current_obj:
            current_custom = getattr(current_obj, "custom_fields")

        update_fields = {}
        for field, field_data in config['custom_fields'].items():
            new_value = field_data['value']
            try:
                if field not in current_custom:
                    logger.debug("Field not found in %s", current_custom)
                current_field = current_custom.get(field)
                if isinstance(current_field, dict) and 'value' in current_field:
                    # Netbox 4.7+ returns select fields as {'value': ..., 'label': ...}
                    current_field = current_field['value']

                if field_data.get('is_list'):
                    current_field = current_field or []
                    search_ids = [x['id'] for x in current_field]
                    if int(new_value) not in search_ids:
                        logger.debug("upd_cst_list_field: %s, %s not in %s",
                                     field, new_value, search_ids)
                        current_field.append({'id': int(new_value)})
                        update_fields[field] = [{'id': x['id']} for x in current_field]
                elif new_value != current_field:
                    logger.debug("update_custom_field: %s, %s from %s",
                                 field, new_value, current_field)
                    update_fields[field] = new_value
            except AttributeError:
                logger.debug("Missing Custom Field: %s", field)
        return update_fields
#.
#   . -- Generic Netbox Syncer Function


    def handle_nb_attributes(self, attributes):
        """
        Handle Attributes, and the cases when they are nested
        """
        if not app.config['NETBOX_IMPORT_NESTED']:
            return attributes
        # @TODO The following code is really slow and should be replaced
        # by all() instead of get() to receive everhting by one call
        # See: https://github.com/kuhn-ruess/cmdbsyncer/issues/63
        # Off Switch solution until a Project where the code is needed again
        # an can be refactored.
        out = {}
        for field, value in attributes.items():
            if field == 'site':
                region_id = None
                region_name = None
                if hasattr(value, 'region') and hasattr(value.region, 'id'):
                    region_id = value.region.id
                    region_name = self.nb.dcim.regions.get(region_id)
                out['region'] = self.fix_value(region_name) if region_name else None
                out['site'] = self.fix_value(value)
            else:
                out[field] = self.fix_value(value)
        return out

    def fix_value(self, value):
        """
        Fix Nested Netbox Fields so that they 
        Stored as string

        Otherwise we would have a big reference to 
        the other field instead just the name
        """
        if str(type(value)).startswith("<class 'pynetbox"):
            value = str(value)
        if isinstance(value, list):
            new_list = []
            for list_value in value:
                new_list.append(self.fix_value(list_value))
            value = new_list
        return value

    def _handle_config(self, what, cfg, current_objects, name_field):
        """
        Handle Single Entry of cfg
        """
        object_name = cfg['fields'][name_field]['value']
        if not object_name:
            return
        query = {
            name_field:  object_name,
        }
        logger.debug("Filter Query: %s", query)
        if current_object := current_objects.get(**query):
            if payload := self.get_update_keys(current_object, cfg):
                self.console(f"* Update {what}: {object_name} {payload}")
                current_object.update(payload)
            else:
                self.console(f"* {what} {object_name} already up to date")
        else:
            ### Create
            self.console(f"* Create {what} {object_name}")
            payload = self.get_update_keys(False, cfg)
            logger.debug("Create Payload: %s", payload)
            current_objects.create(payload)

    @staticmethod
    def _is_duplicate(cfg, prevent_duplicates, seen):
        """
        Whether the value of the field prevent_duplicates was seen before,
        remembers it otherwise
        """
        if not prevent_duplicates:
            return False
        value = cfg['fields'][prevent_duplicates]['value']
        if value in seen:
            return True
        seen.append(value)
        return False

    def sync_generic(self, what, current_objects,
                     name_field, list_mode=False, prevent_duplicates=False):
        """
        Generic Sync Function
        for Modules without special Need
        """

        db_objects = Host.objects_by_filter(
            self.config['settings'].get(self.name, {}).get('filter'))
        duplicate_list = []
        with Progress(SpinnerColumn(),
                      MofNCompleteColumn(),
                      *Progress.get_default_columns(),
                      TimeElapsedColumn()) as progress:
            self.console = progress.console.print
            task1 = progress.add_task(f"Updating Data for {what}", total=None)

            # Every host, then every row of a list rule.
            for hostname, _attributes, cfg in self.hosts_and_list_rows(
                    db_objects, 'netbox'):
                if cfg and not cfg.get('ignore'):
                    try:
                        for sub_cfg in cfg[list_mode] if list_mode else [cfg]:
                            if not self._is_duplicate(sub_cfg, prevent_duplicates,
                                                      duplicate_list):
                                self._handle_config(what, sub_cfg, current_objects,
                                                    name_field)
                    except Exception as error:  # pylint: disable=broad-exception-caught
                        if self.debug:
                            raise
                        self.log_details.append((f'export_error {hostname}', str(error)))
                        print(f" Error in process: {error}")

                progress.advance(task1)
