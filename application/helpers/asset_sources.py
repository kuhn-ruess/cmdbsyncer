"""
Inventory sources for the asset compare. A source returns the software
it found per host: ``{hostname: [{'name': ..., 'version': ...}, ...]}``.
A host a source knows with an empty list has inventory data but no
software; a host it does not return has no inventory from it at all.

Plugins register their source on import with ``register_asset_source``,
so another inventory (an agent, a CMDB, a scanner) plugs in the same way
as the Checkmk HW/SW inventory.
"""
from fnmatch import fnmatchcase

_SOURCES = {}


def register_asset_source(key, title, fetch):
    """Register ``fetch()``, the software per host of one source"""
    _SOURCES[key] = (title, fetch)


def asset_sources():
    """``(key, title)`` of every registered source, sorted by title"""
    return sorted(((key, title) for key, (title, _fetch) in _SOURCES.items()),
                  key=lambda entry: entry[1].lower())


def match_patterns(match):
    """The package name patterns of an asset, lowercased"""
    return [part.strip().lower() for part in (match or '').split(',') if part.strip()]


def _package_label(package):
    name = str(package.get('name') or '').strip()
    version = str(package.get('version') or '').strip()
    return f"{name} {version}".strip()


def compare_asset(assigned, patterns, inventories):
    """
    Compare the hosts an asset is assigned to with the hosts the
    inventories find its software on. ``inventories`` maps a hostname to
    its packages. Returns the found packages per host and four host lists:
    found but not assigned, assigned and found, assigned but not found,
    and assigned without any inventory, where nothing can be said.
    """
    installed = {}
    for hostname, packages in inventories.items():
        labels = sorted({_package_label(package) for package in packages or []
                         if any(fnmatchcase(str(package.get('name') or '').lower(), pattern)
                                for pattern in patterns)})
        if labels:
            installed[hostname] = labels
    assigned = set(assigned)
    return {
        'installed': installed,
        'not_assigned': sorted(set(installed) - assigned, key=str.lower),
        'confirmed': sorted(assigned & set(installed), key=str.lower),
        'not_installed': sorted((assigned & set(inventories)) - set(installed),
                                key=str.lower),
        'no_inventory': sorted(assigned - set(inventories), key=str.lower),
    }


def collect_inventories(source_keys=None):
    """
    The software per host of the given sources (all when empty), the
    lists of a host merged across sources.
    """
    merged = {}
    for key, (_title, fetch) in _SOURCES.items():
        if source_keys and key not in source_keys:
            continue
        for hostname, packages in fetch().items():
            merged.setdefault(hostname, []).extend(packages or [])
    return merged
