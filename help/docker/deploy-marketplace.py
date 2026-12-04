#!/usr/bin/env python3
"""Check a candidate against an initialized target; --apply explicitly starts it.

Use an operator-approved fixed checker image. Do not change configuration or run
migrations concurrently. Default check never starts candidate application code;
it only runs the candidate's PHP binaries offline (-i / -tt, and fixed -n scripts
that resolve and read files) to read how they load the process environment.
"""
import argparse
import base64
import contextlib
import dataclasses
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import sys
import time
import uuid

IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}\Z')
CONTAINER_ID = re.compile(r'[0-9a-f]{64}\Z')
SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
FAILURES = {'SCHEMA_UNAVAILABLE', 'SCHEMA_INCOMPATIBLE', 'RELEASE_IDENTITY_INVALID', 'RUNTIME_NOT_READY',
            'PRODUCTION_ENVIRONMENT_REQUIRED', 'CATALOG_UNAVAILABLE', 'COMBINED_TABLES_UNAVAILABLE'}
DB_FIELDS = ('TYPE', 'DRIVER', 'HOSTNAME', 'DATABASE', 'USERNAME', 'PASSWORD', 'HOSTPORT', 'CHARSET', 'PREFIX', 'DEBUG')
# Process-level test-payment switches: Think Env reads the PHP_ form, $_ENV the bare form.
PAYMENT_TEST_KEYS = ('PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED')
# Process-level catalog settings the checker reads with think\Env, as PublicCatalogQuery does: the bare form
# through $_ENV (EGPCS: pinned for the checker, required of the candidate's FPM and CLI), the PHP_ form as
# getenv() fallback. Both forms are forwarded.
CATALOG_KEYS = ('PHP_MARKETPLACE_ENABLED', 'MARKETPLACE_ENABLED',
                'PHP_MARKETPLACE_SELF_OPERATED_MER_ID', 'MARKETPLACE_SELF_OPERATED_MER_ID')
ENV_KEYS = ({'APP_ENV', *PAYMENT_TEST_KEYS, *CATALOG_KEYS}
            | {prefix + field for prefix in ('DATABASE_', 'PHP_DATABASE_') for field in DB_FIELDS})
PROBE_TMPFS = '/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777'
PHPINFO_SCRATCH = '/tmp/phpinfo'  # on PROBE_TMPFS, discarded with the probe container
# The PHP service may mount only its configuration root and these data roots (plus /var/www/.constant).
CONFIG_ROOT = PurePosixPath('/run/application')
DATA_ROOTS = tuple(PurePosixPath(name) for name in ('/var/www/runtime', '/var/www/public/uploads', '/private',
                                                    '/tmp', '/var/tmp'))
# PHP must load php.ini and scan conf.d only from image-owned paths: a file under a mount is empty when the probe
# runs offline but present in production, where it could reset variables_order or auto_prepend code.
INI_FORBIDDEN_ROOTS = (CONFIG_ROOT, PurePosixPath('/var/www'), *DATA_ROOTS)
# The checker runs its own copy of these application files against the target and the candidate's startup gate runs
# its own: the candidate must ship the same bytes, readable by the application user (www-data, 33:33).
CANDIDATE_SOURCES = {
    'SchemaVersionGate': '/var/www/crmeb/services/marketplace/SchemaVersionGate.php',
    'SchemaVersionRuntime': '/var/www/crmeb/services/marketplace/SchemaVersionRuntime.php',
    'RefundSchemaReadiness': '/var/www/crmeb/services/marketplace/RefundSchemaReadiness.php',
    'MarketplaceCombinedCheckoutServices': '/var/www/app/services/marketplace/order/MarketplaceCombinedCheckoutServices.php',
}
MANIFEST_PATH = '/var/www/marketplace-release.json'
SOURCE_MAX_BYTES = 256 * 1024
# The image entrypoint runs as root: it chowns the data directories under `set -eu`, removes stale pid files, and
# Supervisor drops php-fpm and the workers to www-data and signals them. Dropping one of these stops the container.
ROOT_USERS = ('0', '0:0', 'root', 'root:root')
ROOT = '0:0'
ENTRYPOINT_CAPABILITIES = {'ALL', 'CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID', 'KILL'}
# Commands the entrypoint resolves through PATH (runtime-entrypoint, then docker-php-entrypoint) and Supervisor starts.
ENTRYPOINT_COMMANDS = ('runtime-entrypoint', 'docker-php-entrypoint', 'mkdir', 'chown', 'rm', 'php', 'php-fpm')
# runtime-entrypoint runs the startup gate with this absolute binary; the probes' own scripts use it too, so they
# depend neither on the service PATH nor on readlink / cat being installed.
PHP_BINARY = '/usr/local/bin/php'
# The -d flags runtime-entrypoint passes PHP_BINARY when it runs the startup gate (docker/php/runtime-entrypoint.sh).
STARTUP_GATE_FLAGS = ' -d open_basedir= -d display_errors=0 -d display_startup_errors=0 -d log_errors=0'
# Symbolic links followed per probed path before giving up, as the kernel does (ELOOP).
PATH_LINK_LIMIT = 40
# php.ini names PHP looks for in its configuration directory and, for the CLI, next to its binary.
INI_NAMES = ('php.ini', 'php-cli.ini', 'php-fpm-fcgi.ini', 'php-fpm.ini')
# Compose variables reach probe containers through a private `--env-file` (one NAME=value per line; the Docker CLI
# splits at the first '=', strips leading whitespace and skips '#' lines) and null ones as `--env=NAME`, which
# unsets the image's value. A name may hold none of those separators; a value may not hold a line break.
ENV_KEY = re.compile(r'[^\s=#\0﻿][^\s=\0﻿]*\Z')
ENV_VALUE_BREAKS = ('\n', '\r', '\0')
# cap_add / cap_drop names, passed on to root probes as --cap-add=NAME / --cap-drop=NAME.
CAPABILITY_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]*\Z')
# `php-fpm -tt` prints its effective configuration as NOTICE lines: "[name]" section heads, "\tkey = value" entries.
VARIABLES_ORDER = re.compile(r'[EGPCSegpcs]+')
FPM_NOTICE = re.compile(r'(?:\[[^\]]*\] )?NOTICE: ?(.*)')
FPM_SECTION = re.compile(r'\[([^\]]+)\]')
FPM_ENTRY = re.compile(r'\t([^\t=]+?) =(?: (.*))?')


class Rejected(Exception):
    def __init__(self, reason='RELEASE_IDENTITY_INVALID'):
        self.reason = reason if reason in FAILURES else 'SCHEMA_UNAVAILABLE'


def require(value, reason='RELEASE_IDENTITY_INVALID'):
    if not value:
        raise Rejected(reason)


def absolute_path(name):
    """An absolute, already-normalised POSIX path with no `..` component."""
    return (isinstance(name, str) and name.startswith('/') and not name.startswith('//') and '\\' not in name
            and '\0' not in name and '..' not in name.split('/') and PurePosixPath(name).as_posix() == name)


def list_entry(name):
    """One PATH / PHP_INI_SCAN_DIR entry without trailing '/' (the shell and PHP treat both spellings alike), or
    None when it is empty or mountable."""
    stripped = name.rstrip('/')
    return stripped if stripped and outside_mounts(stripped) else None


def path_list(value):
    """A ':'-separated list (PATH, PHP_INI_SCAN_DIR) of image-owned directories: no empty entry, nothing mountable."""
    return isinstance(value, str) and all(list_entry(name) for name in value.split(':'))


def list_directories(value):
    """The normalised directories of a list path_list accepted, in search order."""
    return [list_entry(name) for name in value.split(':')]


def outside_mounts(name):
    """An absolute, normalised path that neither lies under nor contains a root the PHP service may mount."""
    if not absolute_path(name):
        return False
    target = PurePosixPath(name)
    return not any(target.is_relative_to(root) or root.is_relative_to(target) for root in INI_FORBIDDEN_ROOTS)


def pattern_outside_mounts(pattern):
    """An absolute, normalised include pattern none of whose possible matches lies under or contains a mountable
    root. Components are compared depth by depth; a bracket expression counts as matching anything, since a root
    absent from the image is never listed by the probe yet appears once mounted."""
    if not absolute_path(pattern):
        return False
    parts = PurePosixPath(pattern).parts[1:]
    return not any(all('[' in part or fnmatch.fnmatchcase(name, part) for name, part in zip(root.parts[1:], parts))
                   for root in INI_FORBIDDEN_ROOTS)


def invoke(argv, *, data=None, limit=8 * 1024 * 1024, timeout=300):
    """Capture bounded bytes in memory; never emit command/environment/stderr. The Docker CLI always runs with the
    operator's own environment: service values never reach it (DOCKER_HOST / DOCKER_CONTEXT would redirect it)."""
    result, errors = bytearray(), bytearray()
    process = subprocess.Popen(argv, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    streams = {process.stdout: (result, limit), process.stderr: (errors, 4096)}
    try:
        for stream in streams:
            os.set_blocking(stream.fileno(), False)
        if data is not None:
            try:
                process.stdin.write(data)
                process.stdin.close()
            except BrokenPipeError:
                pass
        deadline = time.monotonic() + timeout
        while streams or process.poll() is None:
            require(time.monotonic() < deadline, 'SCHEMA_UNAVAILABLE')
            progress = False
            for stream, (target, maximum) in list(streams.items()):
                try:
                    chunk = os.read(stream.fileno(), min(8192, maximum - len(target) + 1))
                except BlockingIOError:
                    continue
                progress = True
                if not chunk:
                    del streams[stream]
                    continue
                require(len(target) + len(chunk) <= maximum, 'SCHEMA_UNAVAILABLE')
                target.extend(chunk)
            if not progress:
                time.sleep(0.02)
        code = process.wait()
    finally:
        # Only terminate the local CLI on overflow/timeout; never stop a container.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    if code:
        reason = errors.decode('utf-8', 'replace').strip()
        raise Rejected(reason if reason in FAILURES else 'SCHEMA_UNAVAILABLE')
    return bytes(result)


def decode(raw):
    return json.loads(raw.decode('utf-8'))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def inspect_image(docker, reference):
    require(isinstance(reference, str) and reference and not reference.startswith('-'))
    rows = decode(invoke([docker, 'image', 'inspect', reference]))
    require(isinstance(rows, list) and len(rows) == 1 and IMAGE_ID.fullmatch(rows[0].get('Id', '')))
    return rows[0]


def cleanup_container(docker, container, image_id, ownership):
    """Remove only this invocation's exact stopped helper; retain ambiguous state."""
    require(isinstance(container, str) and CONTAINER_ID.fullmatch(container))
    rows = decode(invoke([docker, 'container', 'inspect', container]))
    require(isinstance(rows, list) and len(rows) == 1)
    current = rows[0]
    state = current.get('State', {})
    require(current.get('Id') == container and current.get('Image') == image_id
            and current.get('Config', {}).get('Labels', {}).get('marketplace.pre-up.owner') == ownership
            and state.get('Status') in ('created', 'exited') and state.get('Running') is False
            and state.get('Paused') is False and state.get('Restarting') is False)
    invoke([docker, 'rm', '-v', container], limit=1024)


def compose_command(args):
    command = [args.docker, 'compose', '--env-file', str(args.env_file)]
    if args.project_name:
        command += ['--project-name', args.project_name]
    for path in args.compose_file:
        command += ['--file', str(path)]
    return command


def read_compose(args):
    value = decode(invoke(compose_command(args) + ['config', '--format', 'json']))
    require(isinstance(value, dict) and isinstance(value.get('services'), dict))
    require(args.php_service != args.nginx_service and args.php_service in value['services']
            and args.nginx_service in value['services'])
    return value


def target_inputs(args, compose):
    service = compose['services'][args.php_service]
    require(not any(service.get(key) for key in ('network_mode', 'configs', 'secrets', 'extra_hosts', 'dns', 'dns_search', 'dns_opt')))
    # The image's entrypoint runs the startup check and Supervisor starts php-fpm with image-owned configuration.
    # Only an absent or null key keeps them; [] or '' is an explicit override that drops them.
    require(all(service.get(key) is None for key in ('entrypoint', 'command')), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    # Inherited mounts bypass the target whitelist below.
    require(not service.get('volumes_from'), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    # The image entrypoint runs as root (require_image_environment checks the user in force), Supervisor writes its
    # pid and socket under /var/run. A non-root user, a dropped capability the entrypoint uses or a read-only root
    # stop the container before any worker starts; root spelled explicitly and unrelated dropped capabilities are
    # equivalent (a chrooting FPM pool also needs SYS_CHROOT, checked against the probed pools).
    require(service.get('user') is None or service.get('user') in ROOT_USERS, 'PRODUCTION_ENVIRONMENT_REQUIRED')
    # Root probes run with the service's own cap_add / cap_drop, so the names must pass through argv intact.
    added, dropped = service.get('cap_add') or [], service.get('cap_drop') or []
    require(all(isinstance(names, list) and all(isinstance(name, str) and CAPABILITY_NAME.fullmatch(name)
                                                for name in names) for names in (added, dropped))
            and not {capability(name) for name in dropped} & ENTRYPOINT_CAPABILITIES
            and not service.get('read_only'), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    mounts = service.get('volumes', [])
    require(isinstance(mounts, list) and all(isinstance(item, dict) for item in mounts))
    tmpfs = service.get('tmpfs', [])
    require(isinstance(tmpfs, list) and all(isinstance(item, str) for item in tmpfs))
    candidates = [item for item in mounts if item.get('target') in
                  ('/run/application', '/run/application/.env', '/var/www/.env')]
    require(len(candidates) == 1)
    mount = candidates[0]
    # Everything except known data paths and the one selected configuration mount stays image-backed:
    # application code/manifest, and PHP, PHP-FPM, Supervisor and loader configuration. The image's FPM pool
    # sets clear_env = no, so a mounted pool file with env[APP_ENV] would replace the checked environment.
    for item in [*mounts, *({'target': name.split(':', 1)[0]} for name in tmpfs)]:
        name = item.get('target')
        require(absolute_path(name))
        target = PurePosixPath(name)
        if item is mount:
            continue
        require(not (target.is_relative_to(CONFIG_ROOT) or CONFIG_ROOT.is_relative_to(target)))
        require(target == PurePosixPath('/var/www/.constant') or any(target.is_relative_to(root) for root in DATA_ROOTS))
    nginx = compose['services'][args.nginx_service]
    require(not any(nginx.get(key) for key in ('configs', 'secrets')))
    nginx_mounts = nginx.get('volumes', [])
    require(isinstance(nginx_mounts, list) and all(isinstance(item, dict) for item in nginx_mounts))
    nginx_tmpfs = nginx.get('tmpfs', [])
    require(isinstance(nginx_tmpfs, list) and all(isinstance(item, str) for item in nginx_tmpfs))
    public_root, nginx_root = PurePosixPath('/var/www/public'), PurePosixPath('/etc/nginx')
    uploads_root = public_root / 'uploads'
    for item in [*nginx_mounts, *({'target': name.split(':', 1)[0]} for name in nginx_tmpfs)]:
        name = item.get('target')
        require(absolute_path(name))
        target = PurePosixPath(name)
        require(not (target.is_relative_to(nginx_root) or nginx_root.is_relative_to(target)))
        if target.is_relative_to(public_root) or public_root.is_relative_to(target):
            require(target.is_relative_to(uploads_root))
    source, kind = mount.get('source'), mount.get('type')
    require(kind in ('bind', 'volume') and isinstance(source, str) and source)
    if kind == 'volume':
        definition = compose.get('volumes', {}).get(source)
        require(isinstance(definition, dict) and isinstance(definition.get('name'), str))
        source = definition['name']
        existing = decode(invoke([args.docker, 'volume', 'inspect', source]))
        require(len(existing) == 1 and existing[0].get('Name') == source)
        require(not mount.get('volume', {}).get('subpath'))
    else:
        require(Path(source).is_absolute())
        require(Path(source).is_dir() if mount['target'] == '/run/application' else Path(source).is_file())
    require(',' not in source and '\n' not in source and '\r' not in source)
    destination = '/run/application' if mount['target'] == '/run/application' else '/run/application/.env'
    config_mount = f'type={kind},source={source},target={destination},readonly'
    if kind == 'volume':
        config_mount += ',volume-nocopy'
    selected = service.get('networks')
    require(isinstance(selected, dict) and selected)
    networks = []
    for key in selected:
        definition = compose.get('networks', {}).get(key)
        require(isinstance(definition, dict) and isinstance(definition.get('name'), str))
        name = definition['name']
        rows = decode(invoke([args.docker, 'network', 'inspect', name]))
        require(len(rows) == 1 and rows[0].get('Name') == name and CONTAINER_ID.fullmatch(rows[0].get('Id', '')))
        networks.append(rows[0]['Id'])
    require(len(set(networks)) == len(networks))
    environment = service.get('environment', {})
    require(isinstance(environment, dict) and all(isinstance(key, str) and (value is None or isinstance(value, str))
                                               for key, value in environment.items()))
    # PHPRC / LD_* would load PHP ini files or shared objects from outside the image into every PHP process.
    # PATH and PHP_INI_SCAN_DIR may only name image-owned directories; require_image_environment then requires
    # the same values the probed image uses. Every name and value must survive the probes' env-file intact.
    for key, value in environment.items():
        require(ENV_KEY.fullmatch(key), 'PRODUCTION_ENVIRONMENT_REQUIRED')
        if value is None:
            continue
        require(env_value(value), 'PRODUCTION_ENVIRONMENT_REQUIRED')
        require(key != 'PHPRC' and not key.startswith('LD_'), 'PRODUCTION_ENVIRONMENT_REQUIRED')
        if key in ('PATH', 'PHP_INI_SCAN_DIR'):
            require(path_list(value), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    return config_mount, networks, environment


def capability(name):
    name = name.upper()
    return name[4:] if name.startswith('CAP_') else name


def env_value(value):
    """A value one env-file line carries intact: no line break or NUL, encodable as UTF-8."""
    if not isinstance(value, str) or any(mark in value for mark in ENV_VALUE_BREAKS):
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


@dataclasses.dataclass(frozen=True)
class ProbeSettings:
    """How root probes reproduce the service: its env-file and unset names (for PHP and php-fpm runs) and its own
    cap_add / cap_drop. 33:33 probes always drop every capability."""
    env_file: str = None
    unset: tuple = ()
    root_capabilities: tuple = ('--cap-drop=ALL',)

    def environment_arguments(self):
        return [*(['--env-file', self.env_file] if self.env_file else []), *(f'--env={key}' for key in self.unset)]


def info_probe_command(binary, flags=''):
    """`binary flags -i` filtered in the container by PHPINFO_FILTER. The raw output goes to a file on the probe's
    private /tmp tmpfs first: a pipe would report only the filter's exit status (a PHP that prints phpinfo and then
    fails would pass), and a shell variable could already be exported by the service environment, sending the whole
    phpinfo text into the filter's environment."""
    return (f'{shlex.quote(binary)}{flags} -i >{PHPINFO_SCRATCH} 2>/dev/null || exit 1; '
            f'{php_script(PHPINFO_FILTER)} <{PHPINFO_SCRATCH}')


@contextlib.contextmanager
def environment_file(variables):
    """A private, owner-only env-file of NAME=value lines for `docker create --env-file`, removed on exit: no value
    enters argv or the Docker CLI's own environment."""
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    require(all(ENV_KEY.fullmatch(key) and env_value(value) for key, value in variables.items()), reason)
    text = ''.join(f'{key}={value}\n' for key, value in variables.items()).encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='marketplace-env-') as folder:
        name = os.path.join(folder, 'service.env')
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(text)
        try:
            yield name
        finally:
            os.remove(name)


def unset_names(service_environment):
    """Compose names set to null, passed as `--env=NAME` so the probe unsets the image's value as Compose does. The
    Docker CLI would forward a local variable of that name instead (case-insensitively on Windows): fail closed."""
    names = tuple(sorted(key for key, value in service_environment.items() if value is None))
    local = {key.upper() if sys.platform == 'win32' else key for key in os.environ}
    require(not any((key.upper() if sys.platform == 'win32' else key) in local for key in names),
            'PRODUCTION_ENVIRONMENT_REQUIRED')
    return names


def root_capabilities(service):
    """The service's own capability flags, in Compose order (Docker applies cap_add, then cap_drop)."""
    return (*(f'--cap-add={name}' for name in service.get('cap_add') or []),
            *(f'--cap-drop={name}' for name in service.get('cap_drop') or []))


def image_variables(image):
    values = {}
    for entry in image.get('Config', {}).get('Env', []) or []:
        require(isinstance(entry, str) and '=' in entry)
        key, value = entry.split('=', 1)
        values[key] = value
    return values


def require_image_environment(image, service_environment, service_user=None):
    """The service must run as root with the probed image's own PATH and image-owned ini scan directories; returns
    the PHP_INI_SCAN_DIR in force (None when unset), which the probes pass to PHP and confirm PHP reports, and the
    PATH directories in search order.

    PHPRC / LD_* set by the image fail closed whatever Compose sets: the probes run without mounts, so a value
    pointing into a data volume finds nothing there yet loads in production. The identity in force is the Compose
    user when set (target_inputs allows only root), else the image's. Compose may only repeat the image's PATH (null
    would unset it); a Compose PHP_INI_SCAN_DIR replaces the image's, and null cannot unset an image value."""
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    values = image_variables(image)
    require(not any(key == 'PHPRC' or key.startswith('LD_') for key in values), reason)
    user = service_user if service_user is not None else (image.get('Config', {}).get('User') or '0')
    require(user in ROOT_USERS, reason)
    require(path_list(values.get('PATH')) and service_environment.get('PATH', values['PATH']) == values['PATH'], reason)
    scan_dir = service_environment.get('PHP_INI_SCAN_DIR')
    if scan_dir is None:
        require('PHP_INI_SCAN_DIR' not in service_environment or 'PHP_INI_SCAN_DIR' not in values, reason)
        scan_dir = values.get('PHP_INI_SCAN_DIR')
    require(scan_dir is None or path_list(scan_dir), reason)
    return scan_dir, list_directories(values['PATH'])


def effective_environment(image, service_environment):
    values = image_variables(image)
    for key, value in service_environment.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    # Think Env loads DATABASE_* from $_ENV and falls back to PHP_DATABASE_*.
    # Candidate PATH/LD_*/PHPRC/PHP_INI_SCAN_DIR never enter checker execution.
    return {key: value for key, value in values.items() if key in ENV_KEYS}


def require_production_environment(environment):
    """The release entry only starts production targets; test payment must be off in the process environment.

    The application compares raw getenv('APP_ENV') exactly, so no normalisation is applied here either.
    The mounted .env is re-checked by the trusted checker with the application's own Env rules.
    """
    require(environment.get('APP_ENV') == 'production', 'PRODUCTION_ENVIRONMENT_REQUIRED')
    for key in PAYMENT_TEST_KEYS:
        require(environment.get(key, 'false') == 'false', 'PRODUCTION_ENVIRONMENT_REQUIRED')


def probe_image(docker, image_id, user, command, settings=ProbeSettings(), environment=False):
    """Run one fixed shell command from the candidate image as `user`: no network, mounts or log copy (the daemon's
    log driver never sees the output). Root probes carry the service's own capability flags, 33:33 probes none.
    With `environment`, the container gets the service's env-file and unset names (php.ini and FPM configuration may
    expand them): no value enters argv or the Docker CLI's environment."""
    container = None
    ownership = 'probe-' + uuid.uuid4().hex
    capabilities = settings.root_capabilities if user == ROOT else ('--cap-drop=ALL',)
    argv = [docker, 'create', '--pull=never', '--network=none', '--log-driver=none', '--name', 'marketplace-' + ownership,
            '--label', 'marketplace.pre-up.owner=' + ownership, '--read-only', *capabilities,
            '--security-opt=no-new-privileges:true', '--tmpfs', PROBE_TMPFS, '--user', user,
            *(settings.environment_arguments() if environment else ())]
    try:
        container = invoke(argv + ['--entrypoint', '/bin/sh', image_id, '-c', command], limit=1024).decode().strip()
        require(CONTAINER_ID.fullmatch(container))
        return invoke([docker, 'start', '--attach', container], limit=1024 * 1024).decode('utf-8', 'replace')
    finally:
        if container is not None and CONTAINER_ID.fullmatch(container):
            cleanup_container(docker, container, image_id, ownership)


# phpinfo text ends its configuration part where the process environment starts; nothing from there on is read.
PHPINFO_STOP = ('Environment', 'PHP Variables')
PHPINFO_FIELDS = ('Server API', 'Configuration File (php.ini) Path', 'Loaded Configuration File',
                  'Scan this dir for additional .ini files', 'variables_order', 'PDO drivers')

# Runs inside the probe on `-i` output (STDIN) so only what the checks read leaves the container: it stops at the
# first PHPINFO_STOP line, keeps blank lines, section headings (a line without " => " between blank lines) and the
# PHPINFO_FIELDS lines whole, prints every other "name => value" line as "name => " and drops continuation lines.
PHPINFO_FILTER = r"""
$stop = __STOP__;
$keep = __FIELDS__;
$lines = [];
while (($line = fgets(STDIN)) !== false) {
    $line = rtrim($line, "\n");
    if (in_array($line, $stop, true)) { break; }
    $lines[] = $line;
}
foreach ($lines as $index => $line) {
    if ($line === '') { echo "\n"; continue; }
    $at = strpos($line, ' => ');
    if ($at !== false) {
        $name = substr($line, 0, $at);
        echo in_array($name, $keep, true) ? $line : $name . ' => ', "\n";
        continue;
    }
    if (($index === 0 || $lines[$index - 1] === '') && ($index + 1 === count($lines) || $lines[$index + 1] === '')) {
        echo $line, "\n";
    }
}
""".replace('__STOP__', json.dumps(PHPINFO_STOP)).replace('__FIELDS__', json.dumps(PHPINFO_FIELDS))


def phpinfo_sections(text):
    """phpinfo text up to the first PHPINFO_STOP line, as {heading: [lines]}; '' holds the lines before the first
    heading (Server API and the php.ini paths). A heading is a line without " => " between blank lines."""
    lines = text.split('\n')
    for index, line in enumerate(lines):
        if line in PHPINFO_STOP:
            lines = lines[:index]
            break
    sections, current = {'': []}, ''
    for index, line in enumerate(lines):
        if not line:
            continue
        if (' => ' not in line and (index == 0 or not lines[index - 1])
                and (index + 1 == len(lines) or not lines[index + 1])):
            current = line
            sections.setdefault(current, [])
            continue
        sections[current].append(line)
    return sections


def phpinfo_field(sections, section, name):
    """The one value of `name` in `section`; a missing or repeated field fails closed."""
    values = [line[len(name) + 4:] for line in sections.get(section, ()) if line.startswith(name + ' => ')]
    require(len(values) == 1, 'PRODUCTION_ENVIRONMENT_REQUIRED')
    return values[0]


def registers(order, required):
    """PHP fills a superglobal only when its letter is in variables_order (either case); phpinfo prints an
    empty order as "no value". $_ENV (E) carries the checked keys, $_SERVER (S) the request data ThinkPHP
    routes on and the argv its console parses; FPM requests also need $_GET / $_POST / $_COOKIE."""
    return VARIABLES_ORDER.fullmatch(order) is not None and set(required) <= set(order.upper())


def fpm_pools(dump):
    """Parse `php-fpm -tt` output into {pool: {key: {values}}}; any line it cannot place fails closed."""
    pools, current = {}, None
    for line in dump.splitlines():
        if not line.strip():
            continue
        notice = FPM_NOTICE.fullmatch(line)
        require(notice, 'PRODUCTION_ENVIRONMENT_REQUIRED')
        body = notice.group(1)
        if not body.strip() or (body.startswith('configuration file ') and body.endswith(' test is successful')):
            continue
        section = FPM_SECTION.fullmatch(body)
        if section:
            current = pools.setdefault(section.group(1), {})
            continue
        entry = FPM_ENTRY.fullmatch(body)
        require(entry and current is not None, 'PRODUCTION_ENVIRONMENT_REQUIRED')
        current.setdefault(entry.group(1), set()).add(entry.group(2) or '')
    pools.pop('global', None)
    return pools


def php_script(source, *arguments):
    """A probe command running `source` with the image's absolute PHP binary and no ini file. Each argument is
    passed base64-encoded (no shell quoting applies to it) and decoded back into $argv before `source` runs."""
    encoded = base64.b64encode((PHP_ARGUMENTS + source).encode()).decode()
    quoted = ''.join(f" '{base64.b64encode(argument.encode()).decode()}'" for argument in arguments)
    return f"exec {PHP_BINARY} -n -r 'eval(base64_decode(\"{encoded}\"));' --{quoted}"


PHP_ARGUMENTS = r"""
$argv = array_merge([$argv[0]], array_map(fn($value) => base64_decode($value, true), array_slice($argv, 1)));
"""

# expand() lists what an absolute glob pattern names, as glob() does, one component at a time: each component with
# *?[ is matched against the directory's entries (fnmatch, a leading '.' only explicitly). It returns the
# intermediate paths considered, each as [path, the pattern's remaining components], the final matches that exist
# (links included) and every final path considered, or false when a directory it must list cannot be listed.
PATH_MATCHER = r"""
function expand($pattern) {
    $parts = array_values(array_filter(explode('/', $pattern), 'strlen'));
    $bases = [''];
    $intermediates = [];
    $count = 0;
    foreach ($parts as $index => $part) {
        $next = [];
        foreach ($bases as $base) {
            if (strpbrk($part, '*?[') === false) { $next[] = $base . '/' . $part; continue; }
            $names = @scandir($base === '' ? '/' : $base);
            if ($names === false) { return false; }
            foreach ($names as $name) {
                if ($name !== '.' && $name !== '..' && fnmatch($part, $name, FNM_PERIOD)) { $next[] = $base . '/' . $name; }
            }
        }
        sort($next);
        $count += count($next);
        if ($count > 4096) { return false; }
        if ($index === count($parts) - 1) {
            return [$intermediates, array_values(array_filter($next, fn($name) => is_link($name) || file_exists($name))),
                    $next];
        }
        $rest = implode('/', array_slice($parts, $index + 1));
        foreach ($next as $name) { $intermediates[] = [$name, $rest]; }
        $bases = array_values(array_filter($next, 'is_dir'));
    }
    return false;
}
"""

# Walks php-fpm's include= chain from the main configuration file, printing each file read ("FILE <json>"), each
# include pattern ("INCLUDE <json>"), then "END"; "!" marks anything it cannot follow. FPM skips matched directories.
FPM_INCLUDE_WALKER = PATH_MATCHER + r"""
$queue = [$argv[1]];
$seen = [];
while ($queue) {
    $file = array_shift($queue);
    if (isset($seen[$file])) { continue; }
    $seen[$file] = true;
    if (count($seen) > 256) { echo "!\n"; exit(0); }
    echo 'FILE ', json_encode($file, JSON_UNESCAPED_SLASHES), "\n";
    $text = @file_get_contents($file);
    if ($text === false) { echo "!\n"; exit(0); }
    foreach (preg_split('/\r\n|\n|\r/', $text) as $line) {
        if (!preg_match('/^\s*include\s*=/i', $line)) { continue; }
        if (!preg_match('#^\s*include\s*=\s*("?)(/[^"\s;$]+)\1\s*(;.*)?$#i', $line, $match)) {
            echo "!\n"; exit(0);
        }
        echo 'INCLUDE ', json_encode($match[2], JSON_UNESCAPED_SLASHES), "\n";
        $found = expand($match[2]);
        if ($found === false) { echo "!\n"; exit(0); }
        foreach ($found[1] as $name) { if (!is_dir($name)) { $queue[] = $name; } }
    }
}
echo "END\n";
"""

# Resolves paths one component at a time as the kernel does, printing "V <json>" for every component visited
# (each one a symbolic link leads through included) and "R <json>" for each resolved path. A missing component is
# absent only when its parent lists without it (or the parent is not a directory); the rest of the path is then
# visited as it would be once created. Argument kinds: "P<path>" one path; "B<binary>" the binary, then each php.ini
# name next to it as spelt and as resolved; "S<dir>" an ini scan directory, then each *.ini entry (hidden ones
# too, as PHP scans); "G<pattern>" each intermediate directory expand() considers, visited only and reported as
# "I <json>" (its resolved path joined with the pattern's remaining components), then every final path it
# considers. "D <index>" closes each argument, "END" the run; "!" marks a link it cannot read, too many links, or a
# directory it cannot list.
PATH_WALKER = PATH_MATCHER + r"""
function record($kind, $path) { echo $kind, ' ', json_encode($path, JSON_UNESCAPED_SLASHES), "\n"; }
function walk($path, $final = true) {
    $todo = array_values(array_filter(explode('/', $path), 'strlen'));
    $done = '';
    $links = 0;
    $absent = false;
    while ($todo) {
        $part = array_shift($todo);
        if ($part === '.') { continue; }
        if ($part === '..') { $done = $done === '' ? '' : substr($done, 0, strrpos($done, '/')); continue; }
        $next = $done . '/' . $part;
        record('V', $next);
        if (!$absent) {
            $status = @lstat($next);
            if ($status === false) {
                $parent = $done === '' ? '/' : $done;
                $names = @scandir($parent);
                if ($names === false ? is_dir($parent) : in_array($part, $names, true)) { echo "!\n"; return false; }
                $absent = true;
            } elseif (($status['mode'] & 0170000) === 0120000) {
                $target = @readlink($next);
                if (++$links > __LIMIT__ || $target === false) { echo "!\n"; return false; }
                if ($target !== '' && $target[0] === '/') { $done = ''; }
                $todo = array_merge(array_values(array_filter(explode('/', $target), 'strlen')), $todo);
                continue;
            }
        }
        $done = $next;
    }
    $resolved = $done === '' ? '/' : $done;
    if ($final) { record('R', $resolved); }
    return $resolved;
}
foreach (array_slice($argv, 1) as $index => $argument) {
    $kind = substr($argument, 0, 1);
    $value = substr($argument, 1);
    if ($kind === 'P') {
        if (walk($value) === false) { exit(0); }
    } elseif ($kind === 'B') {
        $real = walk($value);
        if ($real === false) { exit(0); }
        foreach ([dirname($value), dirname($real)] as $directory) {
            foreach (__INI_NAMES__ as $name) { if (walk($directory . '/' . $name) === false) { exit(0); } }
        }
    } elseif ($kind === 'S') {
        if (walk($value) === false) { exit(0); }
        $names = @scandir($value);
        if ($names === false && (is_link($value) || file_exists($value))) { echo "!\n"; exit(0); }
        foreach ($names ?: [] as $name) {
            if ($name !== '.' && $name !== '..' && substr($name, -4) === '.ini' && walk($value . '/' . $name) === false) {
                exit(0);
            }
        }
    } elseif ($kind === 'G') {
        $found = expand($value);
        if ($found === false) { echo "!\n"; exit(0); }
        foreach ($found[0] as [$name, $rest]) {
            $real = walk($name, false);
            if ($real === false) { exit(0); }
            record('I', ($real === '/' ? '' : $real) . '/' . $rest);
        }
        foreach ($found[2] as $name) { if (walk($name) === false) { exit(0); } }
    } else {
        echo "!\n"; exit(0);
    }
    echo "D $index\n";
}
echo "END\n";
""".replace('__LIMIT__', str(PATH_LINK_LIMIT)).replace('__INI_NAMES__', json.dumps(INI_NAMES))

# Run as the application user: prints each argument's real path ("!" when it cannot be resolved), then READABLE
# when every argument is a regular file it can open and read in full, else UNREADABLE.
READABLE_SCRIPT = r"""
$names = array_slice($argv, 1);
foreach ($names as $name) { $real = realpath($name); echo ($real === false ? '!' : $real), "\n"; }
$readable = true;
foreach ($names as $name) {
    $handle = is_file($name) ? @fopen($name, 'rb') : false;
    if ($handle === false) { $readable = false; continue; }
    if (@stream_get_contents($handle) === false) { $readable = false; }
    fclose($handle);
}
echo $readable ? "READABLE\n" : "UNREADABLE\n";
"""


def require_candidate_reads_environment(docker, image_id, scan_dir=None, path_directories=(), dropped=frozenset(),
                                        service_environment=None, capabilities=('--cap-drop=ALL',)):
    """The candidate's PHP must see the process environment the checker saw, from image-owned configuration.

    The application reads bare MARKETPLACE_* / DATABASE_* keys through $_ENV, which PHP fills only when
    variables_order contains E; the checker pins EGPCS, so a candidate on php.ini-production (GPCS) would
    pass the check and then ignore those values. FPM must keep all of EGPCS (a request without $_GET or
    $_SERVER breaks routing); the CLI workers need E and S (console argv). PHP-FPM workers additionally need
    clear_env = no and no env[...] replacing a checked key, and a pool that chroots needs SYS_CHROOT, which
    `php-fpm -tt` does not exercise. Both SAPIs need the pdo_mysql driver the application connects with.
    Supervisor starts the FPM master as root (the identity require_image_environment verified) and the CLI workers
    as www-data, resolving `php` / `php-fpm` on PATH as root; the entrypoint runs the startup gate as root with
    PHP_BINARY and fixed -d flags. Each of those three runs is probed as its identity (root with the service's own
    capabilities) with the service's Compose environment, its null names unset, and the PHP_INI_SCAN_DIR in force
    (ini and FPM files may expand variables); phpinfo fields are read only from their own section, before the
    process environment is printed. Command-line -d flags in Supervisor are image-owned and reviewed (none sets
    variables_order).

    The probes run without mounts, so every file PHP or php-fpm could load must resolve outside the mountable
    roots, and no link on the way may pass through them: php.ini in the configuration directory or next to the
    binary, each scanned *.ini, each php-fpm include= target, and every PATH directory with each command the
    entrypoint and Supervisor look up there. A path there, or a link pointing there, is absent or dangling now but
    loaded in production. The `php` Supervisor finds on PATH must be the binary the entrypoint gate runs.
    """
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    service_environment = service_environment or {}
    variables = {key: value for key, value in service_environment.items() if value is not None}
    if scan_dir is not None:
        variables['PHP_INI_SCAN_DIR'] = scan_dir
    unset = unset_names(service_environment)
    with environment_file(variables) as env_file:
        settings = ProbeSettings(env_file, unset, tuple(capabilities))
        root = ProbeSettings(root_capabilities=tuple(capabilities))
        commands = entrypoint_commands(docker, image_id, root)
        php = commands[ENTRYPOINT_COMMANDS.index('php')]
        fpm = commands[ENTRYPOINT_COMMANDS.index('php-fpm')]
        arguments = []
        for user, binary, flags, api, required in (
                (ROOT, fpm, '', 'FPM/FastCGI', 'EGPCS'),
                ('33:33', php, '', 'Command Line Interface', 'ES'),
                (ROOT, PHP_BINARY, STARTUP_GATE_FLAGS, 'Command Line Interface', 'ES')):
            command = info_probe_command(binary, flags)
            sections = phpinfo_sections(probe_image(docker, image_id, user, command, settings, environment=True))
            require(phpinfo_field(sections, '', 'Server API') == api, reason)
            require('mysql' in phpinfo_field(sections, 'PDO', 'PDO drivers').split(', '), reason)
            orders = phpinfo_field(sections, 'Core', 'variables_order').split(' => ')
            require(len(orders) == 2 and all(registers(order, required) for order in orders), reason)
            directory = phpinfo_field(sections, '', 'Configuration File (php.ini) Path')
            require(outside_mounts(directory), reason)
            arguments += [f'P{directory}/{name}' for name in INI_NAMES]
            # "(none)" when PHP loads no php.ini / has no scan directory; PHP splits the scan list on ':'.
            loaded = phpinfo_field(sections, '', 'Loaded Configuration File')
            if loaded != '(none)':
                require(outside_mounts(loaded), reason)
                arguments.append('P' + loaded)
            scanned = phpinfo_field(sections, '', 'Scan this dir for additional .ini files')
            require(scan_dir is None or scanned == scan_dir, reason)
            if scanned != '(none)':
                require(path_list(scanned), reason)
                arguments += ['S' + name for name in list_directories(scanned)]
        dump = probe_image(docker, image_id, ROOT, f'exec {shlex.quote(fpm)} -tt 2>&1', settings, environment=True)
    pools = fpm_pools(dump)
    require(pools, reason)
    for pool in pools.values():
        require(pool.get('clear_env') == {'no'}, reason)
        for key in ('php_value[variables_order]', 'php_admin_value[variables_order]'):
            require(all(registers(value, 'EGPCS') for value in pool.get(key, ())), reason)
        require(not any(key.startswith('env[') and key.endswith(']') and key[4:-1] in ENV_KEYS for key in pool),
                reason)
        # The dump prints an unset chroot as "undefined"; FPM chroots only to a non-empty value, and -tt refuses
        # a relative one, so the literal word cannot be a real chroot either.
        chrooted = any(value not in ('', 'undefined') for value in pool.get('chroot', ()))
        require('SYS_CHROOT' not in dropped or not chrooted, reason)
    files, includes = fpm_configuration_files(docker, image_id, fpm_main_config(dump), root)
    binaries = ['B' + name for name in (php, PHP_BINARY, fpm)]
    arguments += ['P' + name for name in files] + ['G' + name for name in includes] + binaries
    arguments += ['P' + name for name in commands] + ['P' + name for name in path_directories]
    arguments += [f'P{directory}/{name}' for directory in path_directories for name in ENTRYPOINT_COMMANDS]
    resolved = require_paths_outside_mounts(docker, image_id, arguments, root)
    require(resolved['B' + php][0] == resolved['B' + PHP_BINARY][0], reason)


def fpm_main_config(dump):
    """The main configuration file `php-fpm -tt` reports having tested."""
    prefix, suffix = 'configuration file ', ' test is successful'
    names = set()
    for line in dump.splitlines():
        notice = FPM_NOTICE.fullmatch(line)
        body = notice.group(1) if notice else ''
        if body.startswith(prefix) and body.endswith(suffix):
            names.add(body[len(prefix):-len(suffix)])
    require(len(names) == 1, 'PRODUCTION_ENVIRONMENT_REQUIRED')
    name = names.pop()
    require(outside_mounts(name), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    return name


def fpm_configuration_files(docker, image_id, main_config, settings=ProbeSettings()):
    """Every file php-fpm reads through include=, and each include pattern (absolute, image-owned)."""
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    output = probe_image(docker, image_id, ROOT, php_script(FPM_INCLUDE_WALKER, main_config), settings).splitlines()
    require(output and output[-1] == 'END', reason)
    files, includes = [], []
    for line in output[:-1]:
        kind, _, value = line.partition(' ')
        try:
            value = json.loads(value)
        except ValueError:
            raise Rejected(reason) from None
        if kind == 'FILE':
            require(outside_mounts(value), reason)
            files.append(value)
        else:
            require(kind == 'INCLUDE' and pattern_outside_mounts(value), reason)
            includes.append(value)
    require(files and files[0] == main_config, reason)
    return files, includes


def entrypoint_commands(docker, image_id, settings=ProbeSettings()):
    """Where the image's PATH resolves each command the entrypoint and Supervisor run, as root."""
    script = f"for c in {' '.join(ENTRYPOINT_COMMANDS)}; do command -v \"$c\" || echo '!'; done"
    lines = probe_image(docker, image_id, ROOT, script, settings).splitlines()
    require(len(lines) == len(ENTRYPOINT_COMMANDS), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    return [command_path(line, name) for line, name in zip(lines, ENTRYPOINT_COMMANDS)]


def command_path(line, name):
    """The normalised path `command -v name` printed: the shell joins a PATH entry and the name with '/', so an
    entry spelt with a trailing '/' (list_entry accepts it) prints as `dir//name`."""
    directory, _, base = line.rpartition('/')
    path = directory.rstrip('/') + '/' + name
    require(base == name and line.startswith('/') and outside_mounts(path), 'PRODUCTION_ENVIRONMENT_REQUIRED')
    return path


def walked_path(line, kind):
    """The JSON path of one PATH_WALKER line of the given kind, or None."""
    if not line.startswith(kind + ' '):
        return None
    try:
        value = json.loads(line[2:])
    except ValueError:
        return None
    return value if absolute_path(value) else None


# Resolved paths PATH_WALKER reports per argument kind: a path; a binary and both php.ini directories' names.
WALK_RESOLVED = {'P': 1, 'B': 1 + 2 * len(INI_NAMES)}


def require_paths_outside_mounts(docker, image_id, arguments, settings=ProbeSettings()):
    """Resolve each PATH_WALKER argument inside the image one component at a time. No component visited, including
    each one a link leads through, may lie under a mountable root, and each resolved path, dangling links included,
    must lie outside them: a mount there hides or replaces it. A glob's intermediate directory may contain a root
    (/var holds /var/www) as long as no match of the remaining pattern below its resolved path can reach one.
    Returns each argument's resolved paths in order."""
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    arguments = list(dict.fromkeys(arguments))
    for argument in arguments:
        kind, value = argument[:1], argument[1:]
        require(kind in ('P', 'B', 'S', 'G'), reason)
        require(pattern_outside_mounts(value) if kind == 'G' else absolute_path(value), reason)
    output = probe_image(docker, image_id, ROOT, php_script(PATH_WALKER, *arguments), settings).splitlines()
    require(output and output[-1] == 'END', reason)
    results, current = [], []
    for line in output[:-1]:
        if line.startswith('D '):
            require(line == f'D {len(results)}' and len(results) < len(arguments), reason)
            kind = arguments[len(results)][0]
            require(len(current) == WALK_RESOLVED[kind] if kind in WALK_RESOLVED else kind == 'G' or current, reason)
            results.append(current)
            current = []
            continue
        visited = walked_path(line, 'V')
        if visited is not None:
            require(not any(PurePosixPath(visited).is_relative_to(root) for root in INI_FORBIDDEN_ROOTS), reason)
            continue
        if line.startswith('I '):
            pattern = walked_path(line, 'I')
            require(pattern is not None and pattern_outside_mounts(pattern), reason)
            continue
        target = walked_path(line, 'R')
        require(target is not None and outside_mounts(target), reason)
        current.append(target)
    require(len(results) == len(arguments) and not current, reason)
    return dict(zip(arguments, results))


def require_sources_readable(docker, image_id):
    """The application user must be able to open each hashed file at its literal path (no link on the way)."""
    names = [*CANDIDATE_SOURCES.values(), MANIFEST_PATH]
    output = probe_image(docker, image_id, '33:33', php_script(READABLE_SCRIPT, *names)).splitlines()
    require(output == [*names, 'READABLE'])


def file_from_image(docker, image_id, path, max_size):
    """Read one regular file from a never-started, offline container of the pinned image."""
    container = None
    ownership = 'read-' + uuid.uuid4().hex
    try:
        raw = invoke([docker, 'create', '--pull=never', '--network=none', '--log-driver=none',
                      '--name', 'marketplace-' + ownership,
                      '--label', 'marketplace.pre-up.owner=' + ownership,
                      '--entrypoint', '/bin/true', image_id], limit=1024)
        container = raw.decode().strip()
        require(CONTAINER_ID.fullmatch(container))
        archive = invoke([docker, 'cp', container + ':' + path, '-'], limit=65536 + max_size)
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as tar:
            members = tar.getmembers()
            require(len(members) == 1)
            member = members[0]
            require(member.name == PurePosixPath(path).name and member.isreg() and not member.linkname
                    and 1 <= member.size <= max_size)
            stream = tar.extractfile(member)
            require(stream is not None)
            body = stream.read(max_size + 1)
            require(len(body) == member.size)
            return body
    finally:
        if container is not None and CONTAINER_ID.fullmatch(container):
            cleanup_container(docker, container, image_id, ownership)


def manifest_from_image(docker, image_id):
    return file_from_image(docker, image_id, MANIFEST_PATH, 4096)


def candidate_source_hashes(docker, image_id):
    return {name: hashlib.sha256(file_from_image(docker, image_id, path, SOURCE_MAX_BYTES)).hexdigest()
            for name, path in CANDIDATE_SOURCES.items()}


def require_checker_runs_candidate_sources(result, candidate):
    """The checker reports hashes of the files it executed; each must equal the candidate's copy."""
    require(all(result['source_sha256'].get(name) == value for name, value in candidate.items()))


def checked_result(raw):
    result = decode(raw)
    require(isinstance(result, dict) and set(result) == {'status', 'manifest', 'schema', 'database', 'prefix', 'config_sha256', 'source_sha256'})
    require(result['status'] == 'COMPATIBLE' and isinstance(result['manifest'], dict) and isinstance(result['schema'], dict))
    require(set(result['manifest']) == {'product', 'app_version', 'schema_min', 'schema_max'}
            and result['manifest']['product'] == 'generic-multi-merchant')
    require(set(result['schema']) == {'id', 'schema_version', 'min_app_version', 'updated_at'})
    for key in ('database', 'prefix'):
        require(isinstance(result[key], str) and re.fullmatch(r'[A-Za-z0-9_]{0,64}', result[key]) is not None)
    require(isinstance(result['config_sha256'], str) and re.fullmatch(r'[0-9a-f]{64}', result['config_sha256']) is not None)
    require(isinstance(result['source_sha256'], dict) and set(result['source_sha256']) == {
                'SchemaVersionGate', 'SchemaVersionRuntime', 'RefundSchemaReadiness', 'MarketplaceCombinedCheckoutServices'}
            and all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) for value in result['source_sha256'].values()))
    return result


def check_target(args, manifest, inputs, environment):
    config_mount, networks, _ = inputs
    helper = Path(__file__).resolve().with_name('marketplace-pre-up.php')
    require(helper.is_file() and ',' not in str(helper))
    ownership = 'check-' + uuid.uuid4().hex
    # The values reach the checker through a private env-file only: never argv or the Docker CLI's environment.
    variables = {**environment, 'MARKETPLACE_PRE_UP_ENV_KEYS': json.dumps(sorted(environment))}
    container = None
    try:
        with environment_file(variables) as env_file:
            command = [args.docker, 'create', '--pull=never', '--log-driver=none',
                       '--name', 'marketplace-pre-up-' + ownership, '--label', 'marketplace.pre-up.owner=' + ownership,
                       '--interactive', '--user', '33:33', '--read-only', '--cap-drop=ALL',
                       '--security-opt=no-new-privileges:true', '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777',
                       '--network', networks[0], '--mount', config_mount,
                       '--mount', f'type=bind,source={helper},target=/opt/marketplace-pre-up.php,readonly',
                       '--entrypoint', '/usr/local/bin/php', '--workdir', '/var/www', '--env-file', env_file,
                       args.checker_image, '-d', 'variables_order=EGPCS', '-d', 'auto_prepend_file=',
                       '-d', 'auto_append_file=', '-d', 'open_basedir=', '-d', 'opcache.enable_cli=0',
                       '-d', 'display_errors=0', '-d', 'display_startup_errors=0', '-d', 'log_errors=0',
                       '/opt/marketplace-pre-up.php']
            container = invoke(command, limit=1024).decode().strip()
        require(CONTAINER_ID.fullmatch(container))
        for network in networks[1:]:
            invoke([args.docker, 'network', 'connect', network, container], limit=1024)
        return checked_result(invoke([args.docker, 'start', '--attach', '--interactive', container], data=manifest, limit=16384))
    finally:
        if container is not None and CONTAINER_ID.fullmatch(container):
            # No --force: a still-running helper is retained for explicit investigation.
            cleanup_container(args.docker, container, args.checker_image, ownership)


def wait_nginx_healthy(args, command, project, image_id, timeout=180):
    """Observe the refreshed container; do not restart or recreate on failure."""
    deadline = time.monotonic() + timeout
    raw = invoke(command + ['ps', '--all', '--quiet', args.nginx_service],
                 limit=1024, timeout=min(30, timeout)).decode().strip()
    require(CONTAINER_ID.fullmatch(raw), 'SCHEMA_UNAVAILABLE')
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'SCHEMA_UNAVAILABLE')
        rows = decode(invoke([args.docker, 'container', 'inspect', raw],
                             timeout=min(30, remaining)))
        require(isinstance(rows, list) and len(rows) == 1, 'SCHEMA_UNAVAILABLE')
        container = rows[0]
        labels = container.get('Config', {}).get('Labels', {})
        state = container.get('State', {})
        require(container.get('Id') == raw and container.get('Image') == image_id
                and labels.get('com.docker.compose.project') == project
                and labels.get('com.docker.compose.service') == args.nginx_service
                and state.get('Running') is True and state.get('Paused') is False
                and state.get('Restarting') is False, 'SCHEMA_UNAVAILABLE')
        health = state.get('Health', {}).get('Status')
        if health == 'healthy':
            return
        require(health == 'starting', 'SCHEMA_UNAVAILABLE')
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))


def supervisor_program_states(raw, required):
    """Read only the named programs; never expose raw status or error text."""
    states = {}
    for line in raw.decode('ascii').splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r'([a-z-]+)\s+(RUNNING|STARTING)(?:\s+(.*))?', line.strip())
        require(match is not None, 'RUNTIME_NOT_READY')
        name, state, detail = match.groups()
        require(name in required and name not in states, 'RUNTIME_NOT_READY')
        if state == 'RUNNING':
            require(detail is not None and re.fullmatch(r'pid [1-9][0-9]{0,9}, uptime .+', detail) is not None,
                    'RUNTIME_NOT_READY')
        else:
            require(not detail, 'RUNTIME_NOT_READY')
        states[name] = state
    require(set(states) == set(required), 'RUNTIME_NOT_READY')
    return states


def wait_runtime_processes(args, command, project, image_id, timeout=180):
    """Observe this PHP container only; do not start, restart, or repair programs."""
    try:
        deadline = time.monotonic() + timeout
        container_id = invoke(command + ['ps', '--all', '--quiet', args.php_service],
                              limit=1024, timeout=min(30, timeout)).decode().strip()
        require(CONTAINER_ID.fullmatch(container_id), 'RUNTIME_NOT_READY')
        while True:
            remaining = deadline - time.monotonic()
            require(remaining > 0, 'RUNTIME_NOT_READY')
            rows = decode(invoke([args.docker, 'container', 'inspect', container_id],
                                 timeout=min(30, remaining)))
            require(isinstance(rows, list) and len(rows) == 1, 'RUNTIME_NOT_READY')
            container = rows[0]
            config, state = container.get('Config', {}), container.get('State', {})
            labels = config.get('Labels', {})
            require(container.get('Id') == container_id and container.get('Image') == image_id
                    and labels.get('com.docker.compose.project') == project
                    and labels.get('com.docker.compose.service') == args.php_service
                    and state.get('Running') is True and state.get('Paused') is False
                    and state.get('Restarting') is False, 'RUNTIME_NOT_READY')
            environment = config.get('Env') or []
            require(isinstance(environment, list) and all(isinstance(entry, str) for entry in environment),
                    'RUNTIME_NOT_READY')
            flags = [entry.split('=', 1)[1] for entry in environment
                     if entry.startswith('MARKETPLACE_QUEUE_AUTOSTART=')]
            require(len(flags) <= 1 and (not flags or flags[0] in ('', 'true', 'false')), 'RUNTIME_NOT_READY')
            queue_required = bool(flags and flags[0] == 'true')
            required = ['php-fpm', 'queue', 'timer', 'workerman']
            if queue_required:
                required.append('marketplace-queue')
            health = state.get('Health', {}).get('Status')
            require(health in ('starting', 'healthy'), 'RUNTIME_NOT_READY')
            if health == 'healthy':
                # The operator already controls Docker. Keep the root-only socket
                # and www-data health check unchanged; this command only reads status.
                remaining = deadline - time.monotonic()
                require(remaining > 0, 'RUNTIME_NOT_READY')
                raw = invoke([args.docker, 'exec', '--user', '0', container_id,
                              '/usr/bin/supervisorctl', '-c', '/etc/supervisor/supervisord.conf',
                              'status', *required], limit=4096, timeout=min(30, remaining))
                states = supervisor_program_states(raw, required)
                if all(value == 'RUNNING' for value in states.values()):
                    return {'status': 'READY', 'required_programs': states,
                            'marketplace_queue_required': queue_required}
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    except Exception:
        raise Rejected('RUNTIME_NOT_READY') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose-file', type=Path, action='append', required=True)
    parser.add_argument('--env-file', type=Path, required=True)
    parser.add_argument('--project-name')
    parser.add_argument('--php-service', default='phpfpm')
    parser.add_argument('--nginx-service', default='nginx')
    parser.add_argument('--checker-image', required=True, help='operator-approved immutable sha256 image ID')
    parser.add_argument('--docker', default=shutil.which('docker') or 'docker')
    parser.add_argument('--apply', action='store_true',
                        help='run up, refresh Nginx and require supervised programs ready; default is schema check only')
    args = parser.parse_args()
    # Windows 3.12.4 is the first release whose tempfile.mkdtemp gives the 0o700 env-file folder an owner-only ACL
    # (CVE-2024-4030); before it, a shared TEMP would expose service values to other local users.
    # Pre-releases are refused on Windows: 3.13.0a1-a6 compare above 3.12.4 yet predate the ACL fix.
    version = tuple(sys.version_info[:3])
    final = getattr(sys.version_info, 'releaselevel', 'final') == 'final'
    if (version < (3, 12, 4) or not final) if sys.platform == 'win32' else version < (3, 10):
        print(json.dumps({'status': 'REJECTED', 'reason': 'PYTHON_VERSION_UNSUPPORTED',
                          'requires': 'Windows Python 3.12.4+ final release; other platforms Python 3.10+'}))
        return 2
    apply_started = False
    try:
        require(IMAGE_ID.fullmatch(args.checker_image))
        require(all(SAFE_NAME.fullmatch(name) for name in [args.php_service, args.nginx_service]))
        require(args.project_name is None or SAFE_NAME.fullmatch(args.project_name))
        args.compose_file = [path.resolve(strict=True) for path in args.compose_file]
        args.env_file = args.env_file.resolve(strict=True)
        require(args.env_file.is_file() and all(path.is_file() for path in args.compose_file))
        checker = inspect_image(args.docker, args.checker_image)
        require(checker['Id'] == args.checker_image)
        compose = read_compose(args)
        php = inspect_image(args.docker, compose['services'][args.php_service].get('image'))
        nginx = inspect_image(args.docker, compose['services'][args.nginx_service].get('image'))
        inputs = target_inputs(args, compose)
        service = compose['services'][args.php_service]
        scan_dir, path_directories = require_image_environment(php, inputs[2], service.get('user'))
        environment = effective_environment(php, inputs[2])
        # Before any container (and so any database connection) starts.
        require_production_environment(environment)
        # The candidate's own FPM / CLI must fill $_ENV as the checker does; probes run offline.
        dropped = frozenset(capability(name) for name in service.get('cap_drop') or [])
        require_candidate_reads_environment(args.docker, php['Id'], scan_dir, path_directories, dropped, inputs[2],
                                            root_capabilities(service))
        manifest = manifest_from_image(args.docker, php['Id'])
        sources = candidate_source_hashes(args.docker, php['Id'])
        require_sources_readable(args.docker, php['Id'])
        result = check_target(args, manifest, inputs, environment)
        require_checker_runs_candidate_sources(result, sources)
        mode = 'CHECKED'
        runtime = None
        if args.apply:
            repeated = read_compose(args)
            require(digest(repeated) == digest(compose))
            repeated_inputs = target_inputs(args, repeated)
            require(repeated_inputs == inputs)
            require(check_target(args, manifest, repeated_inputs, environment) == result)
            # The override contains only pinned IDs, never expanded Compose secrets.
            with tempfile.TemporaryDirectory(prefix='marketplace-deploy-') as folder:
                override = Path(folder) / 'images.json'
                override.write_text(json.dumps({'services': {args.php_service: {'image': php['Id']},
                                                            args.nginx_service: {'image': nginx['Id']}}}), encoding='utf-8')
                command = compose_command(args) + ['--file', str(override)]
                apply_started = True
                invoke(command + ['up', '--no-build', '--pull', 'never', '-d', '--wait'])
                invoke(command + ['restart', args.nginx_service])
                wait_nginx_healthy(args, command, compose['name'], nginx['Id'])
                runtime = wait_runtime_processes(args, command, compose['name'], php['Id'])
                invoke(command + ['ps'])
            mode = 'APPLIED'
        receipt = {**result, 'status': mode, 'php_image': php['Id'], 'nginx_image': nginx['Id'],
                   'checker_image': args.checker_image, 'compose_sha256': digest(compose)}
        if runtime is not None:
            receipt['runtime'] = runtime
        print(json.dumps(receipt, ensure_ascii=False, separators=(',', ':')))
        return 0
    except Exception as error:
        reason = error.reason if isinstance(error, Rejected) else 'SCHEMA_UNAVAILABLE'
        print(json.dumps({'status': 'APPLY_FAILED' if apply_started else 'REJECTED', 'reason': reason,
                          'changes_may_have_occurred': apply_started}, separators=(',', ':')))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
