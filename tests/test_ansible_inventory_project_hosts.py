"""
The conditions of an Inventory Project decide which hosts are in its
inventory, also hosts without variables; a project without conditions
serves every host.

Runs against the real app, see ``tests/web_smoke_helpers.py``.
"""

import unittest

from tests.test_web_requests_smoke import LOGIN
from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app


SNIPPET = LOGIN + '''
from application.models.host import Host
from application.modules.inventory import render_ansible_inventory
from application.modules.rule.models import CustomAttribute, FullCondition
from application.plugins.ansible.models import (AnsibleCustomVariablesRule,
                                                AnsibleProject)

for hostname, os_name in (('srv01', 'linux'), ('srv02', 'windows')):
    host = Host.get_host(hostname)
    host.update_host({'os': os_name})
    host.save()

linux = AnsibleProject(name='linux', condition_typ='all', conditions=[
    FullCondition(match_type='tag', tag_match='equal', tag='os', tag_match_negate=False,
                  value_match='equal', value='linux', value_match_negate=False),
]).save()
every = AnsibleProject(name='every').save()
# Only the project without conditions gets variables: the hosts named by
# conditions are in their inventory without any
AnsibleCustomVariablesRule(name='vars-every', enabled=True, project=every,
                           condition_typ='anyway', outcomes=[
    CustomAttribute(attribute_name='cmk_site', attribute_value='main'),
]).save()

eq(sorted(render_ansible_inventory('linux')['all']['hosts']), ['srv01'], 'linux project')
eq(render_ansible_inventory('linux', host='srv02'), False, 'srv02 in linux project')
eq(sorted(render_ansible_inventory('every')['all']['hosts']), ['srv01', 'srv02'],
   'project without conditions')
print('PROJECT_HOSTS_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class TestInventoryProjectHosts(unittest.TestCase):
    """Hosts of an Inventory Project."""

    def test_project_conditions_select_the_hosts(self):
        """Only hosts matching the conditions, all without conditions."""
        result = run_against_app(SNIPPET, False)
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn('PROJECT_HOSTS_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
