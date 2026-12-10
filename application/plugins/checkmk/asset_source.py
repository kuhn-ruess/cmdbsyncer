"""
The Checkmk HW/SW inventory as a source of the asset compare: the
``software.packages`` table Inventorize stores per host.
"""
from application.helpers.asset_sources import register_asset_source

SOFTWARE_PATH = 'software.packages'


def checkmk_software():
    """The installed packages per host from the stored HW/SW inventory"""
    # pylint: disable=import-outside-toplevel
    from application.models.host_inventory_tree import HostInventoryTree
    from .inventorize import HW_SW_TREE_SOURCE
    collection = HostInventoryTree._get_collection()  # pylint: disable=protected-access
    result = {}
    # Only the one path, a full tree is large
    for tree in collection.find(
            {'source': HW_SW_TREE_SOURCE},
            {'hostname': 1, 'paths': {'$elemMatch': {'path': SOFTWARE_PATH}}}):
        packages = []
        for path in tree.get('paths') or []:
            if isinstance(path.get('value'), list):
                packages = [row for row in path['value'] if isinstance(row, dict)]
        result[tree['hostname']] = packages
    return result


register_asset_source('checkmk', 'Checkmk HW/SW Inventory', checkmk_software)
