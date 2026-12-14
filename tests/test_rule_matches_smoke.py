"""
Smoke test: Where does this rule match. A Filter rule is checked against
the attributes after the rewrites of its module, a Rewrite rule against
those before.

See ``tests/web_smoke_helpers.py`` for why this needs a subprocess.
"""
import unittest

from tests.web_smoke_helpers import HAVE_MONGOMOCK, SKIP_REASON, run_against_app

SNIPPET = '''
from application.models.host import Host
from application.modules.rule.models import (
    AttributeRewriteAction, FilterAction, FullCondition)
from application.plugins.checkmk.models import (
    CheckmkFilterRule, CheckmkRewriteAttributeRule)

for name, os_name in (('srv01', 'Windows'), ('srv02', 'solaris')):
    Host(hostname=name, labels={'os': os_name}).save()

def os_is(value):
    return [FullCondition(match_type='tag', tag_match='equal', tag_match_negate=False,
                          tag='os', value_match='equal', value_match_negate=False,
                          value=value)]

rewrite = CheckmkRewriteAttributeRule(
    name='os to linux', condition_typ='all', enabled=True, sort_field=1,
    conditions=os_is('Windows'),
    outcomes=[AttributeRewriteAction(old_attribute_name='os', overwrite_name='',
                                     overwrite_value='string', new_value='linux')])
rewrite.save()
host_filter = CheckmkFilterRule(name='only linux', condition_typ='all', enabled=True,
                                sort_field=0, conditions=os_is('linux'),
                                outcomes=[FilterAction(action='ignore_hosts')])
host_filter.save()

client.post('/login', data={'login_email': 'smoke@example.com',
                            'password': 'smoke-password', 'otp': '',
                            'login_submit': 'Login', 'csrf_token': csrf('/login')})

def hits(view, rule):
    page = check(f'/admin/{view}/matches?rule_id={rule.id}', 200).get_data(as_text=True)
    return [name for name in ('srv01', 'srv02') if f'>{name}</a>' in page]

eq((hits('checkmkfilterrule', host_filter), hits('checkmkrewriteattributerule', rewrite)),
   (['srv01'], ['srv01']), 'filter after the rewrite, rewrite before it')
print('RULE_MATCHES_OK')
'''


@unittest.skipUnless(HAVE_MONGOMOCK, SKIP_REASON)
class RuleMatchesTests(unittest.TestCase):
    """Runs the snippet against the booted app."""

    def test_rule_matches(self):
        """The hosts a filter and a rewrite rule match"""
        result = run_against_app(SNIPPET, True)
        self.assertEqual(result.returncode, 0,
                         f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        self.assertIn('RULE_MATCHES_OK', result.stdout)
