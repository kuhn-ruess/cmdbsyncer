"""
Search field for a host reference in a form: types part of the name and
finds active hosts and objects the user may reach, no templates. Used
for relation targets and the hosts of an asset.
"""


def host_search_loader(name):
    """A Flask-Admin AJAX loader named ``name`` for a reference to Host"""
    # pylint: disable=import-outside-toplevel
    # Imported here: the unit tests run without Flask-Admin
    from flask_admin.contrib.mongoengine.ajax import QueryAjaxModelLoader
    from application.models.host import Host

    class HostSearchLoader(QueryAjaxModelLoader):
        """Active, reachable hosts and objects by part of the name"""

        def __init__(self):
            super().__init__(name, Host, fields=['hostname'])
            # The parent never calls the base constructor that sets these
            self.name = name
            self.options = {}

        def format(self, model):
            if not model:
                return None
            label = model.hostname
            if getattr(model, 'deleted_at', None):
                label += ' (archived)'
            return (str(model.pk), label)

        def get_list(self, query, offset=0, limit=20):
            # pylint: disable=import-outside-toplevel
            from application.views.host import _scope_hosts_to_user
            hosts = _scope_hosts_to_user(Host.objects(
                deleted_at__exists=False, object_type__ne='template'))
            if query:
                hosts = hosts.filter(hostname__icontains=query)
            return list(hosts.order_by('hostname').skip(offset).limit(limit))

    return HostSearchLoader()
