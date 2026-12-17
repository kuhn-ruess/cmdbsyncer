"""
API Endpoints
"""
from flask import Blueprint
from flask_restx import Api

from application import app, limiter
from application.api import log_failed_object_write
from application.api.syncer import API as syncer
from application.api.objects import API as objects
from application.api.rules import API as rules
from application.api.inventory import API as ansible

API_BP = Blueprint('api', __name__)

# Rate-limit API auth failures per client IP. Only 401 responses deduct from
# the bucket, so legitimate high-volume API traffic is not throttled — only
# brute-force / credential-stuffing attempts are. Uses its own bucket
# (API_RATE_LIMIT), independent of the much stricter form-login budget
# (AUTH_RATE_LIMIT, used by /auth) — otherwise a polling monitoring agent
# whose creds are momentarily wrong can lock the whole API for an hour.
limiter.limit(
    lambda: app.config.get('API_RATE_LIMIT', '30 per minute; 300 per hour'),
    deduct_when=lambda response: response.status_code == 401,
)(API_BP)

API_BP.after_request(log_failed_object_write)


@API_BP.errorhandler(401)
def custom401(error):
    """ Custom 401 API Response """
    return {'status' : 401, 'message' : error}, 401


AUTHORIZATIONS = {
    'basicAuth' : {
        'type': 'basic',
        'description': 'API authentication over HTTPS (username / password)'
    },
    'apiToken': {
        'type': 'apiKey',
        'in': 'header',
        'name': 'Authorization',
        'description': 'Personal API token (Profile → API Tokens). Paste the '
                       'token here — with or without a leading "Bearer ".',
    },
}

PARAMS = {
}

SWAGGER_ENABLED = app.config.get("SWAGGER_ENABLED")
if not SWAGGER_ENABLED:
    PARAMS['doc'] = False

API = Api(API_BP, authorizations=AUTHORIZATIONS,
          security=['basicAuth', 'apiToken'], **PARAMS)


API.add_namespace(syncer, path='/syncer')
API.add_namespace(objects, path='/objects')
API.add_namespace(rules, path='/rules')
API.add_namespace(ansible, path='/ansible')
