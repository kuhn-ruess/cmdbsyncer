""" Main entry """
# Flask app factory with intentional deferred imports to avoid circular imports.
# pylint: disable=wrong-import-position,import-outside-toplevel,ungrouped-imports
import atexit
import os
import sys
import logging

# ``application.cli`` / ``application.plugins_cli`` / ``application.mcp_server``
# cannot set CMDBSYNCER_CLI before this module loads — importing any of them
# triggers ``application/__init__.py`` first. Detect the CLI entry point here
# from ``sys.argv[0]`` so enterprise startup can stay quiet (no banner, no
# ECS JSON) and the web layer (Flask-Admin, blueprints, …) stays unloaded.
_CLI_ENTRYPOINTS = ('cmdbsyncer', 'cmdbsyncer-plugin', 'cmdbsyncer-mcp')
if os.path.basename(sys.argv[0] or '').removesuffix('.py') in _CLI_ENTRYPOINTS:
    os.environ.setdefault('CMDBSYNCER_CLI', '1')

# When set, skip every web-only init: blueprints, Flask-Admin views, mail,
# CSRF, rate-limiter, login manager, the per-request hook. CLI invocations
# never serve HTTP, and the ``admin.add_view(...)`` calls each scaffold a
# form via Mongo — together they account for the bulk of CLI startup time.
CLI_MODE = os.environ.get('CMDBSYNCER_CLI') == '1'
# Click's shell completion runs the CLI and reads nothing but its stdout,
# so whatever is written there ends up inside the generated completion
# script and is executed by the shell that sources it.
COMPLETION_MODE = any(key.startswith('_') and key.endswith('_COMPLETE')
                      for key in os.environ)


def _stdout_is_terminal():
    """True when a person is watching. Never raises: stdout may be any
    object by the time this runs, and a wrong guess must not abort the
    import."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False

# Pip console scripts (``cmdbsyncer …``) trigger this module via
# ``from application.cli import main`` and don't put cwd on ``sys.path``
# beforehand — but ``local_config.py``, the user ``plugins/`` package,
# ``disabled_plugins.json`` and friends all live in the deployment
# directory. We need to put the deployment directory on ``sys.path``
# *before* the ``from local_config import config`` further down runs.
# Doing this in ``application/cli.py:main()`` is too late: that function
# only executes after ``from application.cli import main`` has already
# fully imported this module — including the local_config load.
#
# Search in priority order:
#   1. ``$CMDBSYNCER_CONFIG_DIR`` — operator override (set e.g. by the
#      ansible inventory shims so ``ansible-playbook`` works from any cwd)
#   2. cwd — source checkouts running ``./cmdbsyncer …`` from the repo
#   3. parent of ``sys.prefix`` — pip layout where the venv lives
#      inside the deployment dir (``/opt/cmdbsyncer/venv`` → ``/opt/cmdbsyncer``)
#   4. ``/etc/cmdbsyncer`` — packaged-install convention
# The first candidate that actually contains ``local_config.py`` wins
# and is prepended to ``sys.path``. cwd is always injected as a fallback
# so user ``plugins/`` resolution keeps working in source checkouts even
# when local_config.py lives elsewhere.
_config_candidates = []
if _env_dir := os.environ.get("CMDBSYNCER_CONFIG_DIR"):
    _config_candidates.append(_env_dir)
_config_candidates.append(os.getcwd())
_config_candidates.append(os.path.dirname(sys.prefix))
_config_candidates.append("/etc/cmdbsyncer")
for _candidate in _config_candidates:
    if _candidate and os.path.isfile(os.path.join(_candidate, "local_config.py")):
        if _candidate not in sys.path:
            sys.path.insert(0, _candidate)
        break
if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())
# A directory named by the operator goes on the path even when it holds no
# ``local_config.py`` yet: on a container install the first boot is what
# creates that file, and ``sys self_configure`` has to be able to import it
# in the same run. An empty directory in front changes nothing otherwise —
# the import simply falls through to the next entry.
if _env_dir and _env_dir not in sys.path:
    sys.path.insert(0, _env_dir)

import importlib
import pkgutil
import warnings
from logging import config as log_config
from tablib.formats import registry as tablib_registry
import mongoengine
from sortedcontainers import SortedDict
from flask import Flask, abort, url_for, redirect
from flask_admin import Admin
from flask_admin.menu import MenuLink
from flask_login import LoginManager
from flask_mail import Mail
from flask_bootstrap import Bootstrap
from flask_mongoengine import MongoEngine
from flask_wtf.csrf import CSRFError, CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix

from application.helpers.tablib_formater import ExportObjects

warnings.filterwarnings('ignore', category=UserWarning)

tablib_registry.register('syncer_rules', ExportObjects())


from application._version import __version__ as VERSION, get_display_version

DISPLAY_VERSION = get_display_version()

from application.config import BaseConfig

CONFIG_MAP = {
    'prod': 'application.config.ProductionConfig',
    'compose': 'application.config.ComposeConfig',
    'base': 'application.config.BaseConfig',
}

app = Flask(__name__)
config_name = os.environ.get('config', 'base').lower()
if config_name not in CONFIG_MAP:
    raise RuntimeError(
        f"Unknown config '{config_name}'. Set env 'config' to one of: "
        f"{', '.join(sorted(CONFIG_MAP))}."
    )
app.config.from_object(CONFIG_MAP[config_name])
if config_name == "base":
    app.jinja_env.auto_reload = True

csrf = None
limiter = None
if not CLI_MODE:
    csrf = CSRFProtect(app)
    limiter = Limiter(
        key_func=get_remote_address,
        app=app,
        storage_uri=app.config.get('RATELIMIT_STORAGE_URI', 'memory://'),
        headers_enabled=True,
    )


## Read Build Data

# buildinfo.txt lives inside the package so it ships with the wheel; the
# pre-commit hook rewrites it on every commit so dev runs also see a fresh
# timestamp. Missing file (e.g. running from a raw checkout without the
# hook installed) is not fatal — we just expose an 'unknown' build date.
_buildinfo_path = os.path.join(app.root_path, "buildinfo.txt")
if os.path.isfile(_buildinfo_path):
    with open(_buildinfo_path, encoding="utf-8") as _buildinfo:
        for line in _buildinfo:
            stripped = line.strip()
            if not stripped or stripped.startswith('#') or '=' not in stripped:
                continue
            name, key = stripped.split('=', 1)
            app.config[name.strip()] = key.strip()
else:
    app.config.setdefault("BUILD_DATE", "unknown")

# Hook registry is always safe to import — the enterprise package itself
# is loaded later via enterprise.load_package(), after `db` exists, to
# avoid a circular import (enterprise models → application.models.* →
# `from application import db`).
from application import enterprise  # noqa: E402
from application.enterprise import run_hook as enterprise_hook  # noqa: E402


# Load local_config.py via the standard import path. ``sys.path`` already
# carries the deployment directory by now: pip console scripts are covered
# by the cwd-injection at the top of this module, source checkouts get the
# script directory from Python automatically, and mod_wsgi / gunicorn
# entries add their own dir from ``app.wsgi``. A missing file is logged
# (was a silent ``pass``) so a misplaced deployment surfaces immediately
# instead of leaving CRYPTOGRAPHY_KEY at None.
#
# This has to run *before* the logging pipeline is built below. Configuring
# logging first meant a ``LOGGING`` / ``LOG_LEVEL`` override in
# local_config.py was silently discarded — the handlers from BaseConfig
# always won, so neither a syslog target nor a log file ever received a
# single record.
_local_config_missing = False
try:
    from local_config import config
    app.config.update(config)
except ModuleNotFoundError:
    _local_config_missing = True


# Build the logging pipeline from the merged config. A malformed LOGGING
# dict in local_config.py must not stop the app from booting — fall back
# to the built-in pipeline and say why on stderr.
try:
    log_config.dictConfig(app.config['LOGGING'])
except (AttributeError, ImportError, TypeError, ValueError) as log_error:
    print(
        f"[cmdbsyncer] Invalid LOGGING config ({log_error}) — "
        "falling back to the built-in defaults",
        file=sys.stderr, flush=True,
    )
    log_config.dictConfig(BaseConfig.LOGGING)
logger = logging.getLogger('debug')

# Documented shortcut for "just make it louder" without restating the
# whole LOGGING dict. Applies to both loggers the central Log() module
# writes to.
if log_level := app.config.get('LOG_LEVEL'):
    for _logger_name in ('debug', 'syslog'):
        logging.getLogger(_logger_name).setLevel(log_level)

if _local_config_missing:
    logger.warning(
        "local_config.py not importable — sys.path=%s cwd=%s",
        sys.path, os.getcwd(),
    )


# REQUIRE_HTTPS is the single switch that controls whether the GUI's
# Secure cookie + HTTPS banner are active. Default True keeps the secure
# cookie on; admins on plain HTTP see a banner pointing at the fix.
# Setting REQUIRE_HTTPS=False in local_config.py forces
# SESSION_COOKIE_SECURE off so HTTP logins work and suppresses the banner.
if not app.config.get('REQUIRE_HTTPS'):
    app.config['SESSION_COOKIE_SECURE'] = False


# A CSRF token must not die before the session it belongs to. Flask-WTF
# defaults to one hour, counted from the moment the form was rendered, so
# a form left open longer than that was rejected with "The CSRF token has
# expired" although the user was still logged in — losing everything typed
# into it. Tie the token's life to the session length instead; an explicit
# WTF_CSRF_TIME_LIMIT in local_config.py still wins.
if 'WTF_CSRF_TIME_LIMIT' not in app.config:
    app.config['WTF_CSRF_TIME_LIMIT'] = \
        int(app.config.get('ADMIN_SESSION_HOURS') or 8) * 3600


# ProxyFix must be wired up AFTER local_config.py is loaded — TRUSTED_PROXIES
# is a deployment setting and is almost always set there, not in the base
# config. Installing it earlier read the default (0) and silently ignored the
# admin's value, so request.is_secure stayed False behind a reverse proxy
# (login HTTPS banner never cleared, API HTTPS gate never satisfied).
_trusted_proxies = int(app.config.get('TRUSTED_PROXIES', 0))
if _trusted_proxies > 0:
    # Apache/nginx reverse-proxy in front of the app. ProxyFix rewrites
    # request.scheme / request.remote_addr / request.host from the
    # X-Forwarded-* headers so request.is_secure reflects the real client
    # connection. Only enable when the app sits behind a trusted proxy —
    # leave at 0 for mod_wsgi or direct deployments, otherwise a client
    # can spoof X-Forwarded-Proto and bypass the HTTPS API-auth gate.
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=_trusted_proxies,
        x_proto=_trusted_proxies,
        x_host=_trusted_proxies,
    )


if '--debug' in sys.argv:
    logger.setLevel(logging.DEBUG)

if app.config['DEBUG']:
    logger.info('Loaded Debug Mode')

## Sentry
if app.config['SENTRY_ENABLED']:
    import sentry_sdk  # pylint: disable=import-error
    from sentry_sdk.integrations.flask import FlaskIntegration  # pylint: disable=import-error

    def filter_events(event, _hint):
        """
        Filter a list of Exception from sending to sentry
        """
        excp = event.get('exception', {})
        values = excp.get('values', [])
        if values:
            excp_type = values[0]['type']
            if excp_type in [
                    'timeout',
                ]:
                return None
        return event

    sentry_sdk.init(
        dsn=app.config['SENTRY_DSN'],
        before_send=filter_events,
        integrations=[FlaskIntegration(),
                     ],
        release=VERSION
    )

db = MongoEngine(app)

def init_db():
    """DB Init for Multiprocessing Pool"""
    mongoengine.disconnect()
    with app.app_context():
        MongoEngine(app)


# We need the db in the Module
from application.modules.log.log import Log


log = Log()

# Mail is initialized in every mode — the notification dispatcher needs
# it to deliver email channels from CLI commands too. Constructing the
# Flask-Mail instance does not open an SMTP connection.
mail = Mail(app)

if not CLI_MODE:
    from application.helpers.sates import get_changes  # noqa: E402
    from flask import request as _flask_request  # noqa: E402

    @app.before_request
    def load_before_request():
        """
        Helper to have up to date data for each request
        """
        app.config['CHANGES'] = get_changes()

    # Anything that is not one of these changes state by definition, so the
    # read-only gate below can work off the method instead of a list of
    # endpoints it would have to be kept in sync with.
    _READING_METHODS = {'GET', 'HEAD', 'OPTIONS'}

    @app.before_request
    def _enforce_readonly():
        """
        Stop a read-only user before any write reaches a view.

        Deliberately central and deny-by-default: the write surface is
        spread over Flask-Admin's own create/edit/delete views, ~20 bulk
        actions and ~30 hand-written POST endpoints, and a new view added
        later must not be able to forget the check. The buttons are hidden
        as well (see ``DefaultModelView``), so reaching this is the
        backstop, not the normal path.

        Two areas stay open because they are the user's own state rather
        than syncer data: the ``auth`` blueprint (login, logout, password,
        2FA, theme, personal API tokens) and their saved searches. A
        read-only user's API tokens are no loophole — the API applies the
        same rule, see ``application.api.require_token``.

        The REST API authenticates per request instead of through
        Flask-Login, so ``current_user`` is anonymous there and this hook
        passes those calls straight through to that check.
        """
        # pylint: disable=import-outside-toplevel
        from flask_login import current_user as _user
        from application.models.user import is_readonly
        if _flask_request.method in _READING_METHODS:
            return None
        # The user's own account and their own saved searches: personal
        # state, not syncer data. Blocking the password form in particular
        # would lock out anyone carrying ``force_password_change``.
        if _flask_request.blueprint in ('auth', 'saved_searches'):
            return None
        if not (_user.is_authenticated and is_readonly(_user)):
            return None
        abort(403, description="This account is read only and may not change data.")
        return None

    # What a user who has to change the password can still reach: the way
    # out, the form itself and the 2FA setup.
    _OPEN_WITH_FORCED_PASSWORD_CHANGE = {
        'auth.login', 'auth.logout', 'auth.change_password', 'auth.set_2fa',
        'themes.serve',
    }

    @app.before_request
    def _enforce_password_change():
        """
        Send a user with ``force_password_change`` to the password form,
        from every page and not only the start page.

        Web only: the REST API has no way to clear the flag, so service
        users and tokens would be locked out for good. A browser session
        calling it is let through for the same reason.

        Checked in this order so that static files don't load the user.
        """
        # pylint: disable=import-outside-toplevel
        from flask_login import current_user as _user
        endpoint = _flask_request.endpoint
        if (not endpoint or endpoint == 'static' or endpoint.endswith('.static')
                or endpoint in _OPEN_WITH_FORCED_PASSWORD_CHANGE
                or _flask_request.blueprint == 'api'):
            return None
        if _user.is_authenticated and _user.force_password_change:
            return redirect(url_for('auth.change_password'))
        return None

    @app.errorhandler(CSRFError)
    def _handle_csrf_error(error):
        """
        Answer a rejected CSRF check with something the user can act on.

        Flask's default is a bare 400 page without theme or navigation,
        which is what an expired form looked like: no explanation, no way
        back, and no hint that nothing was saved. The check itself runs
        before any view, so reaching this handler always means the request
        changed nothing.

        Requests that came from the page's JavaScript (the modal actions,
        the CSV preview, …) get a short JSON body instead — an HTML page
        rendered into a modal helps nobody.
        """
        # pylint: disable=import-outside-toplevel
        from flask import jsonify, render_template
        if _flask_request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'error': 'csrf', 'message': error.description}), 400
        return render_template('csrf_error.html',
                               reason=error.description,
                               referrer=_flask_request.referrer), 400

    @app.context_processor
    def _inject_pending_approvals():
        """
        Feed the navbar badge in master.html. Runs on every admin
        request, so it must be cheap and fail-soft — the count is a
        nicety, not a correctness requirement. The workflow only
        applies when the operator has nominated critical labels in
        APPROVAL_REQUIRED_LABELS, so the badge stays hidden otherwise.
        """
        # pylint: disable=import-outside-toplevel
        from flask_login import current_user as _user
        if not app.config.get('CMDB_MODE'):
            return {'pending_approval_count': 0}
        if not app.config.get('APPROVAL_REQUIRED_LABELS'):
            return {'pending_approval_count': 0}
        try:
            if not _user.is_authenticated:
                return {'pending_approval_count': 0}
            from application.views.field_approval import pending_count
            count = pending_count()
        except Exception:  # pylint: disable=broad-exception-caught
            return {'pending_approval_count': 0}
        return {
            'pending_approval_count': count,
            'pending_approval_url': '/admin/fieldapproval/',
        }

    @app.context_processor
    def _inject_readonly():
        """
        Let templates hide what a read-only user cannot do. The refusal
        itself is ``_enforce_readonly``; this only keeps buttons that would
        be turned away out of the page.
        """
        # pylint: disable=import-outside-toplevel
        from flask_login import current_user as _user
        from application.models.user import is_readonly
        try:
            return {'user_readonly': bool(_user.is_authenticated
                                          and is_readonly(_user))}
        except Exception:  # pylint: disable=broad-exception-caught
            return {'user_readonly': False}

    @app.context_processor
    def _inject_user_theme():
        """Expose the logged-in user's theme to ``_theme.html``.
        Anonymous visitors and any error path fall back to the
        default theme so the public templates (login, license)
        render the same as before. Themes that no longer exist on
        disk (e.g. an operator removed the CSS file) also fall
        back, so a stale ``user.theme`` value never 404s."""
        # pylint: disable=import-outside-toplevel
        from flask_login import current_user as _user
        from application.themes_registry import is_known
        try:
            if _user.is_authenticated:
                slug = _user.theme or 'default'
                if not is_known(slug):
                    slug = 'default'
                return {'user_theme': slug}
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        return {'user_theme': 'default'}

    @app.context_processor
    def _inject_https_warning():
        """Show a banner when HTTPS is required (default) but the
        request came in over plain HTTP. Suppressed when the admin
        explicitly opted into HTTP-only by setting REQUIRE_HTTPS=False,
        and on localhost — browsers treat http://localhost as a secure
        context and accept Secure cookies there, so login still works
        and the banner would just be noise during local development."""
        if not app.config.get('REQUIRE_HTTPS'):
            return {'show_https_warning': False}
        try:
            insecure = (
                not _flask_request.is_secure
                and _flask_request.remote_addr not in {'127.0.0.1', '::1'}
            )
        except RuntimeError:
            insecure = False
        return {'show_https_warning': insecure}

    # pylint: disable-next=import-outside-toplevel
    from application.helpers.page_title import page_title
    app.add_template_global(page_title)

    # pylint: disable-next=import-outside-toplevel
    from application.helpers.code_highlight import json_highlight
    app.add_template_filter(json_highlight)

    @app.template_filter('localtime')
    def _localtime(value, fmt='%Y-%m-%d %H:%M:%S'):
        """
        Render a stored (UTC) timestamp in the timezone of the browser
        that asked for the page: ``{{ job.last_start|localtime }}``.
        Storage stays UTC everywhere — this is presentation only.
        """
        # pylint: disable=import-outside-toplevel
        from application.helpers.timezone import format_local
        return format_local(value, fmt)

    bootstrap = Bootstrap(app)

    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'
    login_manager.login_message = False



# Jobs registered with first=True lead the command list, the rest is
# sorted by name
cron_first = set()
cron_register = SortedDict(lambda name: (name not in cron_first, name))
plugin_register = []

# All module-level names the enterprise package might transitively reach
# into (db, cron_register, plugin_register, …) exist at this point, so it
# is finally safe to import the package. configure_logging still runs
# before the bulk of the factory so an enterprise build can swap in a
# structured / JSON log pipeline before blueprint/admin registration.
enterprise.load_package()
# Plugin types that Enterprise registered via register_plugin_type() are
# now in the runtime registry. ``Account.type``'s choices were frozen at
# class-definition time (before Enterprise was importable), so refresh
# them here so the edit form dropdown and MongoEngine validation both
# accept the new idents.
from application.models.account import Account, get_account_types  # noqa: E402
# pylint: disable-next=no-member,protected-access
Account._fields['type'].choices = get_account_types()
# Structured (JSON) logging. Web/worker startup always gets it.
# ``./cmdbsyncer <command>`` runs keep their plain output by default —
# a JSON banner in front of an interactive command helps nobody — but
# imports, exports and cron runs *are* command runs, and they are the
# events a log collector actually wants. JSON_LOGGING_CLI opts them in.
#
# Not while a person is watching, though. On a terminal the JSON is
# unreadable — a stack trace arrives as one very long line — and no
# collector is reading there anyway. A cron run, a pipe or a redirect
# is not a terminal, and that is exactly where the stream belongs, so
# the same setting serves both without a second switch.
if CLI_MODE:
    JSON_FOR_THIS_RUN = bool(app.config.get('JSON_LOGGING_CLI')) and (
        # A log file of its own is never the terminal, so the
        # readability argument does not apply there: the records go to
        # the file and the person keeps the plain output in front of them.
        bool(app.config.get('JSON_LOGGING_FILE')) or not _stdout_is_terminal()
    )
else:
    JSON_FOR_THIS_RUN = True
json_stream = None
if JSON_FOR_THIS_RUN and not COMPLETION_MODE:
    json_stream = enterprise_hook('configure_logging', app, logger)
    if (CLI_MODE and json_stream is not None
            and json_stream is not sys.stderr
            and not _stdout_is_terminal()):
        # The pipeline holds the real stdout from here on — or a log file
        # of its own, which leaves stdout to print past the records. What
        # a command still prints — the retries, the timeouts, the
        # per-host results — is the detail the collector is after, so
        # route it through the pipeline as well instead of letting it
        # land unformatted between the records.
        #
        # Not with stderr as the target, where the two streams are
        # already apart, and not while a person is watching a run whose
        # records go to a file: that output is theirs to read.
        from application.modules.log.command_output import (  # noqa: E402  pylint: disable=import-outside-toplevel
            CommandOutputToLog,
        )
        sys.stdout = CommandOutputToLog(logger)
        atexit.register(sys.stdout.flush)
# Held back until here so it is a record wherever there is a pipeline to
# carry one, rather than a plain line in front of everything else.
enterprise.emit_load_status(logger if json_stream is not None else None)
if CLI_MODE:
    # Keep third-party chatter (mongoengine, urllib3, …) away from the
    # command's own output. This only filters records logged straight to
    # the root logger: propagation from the syncer's own loggers does not
    # re-check ancestor levels, so every sync entry still reaches the
    # handlers above.
    logging.getLogger().setLevel(logging.WARNING)


def _iter_enabled_plugin_modules(package):
    """Yield dotted module names of enabled plugins inside *package*."""
    from application.helpers.plugins import is_plugin_disabled
    for _, module_name, _ in pkgutil.iter_modules(
        package.__path__, package.__name__ + "."
    ):
        short_name = module_name.rsplit(".", 1)[-1]
        if is_plugin_disabled(short_name):
            logger.info("Plugin '%s' is disabled, skipping", short_name)
            continue
        yield module_name


def _plugin_packages():
    """Return the plugin packages we should walk: the bundled
    ``application.plugins`` and the optional repo-local ``plugins``."""
    import application.plugins as plugins_package
    try:
        import plugins as external_plugins_package
    except ModuleNotFoundError:
        # No custom plugins directory in the working directory — typical
        # for a fresh PyPI install before self_configure has run.
        external_plugins_package = None
    return [p for p in (external_plugins_package, plugins_package) if p is not None]


# Cached list of dotted plugin module names. Populated by
# ``_import_all_plugins`` so the web-layer doesn't have to walk the
# plugin packages with ``pkgutil.iter_modules`` a second time at startup.
_DISCOVERED_PLUGIN_MODULES = []


def _import_all_plugins():
    """Import every enabled plugin module so its side-effect registrations
    fire — Click CLI groups, sync hooks, cron entries.

    Runs in every mode: CLI commands need the Click groups, and the web
    app needs the same hooks. ``admin_views`` submodules are *not* loaded
    here; they are web-only and handled by
    ``_register_all_plugin_admin_views``.
    """
    _DISCOVERED_PLUGIN_MODULES.clear()
    for package in _plugin_packages():
        for module_name in _iter_enabled_plugin_modules(package):
            _DISCOVERED_PLUGIN_MODULES.append(module_name)
            try:
                importlib.import_module(module_name)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Failed to import plugin %s", module_name)
                if '--debug' in sys.argv:
                    raise


def _register_all_plugin_admin_views(admin_):
    for module_name in _DISCOVERED_PLUGIN_MODULES:
        admin_module_name = f"{module_name}.admin_views"
        try:
            admin_module = importlib.import_module(admin_module_name)
        except ModuleNotFoundError as exc:
            if exc.name == admin_module_name:
                continue
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                "Failed to register admin views for plugin %s", module_name
            )
            if '--debug' in sys.argv:
                raise
            continue

        register = getattr(admin_module, "register_admin_views", None)
        if callable(register):
            register(admin_)


def _add_sub_menu(admin_, menu_name, icon, parent="Settings"):
    """
    A sub menu of ``parent``, carrying an icon.

    ``add_sub_category`` creates the category without one, so the icon has
    to be attached to the menu item afterwards.
    """
    admin_.add_sub_category(name=menu_name, parent_name=parent)
    category = admin_.get_category_menu_item(menu_name)
    if category is not None:
        category.icon_type = 'fa'
        category.icon_value = icon


def _register_web_layer():  # pylint: disable=too-many-locals,too-many-statements
    """Register every blueprint, Flask-Admin view, and view-only import.

    Skipped entirely on CLI invocations (CLI_MODE) — none of this is reachable
    from a Click command, and ``admin.add_view(...)`` calls each scaffold a
    form via Mongo, which adds up to seconds of dead-weight per CLI run.
    """
    # Exposed as ``application.admin`` for symmetry with the rest of the
    # module-level web globals.
    global admin  # pylint: disable=global-statement
    from application.views.default import IndexView

    from application.auth.views import AUTH
    app.register_blueprint(AUTH)

    from application.themes_registry import init_themes, themes_blueprint
    init_themes(app)
    app.register_blueprint(themes_blueprint)

    from application.api.views import API_BP as api
    app.register_blueprint(api, url_prefix="/api/v1")
    # Intentional: every /api/v1 route authenticates per request via
    # @require_token (Basic Auth) or @require_api_role, so CSRF tokens
    # would only break external clients (CLI, MCP, Ansible inventory
    # pulls, Grafana scrapes — none of which fetch a CSRF cookie). The
    # invariant that no /api/v1/* route falls back to session auth is
    # enforced by tests/test_api_csrf_invariant.py — DO NOT remove this
    # exempt during a code review without first reading that test.
    csrf.exempt(api)

    # Give the enterprise package a chance to register its own auth-related
    # blueprints (e.g. the native OIDC client). No-op without the feature.
    enterprise_hook('register_blueprints', app)

    # Imported for side effects — registering the rule views with the
    # central registry. Symbols themselves aren't used here.
    from application.modules.rule.views import (  # noqa: F401  pylint: disable=unused-import
        FiltereModelView, RewriteAttributeView,
    )

    @app.route('/')
    def page_redirect():  # pylint: disable=unused-variable
        """Redirect to admin Panel"""
        return redirect(url_for("admin.index"))

    admin = Admin(app, name=f"cmdbsyncer {DISPLAY_VERSION}",
                  index_view=IndexView(),
                  category_icon_classes={
                      'Account': 'fa fa-user-circle',
                      'Accounts': 'fa fa-users',
                      'Ansible': 'fa fa-cogs',
                      'Checkmk': 'fa fa-heartbeat',
                      'Cronjobs': 'fa fa-clock-o',
                      'i-doit': 'fa fa-sitemap',
                      'Manage Business Intelligence': 'fa fa-sitemap',
                      'Modules': 'fa fa-puzzle-piece',
                      'Netbox': 'fa fa-database',
                      'Plugin: Dataflow': 'fa fa-arrows',
                      'Settings': 'fa fa-cog',
                      'Syncer Rules': 'fa fa-bolt',
                      'VMware': 'fa fa-server'
                  })

    #   .-- First Steps (not in the main menu — linked from the profile
    #   icon dropdown and used as the landing page while setup is open)
    from application.views.first_steps import FirstStepsView
    admin.add_view(FirstStepsView(name="First Steps", endpoint="first_steps",
                                  menu_icon_type='fa', menu_icon_value='fa-rocket'))
    #.
    #   .-- Objects
    # Hosts live in this menu too: they are one object type among the
    # others, and the top bar has no reason to carry a second entry into
    # the same collection.
    from application.models.host import Host
    from application.views.host import (
        HostArchiveView, HostModelView, ObjectModelView, TemplateModelView,
    )
    admin.add_category(name="Objects", icon_type='fa', icon_value='fa-cubes')
    admin.add_view(HostModelView(Host, name="Hosts", category="Objects",
                                 menu_icon_type='fa', menu_icon_value='fa-server'))
    admin.add_view(ObjectModelView(Host, name="Objects", endpoint="Objects",
                                   category="Objects",
                                   menu_icon_type='fa', menu_icon_value='fa-cube'))
    admin.add_view(TemplateModelView(Host, name="Templates", endpoint="Objects Templates",
                                     category="Objects",
                                     menu_icon_type='fa', menu_icon_value='fa-files-o'))
    admin.add_view(HostArchiveView(Host, name="Archive", endpoint="archive",
                                   category="Objects",
                                   menu_icon_type='fa', menu_icon_value='fa-archive'))
    from application.models.asset import Asset
    from application.views.asset import AssetView
    admin.add_view(AssetView(Asset, name="Assets", endpoint="asset", category="Objects",
                             menu_icon_type='fa', menu_icon_value='fa-certificate'))
    from application.views.data_quality import DataQualityView
    admin.add_view(DataQualityView(name="Data Quality", endpoint="data_quality",
                                   category="Objects",
                                   menu_icon_type='fa',
                                   menu_icon_value='fa-stethoscope'))
    from application.models.data_quality_check import DataQualityCheck
    from application.views.data_quality_check import DataQualityCheckView
    admin.add_view(DataQualityCheckView(DataQualityCheck, name="Data Quality Checks",
                                        endpoint="data_quality_checks",
                                        category="Objects",
                                        menu_icon_type='fa',
                                        menu_icon_value='fa-check-square-o'))
    #.
    #   .-- Global
    # Registered before the first real Modules view so "Overview" ends up at
    # the top of the menu — Flask-Admin keeps the registration order. The
    # plugins add their own overview the same way in register_admin_views.
    from application.views.module_overview import register_module_menu
    register_module_menu(admin, "Modules")

    from application.modules.custom_attributes.models import CustomAttributeRule
    from application.modules.custom_attributes.views import CustomAttributeView
    admin.add_view(CustomAttributeView(CustomAttributeRule, name="Global Custom Attributes",
                                       category="Modules",
                                       menu_icon_type='fa', menu_icon_value='fa-cog'))
    #.
    #   .-- Projects
    from application.models.project import Project
    from application.views.project import ProjectView
    admin.add_view(ProjectView(Project, name="Projects",
                               menu_icon_type='fa', menu_icon_value='fa-briefcase'))
    #.

    _register_all_plugin_admin_views(admin)

    #   .-- Modules: shared data at the bottom
    # Lookup Tables and the Secret Store serve every module, so they sit
    # below the modules, after a divider. Registered after the plugins
    # because Flask-Admin keeps the registration order.
    from application.views.menu_links import AccessMenuLink
    from application.models.lookup_table import LookupTable
    from application.views.lookup_table import LookupTableView
    from application.models.secret import Secret
    from application.views.secret import SecretView
    lookup_view = LookupTableView(LookupTable, name="Lookup Tables",
                                  category="Modules",
                                  menu_icon_type='fa', menu_icon_value='fa-table')
    secret_view = SecretView(Secret, name="Secret Store", endpoint="secret",
                             category="Modules",
                             menu_icon_type='fa', menu_icon_value='fa-lock')
    admin.add_link(AccessMenuLink(
        name='', url='#', category='Modules', class_name='dropdown-divider',
        access=lambda: lookup_view.is_accessible() or secret_view.is_accessible()))
    admin.add_view(lookup_view)
    admin.add_view(secret_view)
    #.

    #   .-- Top bar grouping
    # The bar holds three groups: the working views (Objects, Modules,
    # Projects), the read-only tools (Log, Files) and the administration
    # (Settings). A rule between them makes that visible. Each rule is
    # tied to the entries around it so it never floats next to an empty
    # group — a user without the 'log' and 'fileadmin' rights sees no
    # separator there at all.
    from application.views.menu_links import NavDivider

    def _nav_group_visible(*names):
        """True while at least one of the named top bar entries is shown."""
        return any(item.name in names and item.is_accessible() and item.is_visible()
                   for item in admin.menu())

    _work_group = ('Objects', 'Modules', 'Projects')
    _tool_group = ('Log', 'Files')

    admin.add_menu_item(NavDivider(
        access=lambda: _nav_group_visible(*_work_group)
        and _nav_group_visible(*_tool_group)))
    #.

    from application.modules.log.models import LogEntry
    from application.modules.log.views import LogView
    admin.add_view(LogView(LogEntry, name="Log",
                           menu_icon_type='fa', menu_icon_value='fa-file-text-o'))

    from application.views.fileadmin import FileAdminView
    if os.path.exists(app.config['FILEADMIN_PATH']):
        file_admin_view = FileAdminView(
            app.config['FILEADMIN_PATH'], name="Files",
            menu_icon_type='fa', menu_icon_value='fa-folder-open',
        )
        admin.add_view(file_admin_view)

    admin.add_menu_item(NavDivider(
        access=lambda: _nav_group_visible(*_work_group, *_tool_group)
        and _nav_group_visible('Settings')))

    #.
    #   .-- Settings (admin-facing tools, distinct from per-user actions)
    admin.add_category(name="Settings", icon_type='fa', icon_value='fa-cog')
    # Accounts, cronjobs and the configuration live under Settings — they
    # are configuration, not day-to-day working views, and keep the top bar
    # compact. Accounts is one entry, its child accounts stand in its list;
    # cronjobs and the configuration get their own sub menu, so Settings
    # itself stays a short list.
    from application.views.account import AccountModelView, ChildAccountModelView
    from flask_login import current_user as _menu_user

    admin.add_view(AccountModelView(Account, name="Accounts", category="Settings",
                                    menu_icon_type='fa', menu_icon_value='fa-user-circle'))
    # Not in the menu (is_visible), its pages edit the child accounts
    admin.add_view(ChildAccountModelView(Account, name="Account Overrides",
                                         endpoint='account_childs', category="Settings",
                                         menu_icon_type='fa', menu_icon_value='fa-users'))

    from application.models.cron import CronGroup, CronStats
    from application.views.cron import CronStatsView, CronGroupView
    _add_sub_menu(admin, "Cronjobs", 'fa-clock-o')
    admin.add_view(CronGroupView(CronGroup, name="Cronjob Group", category="Cronjobs",
                                 menu_icon_type='fa', menu_icon_value='fa-calendar'))
    admin.add_view(CronStatsView(CronStats, name="State Table", category="Cronjobs",
                                 menu_icon_type='fa', menu_icon_value='fa-table'))

    from application.models.config import Config
    from application.views.config import ConfigModelView
    _add_sub_menu(admin, "Configuration", 'fa-sliders')
    admin.add_view(ConfigModelView(Config, name="System Config",
                                   endpoint='config', category="Configuration",
                                   menu_icon_type='fa', menu_icon_value='fa-cogs'))
    admin.add_link(AccessMenuLink(name='Edit local_config.py', category='Configuration',
                                  endpoint='config.local_config_editor',
                                  icon_type='fa', icon_value='fa-file-code-o',
                                  access=lambda: _menu_user.is_authenticated
                                  and _menu_user.global_admin))

    # Pre-declare enterprise sub-categories so their views land in the
    # right place when register_admin_views runs. Flask-Admin creates
    # them lazily on first reference otherwise, but referenced as sub-
    # categories here gives the menu structure a predictable order.
    admin.add_sub_category(name="Security", parent_name="Settings")
    admin.add_sub_category(name="Compliance", parent_name="Settings")
    admin.add_sub_category(name="Notifications", parent_name="Settings")
    admin.add_sub_category(name="Backups", parent_name="Settings")
    from application.models.field_approval import FieldApproval
    from application.views.field_approval import FieldApprovalView
    admin.add_view(FieldApprovalView(FieldApproval,
                                     name="Critical Label Approvals",
                                     category="Settings",
                                     menu_icon_type='fa',
                                     menu_icon_value='fa-hourglass-half'))

    from application.models.user import User
    from application.views.user import UserView
    admin.add_view(UserView(User, category='Settings',
                            menu_icon_type='fa', menu_icon_value='fa-user'))

    from application.models.saved_search import SavedSearch
    from application.views.saved_search import SavedSearchView
    # Reached from the personal Profile menu (see admin/master.html); the
    # view hides itself from the category tree via is_visible().
    admin.add_view(SavedSearchView(SavedSearch, name="Saved Searches",
                                   endpoint='saved_searches',
                                   menu_icon_type='fa',
                                   menu_icon_value='fa-bookmark'))

    from application.views.license import LicenseView
    admin.add_view(LicenseView(name="License", endpoint="license", category="Settings",
                               menu_icon_type='fa', menu_icon_value='fa-id-card'))

    from application.views.ldap_login_test import LdapLoginTestView
    admin.add_view(LdapLoginTestView(name="LDAP Login", endpoint="ldap_login",
                                     category="Settings", menu_icon_type='fa',
                                     menu_icon_value='fa-stethoscope'))

    from application.models.notification_channel import NotificationChannel
    from application.views.notification_channel import NotificationChannelView
    admin.add_view(NotificationChannelView(
        NotificationChannel, name="Channels",
        category="Notifications",
        menu_icon_type='fa', menu_icon_value='fa-paper-plane'))

    from application.models.notification_rule import NotificationRule
    from application.views.notification_rule import NotificationRuleView
    admin.add_view(NotificationRuleView(
        NotificationRule, name="Rules",
        category="Notifications",
        menu_icon_type='fa', menu_icon_value='fa-filter'))

    # Give the enterprise package one chance to inject its own admin views
    # (Secrets Manager, JSON logs UI, …). No-op when no valid license is
    # installed, so community builds never expose enterprise menu entries.
    enterprise_hook('register_admin_views', admin)
    #.

    # The per-user actions (password, 2FA, theme, logout) render as an
    # icon-only profile dropdown on the right side of the navbar — see the
    # menu_links block in templates/admin/master.html. Keeping them out of
    # the category menu avoids the naming clash with the Accounts view.

    #.
    # The Commit button (with its pending-changes counter) is rendered
    # directly in templates/admin/master.html so the count can sit inside
    # the button instead of floating next to it as a separate badge.


# Plugin imports register Click CLI groups + sync hooks. Always run, even
# on CLI mode — that's the whole point of the CLI. Each plugin's
# ``admin_views`` submodule is loaded later, only when ``_register_web_layer``
# runs, since admin views are pure HTTP/UI.
_import_all_plugins()

# ``admin`` is a module attribute so ``application.admin`` always resolves —
# kept None on CLI invocations where no Flask-Admin is constructed.
admin = None  # pylint: disable=invalid-name
if not CLI_MODE:
    _register_web_layer()
