"""
Assets: the compare of an asset with the Checkmk HW/SW inventory, the
assignment of the hosts it finds, and the assets on the host details.

Runs against the real app like ``tests/test_web_requests_smoke.py``, see
``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""

import unittest

from tests.test_web_requests_smoke import LOGIN
from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


ASSETS = LOGIN + '''
from application.enterprise import register_feature
from application.models.asset import Asset
from application.models.host import Host
from application.models.host_inventory_tree import HostInventoryTree, HostInventoryTreePath


def host(name, packages=None):
    obj = Host(hostname=name, source_account_name='cmdb', source_account_id='cmdb')
    obj.save()
    if packages is not None:
        HostInventoryTree(hostname=name, source='cmk_hw_sw_inv', paths=[
            HostInventoryTreePath(path='hardware.cpu.model', value='x'),
            HostInventoryTreePath(path='software.packages', value=[
                {'name': package, 'version': '1.0'} for package in packages]),
        ]).save()
    return obj


found = host('srv01', ['nessus-agent', 'bash'])
assigned_found = host('srv02', ['Nessus-Agent'])
assigned_missing = host('srv03', ['bash'])
assigned_unknown = host('srv04')
host('srv05', ['bash'])

asset = Asset(name='Nessus', match='nessus*', seats=1,
              hosts=[assigned_found, assigned_missing, assigned_unknown])
asset.save()

# Without the license feature there are no assets
check('/admin/asset/', 302)
register_feature('assets')

check('/admin/asset/', 200)
page = check(f'/admin/asset/compare/?id={asset.id}', 200).get_data(as_text=True)
for part in ('Found, not assigned', 'value="srv01"', 'srv03', 'srv04',
             'nessus-agent 1.0', 'the asset has 1 seat(s)'):
    if part not in page:
        fail(f'compare page lacks {part}')
if 'srv05' in page:
    fail('compare page lists a host without the software')

check('/admin/asset/assign/', 302, method='post', data={
    'id': str(asset.id), 'hostnames': ['srv01'],
    'csrf_token': csrf(f'/admin/asset/compare/?id={asset.id}'),
})
asset.reload()
eq(sorted(h.hostname for h in asset.hosts), ['srv01', 'srv02', 'srv03', 'srv04'],
   'hosts of the asset after assigning')

details = check(f'/admin/host/details/?id={found.id}', 200).get_data(as_text=True)
eq('Nessus' in details, True, 'the host details name the asset')

Host.objects(hostname='srv04').delete()
asset.reload()
eq(sorted(h.hostname for h in asset.hosts), ['srv01', 'srv02', 'srv03'],
   'a deleted host leaves the asset')
print('ASSETS_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestAssets(unittest.TestCase):
    """Assets and their compare with the inventory"""

    def test_compare_assign_and_details(self):
        """The compare sorts the hosts, assigning and deleting change the asset"""
        result = run_against_app(ASSETS, 'True')
        self.assertIn('ASSETS_OK', result.stdout,
                      f"\n{result.stdout[-1500:]}\n{result.stderr[-3000:]}")


if __name__ == '__main__':
    unittest.main()
