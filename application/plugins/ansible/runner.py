"""
Background runner for `ansible-playbook` invocations.

Used by the UI Run-button (subtask 1), the run_playbook rule outcome
(subtask 4), and the existing CLI. Each invocation is recorded as an
AnsibleRunStats row so users can see what ran, when, and inspect the
captured log.
"""
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from application import app, logger
from .models import AnsibleProject, AnsibleRunStats, ensure_default_project
from .run_log import log_end, log_start

MANIFEST_FILENAME = 'playbooks.yml'
LOCAL_MANIFEST_FILENAME = 'playbooks.local.yml'
INVENTORY_SPEC_FILENAME = 'syncer.inventory.yml'
DEFAULT_PROVIDER = 'ansible'
# Playbooks of the custom dir are named with this prefix, so they never
# collide with a bundled playbook of the same file name
CUSTOM_PREFIX = 'custom/'


def _ansible_dir() -> Path:
    """
    Directory containing playbooks and the inventory script. Resolution
    order:
      1. explicit config override (`ANSIBLE_DIR` / `CMDBSYNCER_ANSIBLE_DIR`)
      2. `<dirname(sys.prefix)>/ansible/` — pip-install convention where
         the venv lives inside the deployment dir
         (e.g. `/opt/cmdbsyncer/venv` → `/opt/cmdbsyncer/ansible`)
      3. `<repo>/ansible/` — source-checkout fallback, derived from the
         `application` package location

    The first existing directory wins. Pip-install layouts previously
    fell straight through to `Path(app.root_path).parent / 'ansible'`,
    which resolves to `<site-packages>/ansible/` — that directory doesn't
    exist on a normal install, so the runner reported "No playbooks
    declared" pointing at the wrong path.
    """
    override = app.config.get('ANSIBLE_DIR') or os.environ.get('CMDBSYNCER_ANSIBLE_DIR')
    if override:
        return Path(override)
    deploy_root = Path(sys.prefix).parent / 'ansible'
    if deploy_root.is_dir():
        return deploy_root
    return Path(app.root_path).parent / 'ansible'


def _custom_ansible_dir() -> Path:
    """
    Directory for the playbooks of the deployment itself, kept apart from
    the bundled ones so an update never touches them. Every playbook in it
    shows up, no manifest needed; it may hold roles, templates and an
    ansible.cfg.
    Config override `ANSIBLE_CUSTOM_DIR` / `CMDBSYNCER_ANSIBLE_CUSTOM_DIR`,
    default `ansible_custom/` next to the bundled ansible dir. A pip
    install without the bundled playbooks gets it in the deployment dir,
    next to the venv.
    """
    override = app.config.get('ANSIBLE_CUSTOM_DIR') \
        or os.environ.get('CMDBSYNCER_ANSIBLE_CUSTOM_DIR')
    if override:
        return Path(override)
    bundled = _ansible_dir()
    if bundled.is_dir():
        return bundled.parent / 'ansible_custom'
    return Path(sys.prefix).parent / 'ansible_custom'


EXAMPLE_PLAYBOOK_NAME = 'example_ping.yml'
EXAMPLE_PLAYBOOK = """\
# Example of an own playbook. Every playbook in this directory shows up on
# the Run Playbook page under Own Playbooks, named by the name of its first
# play, and in the Automatic Runs. Updates never touch this directory.
# Roles go into roles/ next to the playbooks.
- name: "Example: ping the hosts"
  hosts: all
  gather_facts: false
  tasks:
    - name: "Check the connection"
      ansible.builtin.ping:
"""


def ensure_custom_dir() -> tuple[Path, bool]:
    """
    Create the custom dir with an example playbook unless the dir exists.
    Returns the dir and whether it was created.
    """
    directory = _custom_ansible_dir()
    if directory.is_dir():
        return directory, False
    directory.mkdir(parents=True)
    (directory / EXAMPLE_PLAYBOOK_NAME).write_text(EXAMPLE_PLAYBOOK, encoding='utf-8')
    return directory, True


def _ansible_binary() -> str:
    """
    Path to `ansible-playbook`: explicit config / env override, then the one
    in the running interpreter's venv, then $PATH. The venv comes first for
    the same reason as in `_cmdbsyncer_bin` — a gunicorn worker under
    systemd runs with a PATH that omits the venv's bin dir.
    """
    override = app.config.get('ANSIBLE_PLAYBOOK_BIN') \
        or os.environ.get('CMDBSYNCER_ANSIBLE_PLAYBOOK_BIN')
    if override:
        return override
    venv_bin = Path(sys.prefix) / 'bin' / 'ansible-playbook'
    if venv_bin.is_file():
        return str(venv_bin)
    return 'ansible-playbook'


def _inventory_plugin_dir() -> str | None:
    """
    Directory that holds the `cmdbsyncer_inventory` Ansible inventory
    plugin, so we can put it on ANSIBLE_INVENTORY_PLUGINS for the run.

    The plugin ships in the `cmdbsyncer_inventory` pip package (the
    `[ansible]` extra). Ansible only discovers inventory plugins on its
    configured plugin path, so without this the spec fails to parse with
    "unknown plugin 'cmdbsyncer_inventory'" — which is why UI runs never
    produced an inventory while the CLI (a direct `cmdbsyncer ansible
    inventory` call that bypasses Ansible plugin loading) worked. Returns
    None when the package isn't installed.
    """
    try:
        import cmdbsyncer_inventory  # pylint: disable=import-outside-toplevel
    except ImportError:
        return None
    plugin_dir = os.path.join(
        os.path.dirname(cmdbsyncer_inventory.__file__), 'inventory_plugins',
    )
    return plugin_dir if os.path.isdir(plugin_dir) else None


def _python_bin() -> str:
    """
    The Python of the running app. Under mod_wsgi `sys.executable` may be
    the web server, so the interpreter of the venv (`sys.prefix`) comes first.
    """
    for name in ('python3', 'python'):
        candidate = Path(sys.prefix) / 'bin' / name
        if candidate.is_file():
            return str(candidate)
    return sys.executable or 'python3'


def _cmdbsyncer_bin(run_tmp: str) -> str:
    """
    Resolve the `cmdbsyncer` CLI the inventory plugin shells in local mode.

    The plugin defaults to a bare `cmdbsyncer` and only looks on $PATH,
    which fails when the app runs from a source checkout / container where
    no `cmdbsyncer` console script is on PATH. Resolution order: explicit
    config / env override, then the console script inside the running
    interpreter's venv, then PATH, then the repo-root wrapper that sits next
    to the `application` package (mirrors the legacy `ansible/inventory` shim).
    """
    override = app.config.get('CMDBSYNCER_BIN') or os.environ.get('CMDBSYNCER_BIN')
    if override:
        return override
    # Console script installed alongside the running interpreter (e.g.
    # `/opt/cmdbsyncer/venv/bin/cmdbsyncer`). Checked before $PATH because a
    # mod_wsgi / gunicorn worker typically runs with a PATH that omits the
    # venv's bin dir, so shutil.which() finds nothing and we would fall
    # through to the bare name — which the inventory plugin then fails to
    # spawn with "cmdbsyncer binary not found ('cmdbsyncer')".
    venv_bin = Path(sys.prefix) / 'bin' / 'cmdbsyncer'
    if venv_bin.is_file():
        return str(venv_bin)
    on_path = shutil.which('cmdbsyncer')
    if on_path:
        return on_path
    wrapper = Path(app.root_path).parent / 'cmdbsyncer'
    if wrapper.is_file():
        # The wrapper starts with `#!/usr/bin/env python3`, the Python of the
        # system, which lacks the app's packages (`No module named 'tablib'`).
        # The plugin takes one executable, so a script of the run starts the
        # wrapper with the Python of the app.
        script = os.path.join(run_tmp, 'cmdbsyncer')
        with open(script, 'w', encoding='utf-8') as file_handle:
            file_handle.write(f"#!/bin/sh\nexec {shlex.quote(_python_bin())} "
                              f"{shlex.quote(str(wrapper))} \"$@\"\n")
        os.chmod(script, 0o700)
        return script
    return 'cmdbsyncer'


def _load_manifest(path: Path) -> list[dict]:
    """Read and validate one manifest file. Missing file → empty list."""
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except yaml.YAMLError as exc:
        logger.warning("Skipping invalid playbook manifest %s: %s", path, exc)
        return []
    entries = data.get('playbooks') or []
    if not isinstance(entries, list):
        logger.warning("Manifest %s: 'playbooks' must be a list, ignoring", path)
        return []
    return entries


class _PlaybookLoader(yaml.SafeLoader):  # pylint: disable=too-many-ancestors
    """SafeLoader that reads Ansible tags like !vault as plain values."""


_PlaybookLoader.add_multi_constructor(
    '!', lambda loader, _suffix, node: loader.construct_scalar(node)
    if isinstance(node, yaml.ScalarNode) else None)

# Keys that make a list entry a play
_PLAY_KEYS = ('hosts', 'import_playbook', 'ansible.builtin.import_playbook')


def _playbook_title(path: Path) -> str | None:
    """
    The name of the first play when `path` is a playbook, else None. A
    playbook is a list of plays; vars files and other YAML are not.
    """
    try:
        data = yaml.load(path.read_text(encoding='utf-8'), Loader=_PlaybookLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("Skipping unreadable playbook %s: %s", path, exc)
        return None
    if not isinstance(data, list) or not data:
        return None
    if not all(isinstance(play, dict) and any(key in play for key in _PLAY_KEYS)
               for play in data):
        return None
    name = data[0].get('name')
    return str(name).strip() if name else path.name


def _custom_playbooks() -> "OrderedDict[str, dict]":
    """Every playbook directly in the custom dir, named `custom/<file>`."""
    directory = _custom_ansible_dir()
    catalog: "OrderedDict[str, dict]" = OrderedDict()
    if not directory.is_dir():
        return catalog
    for path in sorted(directory.iterdir()):
        if path.suffix not in ('.yml', '.yaml') or not path.is_file():
            continue
        title = _playbook_title(path)
        if title:
            catalog[CUSTOM_PREFIX + path.name] = {
                'name': title, 'inventory': DEFAULT_PROVIDER, 'path': path,
            }
    return catalog


def _manifest_entries() -> "OrderedDict[str, dict]":
    """
    The catalog as `OrderedDict[name, {'name', 'inventory', 'path'}]`: the
    bundled manifest merged with `playbooks.local.yml`, whose entries
    override bundled ones by filename, then the playbooks of the custom dir
    as `custom/<file>`. Entries pointing at missing files are dropped.
    """
    base = _ansible_dir()
    catalog: "OrderedDict[str, dict]" = OrderedDict()
    if base.is_dir():
        for manifest in (MANIFEST_FILENAME, LOCAL_MANIFEST_FILENAME):
            for entry in _load_manifest(base / manifest):
                if not isinstance(entry, dict):
                    continue
                file_name = (entry.get('file') or '').strip()
                if not file_name:
                    continue
                path = base / file_name
                if not path.is_file():
                    logger.warning("Manifest entry references missing file: %s", path)
                    continue
                catalog[file_name] = {
                    'name': (entry.get('name') or file_name).strip(),
                    'inventory': (entry.get('inventory') or DEFAULT_PROVIDER).strip(),
                    'path': path,
                }
    catalog.update(_custom_playbooks())
    return catalog


def playbook_path(playbook: str) -> Path:
    """
    The file of `playbook`, a name of the catalog. A name the catalog does
    not know is taken as a file of the bundled ansible dir.
    """
    entry = _manifest_entries().get(playbook)
    if entry is None:
        return _ansible_dir() / playbook
    return entry['path']


def available_playbooks() -> "OrderedDict[str, str]":
    """
    Return an ordered mapping of playbook filename → friendly display name,
    sourced from `playbooks.yml` (bundled) merged with `playbooks.local.yml`
    (user-managed, gitignored). Local entries override bundled entries by
    `file`; new local entries append to the end. Every playbook of the
    custom dir follows, named `custom/<file>`.
    """
    return OrderedDict((f, e['name']) for f, e in _manifest_entries().items())


def playbook_inventory_provider(playbook: str) -> str:
    """
    Return the inventory provider declared for `playbook` in the manifest,
    falling back to the default provider when no entry exists. Used by the
    runner to set CMDBSYNCER_INVENTORY_PROVIDER when invoking the
    cmdbsyncer-inventory plugin.
    """
    entry = _manifest_entries().get(playbook)
    if entry is None:
        return DEFAULT_PROVIDER
    return entry['inventory']


def _build_command(inventory_path: str, run_params: dict,
                   vars_file: str | None = None,
                   key_file: str | None = None) -> list[str]:
    """
    Assemble the ansible-playbook argv against `inventory_path` — a
    per-run cmdbsyncer-inventory spec that pins the provider for this run
    (written by `_execute`). Using a per-run spec rather than the shared
    `syncer.inventory.yml` guarantees the plugin serves the provider the
    caller selected: the plugin reads the spec's `provider:` option, and
    a shared spec with a pinned provider would otherwise ignore the
    CMDBSYNCER_INVENTORY_PROVIDER env var.

    The SSH user maps to `--user`, but only when no `vars_file` is given —
    with a password the user goes into that file too. `vars_file` is added
    as `-e @<file>` and carries the SSH login credentials, kept in a file
    rather than on the argv so the password never shows up in `ps` output.
    `key_file` is the SSH private key for the login, as `--private-key`.
    """
    cmd = [
        _ansible_binary(),
        '-i', inventory_path,
        str(playbook_path(run_params['playbook'])),
    ]
    if run_params['check_mode']:
        cmd += ['--check', '--diff']
    if run_params['target_host']:
        cmd += ['--limit', run_params['target_host']]
    if not vars_file and run_params.get('ssh_user'):
        cmd += ['--user', run_params['ssh_user']]
    if key_file:
        cmd += ['--private-key', key_file]
    if run_params['extra_vars']:
        cmd += ['-e', run_params['extra_vars']]
    if vars_file:
        cmd += ['-e', f'@{vars_file}']
    return cmd


def _write_credentials_file(directory: str, ssh_user: str | None,
                            ssh_password: str | None,
                            become_password: str | None = None) -> str:
    """
    Write the SSH login credentials as an ansible vars file (mode 0600) in
    the run's temp dir and return its path. Passing the password via a file
    (`-e @file`) instead of the command line keeps it out of the process
    list; `ansible_ssh_pass` needs `sshpass` installed on the host. The
    become (sudo) password goes into the same file.
    """
    data = {}
    if ssh_password:
        data['ansible_ssh_pass'] = ssh_password
    if become_password:
        data['ansible_become_password'] = become_password
    if ssh_user:
        data['ansible_user'] = ssh_user
    path = os.path.join(directory, 'credentials.yml')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as file_handle:
        yaml.safe_dump(data, file_handle, default_flow_style=False)
    return path


def _write_private_key_file(directory: str, key: str) -> str:
    """
    Write the SSH private key (mode 0600, ssh refuses other modes) into the
    run's temp dir and return its path. The temp dir is removed after the
    run, the key is never stored on the run record.
    """
    path = os.path.join(directory, 'ssh_private_key')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as file_handle:
        # ssh rejects a key without the final newline
        file_handle.write(key.strip() + '\n')
    return path


def _login_files(directory: str, run_params: dict) -> dict:
    """
    The files with the SSH login of the run, as keyword arguments of
    `_build_command`: the password as vars file, the private key as file.
    """
    files = {'vars_file': None, 'key_file': None}
    if run_params.get('ssh_password') or run_params.get('become_password'):
        files['vars_file'] = _write_credentials_file(
            directory, run_params.get('ssh_user'), run_params.get('ssh_password'),
            run_params.get('become_password'),
        )
    if run_params.get('ssh_private_key'):
        files['key_file'] = _write_private_key_file(directory, run_params['ssh_private_key'])
    return files


def _write_run_inventory_spec(directory: str, provider: str, mode: str,
                              cmdbsyncer_bin: str | None = None) -> str:
    """
    Write a per-run cmdbsyncer-inventory spec into `directory` and return
    its path. Keeping the canonical basename means the plugin's file
    verification behaves exactly as for the shared spec; only the
    `provider` (and, in local mode, the `cmdbsyncer_bin`) differ per run.
    """
    spec = {
        'plugin': 'cmdbsyncer_inventory',
        'mode': mode,
        'provider': provider,
    }
    # In local mode the plugin shells the cmdbsyncer CLI; pin its path so
    # it resolves even when no `cmdbsyncer` console script is on PATH.
    if mode == 'local' and cmdbsyncer_bin:
        spec['cmdbsyncer_bin'] = cmdbsyncer_bin
    spec_path = os.path.join(directory, INVENTORY_SPEC_FILENAME)
    with open(spec_path, 'w', encoding='utf-8') as file_handle:
        yaml.safe_dump(spec, file_handle, default_flow_style=False)
    return spec_path


def _apply_ssh_env(env: dict, run_tmp: str) -> None:
    """
    Point OpenSSH at a writable known_hosts file inside the run's temp dir.

    Setting $HOME (see `_execute`) covers Ansible's own scratch files but
    does not reach ssh: OpenSSH expands the `~` of `~/.ssh` and
    `known_hosts` through the passwd database, not $HOME. Under mod_wsgi /
    gunicorn the process runs as the web user, whose home (e.g.
    `/usr/share/httpd`) is not writable, so every host fails with

        Could not create directory '/usr/share/httpd/.ssh'.
        Failed to add the host to the list of known hosts

    and with a password sshpass exits 5, which Ansible reports as
    "Invalid/incorrect password" — hiding the real cause entirely.

    Host key checking is turned off because an unknown host key makes ssh
    ask a question nobody can answer in a background run (the run would
    hang or fail instead of reporting anything useful). Operator settings
    win: ANSIBLE_HOST_KEY_CHECKING is only defaulted, and our ssh options
    are appended *after* any configured ANSIBLE_SSH_EXTRA_ARGS — ssh keeps
    the first value it is given for an option, so an own
    `-o UserKnownHostsFile=...` (a persistent known_hosts) takes precedence.
    """
    env.setdefault('ANSIBLE_HOST_KEY_CHECKING', 'False')
    known_hosts = os.path.join(run_tmp, 'known_hosts')
    configured = (env.get('ANSIBLE_SSH_EXTRA_ARGS') or '').strip()
    ours = f'-o UserKnownHostsFile={known_hosts} -o StrictHostKeyChecking=no'
    env['ANSIBLE_SSH_EXTRA_ARGS'] = f'{configured} {ours}'.strip()


# user@host:port of a jump host. Neither part may start with '-', ssh
# would take it as an option.
JUMP_HOST_RE = re.compile(
    r'^(?:(?P<user>[A-Za-z0-9_][A-Za-z0-9_.-]*)@)?'
    r'(?P<host>[A-Za-z0-9][A-Za-z0-9_.-]*)(?::(?P<port>\d{1,5}))?$')


def check_jump_host(value: str | None) -> str | None:
    """The jump host `value` stripped, None when empty. Raises ValueError
    for anything but user@host:port (user and port optional)."""
    value = (value or '').strip()
    if not value:
        return None
    if not JUMP_HOST_RE.match(value):
        raise ValueError(f'Jump host must look like user@host or user@host:port, '
                         f'not {value!r}')
    return value


def _apply_jump_host(env: dict, run_tmp: str, jump_host: str,
                     key_file: str | None) -> None:
    """
    Reach the hosts of the run through `jump_host` (user@host:port).

    ProxyJump would start the ssh to the jump host without the options of
    the run: no key, and the known_hosts of the web user's home, which is
    not writable. A ProxyCommand gives that ssh the run's key and
    known_hosts. BatchMode keeps it from asking for a password: sshpass
    answers one prompt only, the one of the target host. The options go
    into the common args, which also apply to sftp and scp.
    """
    match = JUMP_HOST_RE.match(check_jump_host(jump_host) or '')
    if not match:
        raise ValueError(f'Invalid jump host {jump_host!r}')
    proxy = ['ssh', '-W', '%h:%p',
             '-o', f'UserKnownHostsFile={os.path.join(run_tmp, "known_hosts")}',
             '-o', 'StrictHostKeyChecking=no', '-o', 'BatchMode=yes']
    if match['port']:
        proxy += ['-p', match['port']]
    if match['user']:
        proxy += ['-l', match['user']]
    if key_file:
        proxy += ['-i', key_file]
    proxy.append(match['host'])
    ours = shlex.join(['-o', f'ProxyCommand={shlex.join(proxy)}'])
    configured = (env.get('ANSIBLE_SSH_COMMON_ARGS') or '').strip()
    env['ANSIBLE_SSH_COMMON_ARGS'] = f'{configured} {ours}'.strip()


def _connection_hint(log: str) -> str:
    """
    Explain an "Invalid/incorrect password" that is not one.

    sshpass reports every failure it cannot classify as a wrong password,
    and Ansible prints ssh's stderr behind that message. When that stderr
    says ssh could not write into the home directory of the user the
    application runs as, the password is a red herring — so say that in
    the log instead of sending the next reader hunting for credentials.
    Returns an empty string when the log shows no such combination.
    """
    if 'Invalid/incorrect password' not in log:
        return ''
    if not any(marker in log for marker in (
            "Could not create directory",
            "Failed to add the host to the list of known hosts",
    )):
        return ''
    return (
        "\n--- CMDBsyncer ---\n"
        "This is most likely NOT a wrong password. The ssh output above shows "
        "that ssh could not write into the home directory of the user this "
        "application runs as (no writable ~/.ssh), and sshpass reports that as "
        "'Invalid/incorrect password'. Give the process a writable home "
        "directory, or set ANSIBLE_SSH_EXTRA_ARGS with "
        "-o UserKnownHostsFile=<writable file> in its environment.\n"
    )


# Variables whose value the host preview does not show
SECRET_VAR_RE = re.compile(r'secret|passw|_pass$|_pass_|token|private_key', re.IGNORECASE)


def _inventory_binary() -> str:
    """`ansible-inventory` next to the `ansible-playbook` the runs use."""
    playbook_bin = _ansible_binary()
    if os.sep in playbook_bin:
        return str(Path(playbook_bin).with_name('ansible-inventory'))
    return 'ansible-inventory'


def _group_hosts(data: dict, group: str = 'all') -> set:
    """Every host of `group` and its child groups in `--list` output."""
    entry = data.get(group) or {}
    hosts = set(entry.get('hosts') or [])
    for child in entry.get('children') or []:
        hosts |= _group_hosts(data, child)
    return hosts


def _mask_secrets(variables: dict) -> dict:
    """The variables with the values of secrets replaced."""
    return {key: '********' if value and SECRET_VAR_RE.search(key) else value
            for key, value in variables.items()}


def inventory_hosts(provider: str, limit: str | None = None) -> list[tuple[str, dict]]:
    """
    The hosts a run with `provider` and `limit` reaches, sorted, as
    (hostname, variables) with the values of secrets masked. Asks
    `ansible-inventory` with the inventory spec and environment of a run,
    so the preview shows what the run gets. Raises RuntimeError with its
    output when it fails.
    """
    env = _base_env(provider)
    run_tmp = tempfile.mkdtemp(prefix='cmdbsyncer-inventory-')
    try:
        env['ANSIBLE_LOCAL_TEMP'] = run_tmp
        env['HOME'] = run_tmp
        spec = _write_run_inventory_spec(
            run_tmp, provider, env['CMDBSYNCER_INVENTORY_MODE'],
            cmdbsyncer_bin=_cmdbsyncer_bin(run_tmp),
        )
        cmd = [_inventory_binary(), '-i', spec, '--list']
        if limit:
            cmd += ['--limit', limit]
        try:
            proc = subprocess.run(cmd, cwd=run_tmp, env=env, capture_output=True,
                                  text=True, timeout=300, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"ansible-inventory failed: {exc}") from exc
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip()[-2000:])
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"ansible-inventory gave no JSON: {exc}") from exc
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)
    hostvars = (data.get('_meta') or {}).get('hostvars') or {}
    return [(host, _mask_secrets(hostvars.get(host) or {}))
            for host in sorted(_group_hosts(data))]


# How long a host list is kept for searching and paging through it
HOSTS_CACHE_SECONDS = 60
_hosts_cache: dict = {}
_hosts_cache_lock = threading.Lock()


def cached_inventory_hosts(provider: str, limit: str | None = None,
                           refresh: bool = False) -> list[tuple[str, dict]]:
    """
    `inventory_hosts`, kept for HOSTS_CACHE_SECONDS per provider and limit,
    so searching and paging through thousands of hosts does not ask the
    inventory again each time. `refresh` always asks it.
    """
    key = (provider, limit or '')
    with _hosts_cache_lock:
        hit = _hosts_cache.get(key)
        if hit and not refresh and time.monotonic() - hit[0] < HOSTS_CACHE_SECONDS:
            return hit[1]
    hosts = inventory_hosts(provider, limit)
    now = time.monotonic()
    with _hosts_cache_lock:
        for old in [k for k, (stamp, _) in _hosts_cache.items()
                    if now - stamp >= HOSTS_CACHE_SECONDS]:
            del _hosts_cache[old]
        _hosts_cache[key] = (now, hosts)
    return hosts


def cancel_run(stats) -> bool:
    """
    Stop a still-running playbook by signalling its process group.

    The run started ansible-playbook in its own session (see `_execute`),
    so SIGTERM to the group stops ansible-playbook and its children without
    affecting the web worker. The `_execute` thread then observes the exit
    and records the run as 'cancelled'. Returns True if a signal was sent,
    False when there is nothing to cancel (no pid / already finished /
    process already gone).
    """
    if stats.status != 'running' or not stats.pid:
        return False
    try:
        os.killpg(os.getpgid(stats.pid), signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


# A run without process yet is still preparing it, for this long at most
PREPARE_GRACE = timedelta(minutes=10)

ABORTED_NOTE = (
    "\n--- CMDBsyncer ---\n"
    "The process running this playbook ended before the playbook did, for "
    "example by a restart of the Syncer. Its result is unknown.\n"
)


def _ansible_process_alive(pid: int) -> bool:
    """
    Is `pid` still an ansible-playbook process? Where /proc exists, its
    command line has to say so, because after a restart the pid can belong
    to an unrelated process. Without /proc, any process counts.
    """
    proc_dir = Path('/proc')
    if proc_dir.is_dir():
        try:
            cmdline = (proc_dir / str(pid) / 'cmdline').read_bytes()
        except OSError:
            return False
        return b'ansible-playbook' in cmdline
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_is_orphaned(stats) -> bool:
    """
    True if a 'running' run has no process left that could end it. Runs
    of another machine are never judged, their processes are not visible
    here.
    """
    if stats.status != 'running':
        return False
    if stats.runner_host and stats.runner_host != socket.gethostname():
        return False
    if not stats.pid:
        return bool(stats.started_at) and \
            datetime.now() - stats.started_at > PREPARE_GRACE
    return not _ansible_process_alive(stats.pid)


def mark_orphaned_runs(**filters) -> int:
    """
    Give every 'running' run (narrowed by `filters`) whose process is gone
    the status 'aborted', so it does not stay running forever and a fire
    rule can start it again. Returns how many were marked.
    """
    marked = 0
    for stats in AnsibleRunStats.objects(status='running', **filters).exclude('log'):
        if not run_is_orphaned(stats):
            continue
        current = AnsibleRunStats.objects(pk=stats.pk).only('log').first()
        # Only while still running: the run's own thread may just end it
        marked += AnsibleRunStats.objects(pk=stats.pk, status='running').update(
            set__status='aborted',
            set__ended_at=datetime.now(),
            set__log=((current.log if current else '') or '') + ABORTED_NOTE,
        )
    return marked


def _read_lines(stream, captured):
    """Append every line of `stream` to `captured` until it ends"""
    for line in stream:
        captured.append(line)


def _stream_output(proc, stats) -> str:
    """
    Read the process output and persist it into `stats.log` every 1.5
    seconds, so the auto-refreshing run detail page shows progress while
    the run is still 'running'. A separate thread reads, so the lines
    before a long silent task (omd update) are saved too, not only when
    the next line comes. Returns the full captured log.
    """
    captured = []
    reader = threading.Thread(target=_read_lines, args=(proc.stdout, captured),
                              daemon=True)
    reader.start()
    saved = 0
    while reader.is_alive():
        reader.join(1.5)
        if len(captured) != saved:
            saved = len(captured)
            stats.log = ''.join(captured[:saved])
            stats.save()
    proc.wait()
    return ''.join(captured)


def _base_env(provider: str) -> dict:
    """The environment of an ansible-playbook run, before its temp dir."""
    env = os.environ.copy()
    env['CMDBSYNCER_INVENTORY_PROVIDER'] = provider
    env.setdefault('CMDBSYNCER_INVENTORY_MODE', 'local')
    # A failed inventory parse (broken/outdated inventory plugin, bad
    # provider) otherwise leaves ansible-playbook running against an
    # empty host list and exiting 0 — which we would record as a
    # successful run. Make an unparsable inventory a fatal error so the
    # process exits non-zero and the run is logged as a failure.
    env.setdefault('ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED', 'True')
    # In local mode the plugin shells the cmdbsyncer CLI, which resolves
    # its config from $CMDBSYNCER_CONFIG_DIR / cwd. Point it at the
    # deployment root (where local_config.py sits, next to ansible/) so
    # the sub-process finds the same config as the web app — mirrors the
    # legacy ansible/inventory shim. Not derived from `cwd`: a playbook of
    # the custom dir runs there, and that dir may live anywhere.
    env.setdefault('CMDBSYNCER_CONFIG_DIR', str(_ansible_dir().parent))
    # Make Ansible find the cmdbsyncer_inventory plugin regardless of
    # where the spec file lives (the run temp dir), prepending it to any
    # path the operator already configured.
    plugin_dir = _inventory_plugin_dir()
    if plugin_dir:
        configured = env.get('ANSIBLE_INVENTORY_PLUGINS')
        env['ANSIBLE_INVENTORY_PLUGINS'] = (
            f"{plugin_dir}{os.pathsep}{configured}" if configured else plugin_dir
        )
    return env


def _execute(stats_id, run_params: dict, cwd: Path, provider: str):
    """
    Run ansible-playbook to completion and update the stats row. Stdout
    and stderr are interleaved so the log reads in chronological order.

    The per-run inventory spec is written into the run's temp dir so the
    playbook is served by exactly the provider `provider` names.
    """
    with app.app_context():
        stats = AnsibleRunStats.objects(pk=stats_id).first()
        if not stats:
            return
        env = _base_env(provider)
        # Ansible writes scratch files under ``$HOME/.ansible/tmp`` and
        # respects ``ANSIBLE_LOCAL_TEMP`` for the same path. Under mod_wsgi
        # / gunicorn the process inherits the web user's $HOME (e.g.
        # ``/usr/share/httpd/`` on RHEL Apache), which is not writable and
        # makes every playbook abort with "Unable to create local
        # directories(/usr/share/httpd/.ansible/tmp): Permission denied".
        # Give each run its own temp dir, point both vars at it, and
        # clean up afterwards so we don't leak under /tmp.
        # Everything from here on in the try: whatever fails, the run ends
        # as failure and its temp dir goes, instead of staying 'running'
        run_tmp = None
        cmd = None
        hint = ''
        try:
            run_tmp = tempfile.mkdtemp(prefix='cmdbsyncer-ansible-')
            env['ANSIBLE_LOCAL_TEMP'] = run_tmp
            env['HOME'] = run_tmp
            # ANSIBLE_LOCAL_TEMP / $HOME only cover the controller-side scratch
            # dir. A task delegated to localhost (delegate_to: localhost) runs
            # over the *local* connection, whose remote_tmp still defaults to
            # ``~/.ansible/tmp`` — and that ``~`` is expanded via the passwd
            # database (the web user's non-writable home, e.g.
            # ``/usr/share/httpd``), ignoring $HOME. That makes such tasks abort
            # "Failed to create temporary directory". Pin remote_tmp to /tmp (a
            # literal path, no ``~`` to expand) so local-delegated tasks work.
            # /tmp itself rather than a directory of the run: Ansible removes
            # its ansible-tmp-* directories again, but would leave the base
            # directory behind on every host. Nothing lands in the home of the
            # login user, which file integrity checks like AIDE watch.
            env['ANSIBLE_REMOTE_TEMP'] = '/tmp'
            _apply_ssh_env(env, run_tmp)
            inventory_path = _write_run_inventory_spec(
                run_tmp, provider, env['CMDBSYNCER_INVENTORY_MODE'],
                cmdbsyncer_bin=_cmdbsyncer_bin(run_tmp),
            )
            files = _login_files(run_tmp, run_params)
            if run_params.get('jump_host'):
                _apply_jump_host(env, run_tmp, run_params['jump_host'], files['key_file'])
            cmd = _build_command(inventory_path, run_params, **files)
            log_start(stats, provider)
            proc = subprocess.Popen(  # pylint: disable=consider-using-with
                cmd,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                # Own process group/session so a cancel can signal the whole
                # ansible-playbook process tree without touching the web
                # worker (see cancel_run()).
                start_new_session=True,
            )
            stats.pid = proc.pid
            stats.save()
            captured = _stream_output(proc, stats)
            hint = _connection_hint(captured)
            stats.log = captured + hint
            stats.exit_code = proc.returncode
            # A negative return code means the process was killed by a signal
            # — that is how cancel_run() stops a run, so report it as
            # 'cancelled' rather than a generic failure.
            if proc.returncode == 0:
                stats.status = 'success'
            elif proc.returncode < 0:
                stats.status = 'cancelled'
            else:
                stats.status = 'failure'
        except FileNotFoundError as exc:
            stats.log = f"ansible-playbook not found: {exc}"
            stats.exit_code = -1
            stats.status = 'failure'
        except Exception as exc:  # pylint: disable=broad-except
            command = f"\nCommand: {shlex.join(cmd)}" if cmd else ''
            stats.log = f"Runner error: {exc}{command}"
            stats.exit_code = -1
            stats.status = 'failure'
        finally:
            if run_tmp:
                shutil.rmtree(run_tmp, ignore_errors=True)
            stats.ended_at = datetime.now()
            stats.save()
            log_end(stats, hint)


# The SSH login a run can get, see run_playbook
LOGIN_KEYS = frozenset({'ssh_user', 'ssh_password', 'ssh_private_key',
                        'become_password', 'jump_host'})


def inventory_project(provider: str):
    """The enabled Inventory Project `provider` names, None for other inventories"""
    if provider == DEFAULT_PROVIDER:
        return ensure_default_project()
    return AnsibleProject.objects(name=provider, enabled__ne=False).first()


def stored_login(provider: str) -> dict:
    """
    The SSH login stored on the Inventory Project `provider` names, as
    keyword arguments of run_playbook. An empty sudo password is the SSH
    password, as in the start dialog. Empty for other inventories.
    """
    project = inventory_project(provider)
    if project is None:
        return {}
    ssh_password = project.get_secret('ssh_password')
    stored = {
        'ssh_user': project.ssh_user,
        'ssh_password': ssh_password,
        'become_password': project.get_secret('become_password') or ssh_password,
        'ssh_private_key': project.get_secret('ssh_key'),
        'jump_host': project.jump_host,
    }
    return {key: value for key, value in stored.items() if value}


def run_playbook(playbook: str, *,  # pylint: disable=too-many-arguments
                 target_host: str | None = None,
                 extra_vars: str | None = None,
                 check_mode: bool = False,
                 provider: str | None = None,
                 source: str = 'ui',
                 triggered_by: str | None = None,
                 wait: bool = False,
                 **login) -> AnsibleRunStats:
    """
    Kick off a playbook run in a background daemon thread and return the
    AnsibleRunStats record so callers can redirect to its detail page.
    With `check_mode=True` the playbook runs as `--check --diff` (no
    changes applied; diff rendered into the log). `provider` overrides
    the manifest's `inventory:` field for this run; pass None to use the
    manifest default.

    `login` takes the keyword arguments of the SSH login, each optional:
    `ssh_user` / `ssh_password` set the SSH login for the connection.
    The password is written to a mode-0600 vars file for the run (never
    the command line) and is not stored on the run record; password auth
    needs `sshpass` on the host. `ssh_private_key` is the key itself (not a
    path), written to a mode-0600 file for the run only. `become_password`
    is the sudo password, kept in the same file as the SSH password.
    `jump_host` (user@host:port) is the host the connections go through.
    `wait=True` returns only when the run has ended, for callers like a
    cron job whose process would end the daemon thread with it.

    Caller responsibility: validate `playbook` against available_playbooks()
    before invoking — this function does no whitelist check, so passing
    untrusted input would let users run arbitrary YAML files in the ansible
    directory.
    """
    unknown = set(login) - LOGIN_KEYS
    if unknown:
        raise TypeError(f"run_playbook: unknown login arguments {sorted(unknown)}")
    # The run works in the playbook's dir, so the ansible.cfg of the
    # custom dir applies to its playbooks
    base = playbook_path(playbook).parent
    if not provider:
        provider = playbook_inventory_provider(playbook)
    # What the caller gives wins, the login stored on the project fills the rest
    login = {**stored_login(provider), **{key: value for key, value in login.items() if value}}
    stats = AnsibleRunStats(
        playbook=playbook,
        target_host=target_host or None,
        extra_vars=extra_vars or None,
        mode='check' if check_mode else 'run',
        source=source,
        triggered_by=triggered_by,
        started_at=datetime.now(),
        status='running',
        runner_host=socket.gethostname(),
    )
    stats.save()

    run_params = {
        'playbook': playbook,
        'target_host': target_host,
        'extra_vars': extra_vars,
        'check_mode': check_mode,
        **{key: login.get(key) for key in LOGIN_KEYS},
    }
    thread = threading.Thread(
        target=_execute,
        args=(stats.pk, run_params, base, provider),
        daemon=True,
        name=f'ansible-runner-{stats.pk}',
    )
    thread.start()
    if wait:
        thread.join()
        stats.reload()
    return stats
