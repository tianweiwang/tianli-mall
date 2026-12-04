#!/usr/bin/env python3
"""The release entry refuses any target whose final process environment is not production.

Pure unit test of help/docker/deploy-marketplace.py: no Docker, network, database or files outside a temp
directory. The release path must stop before the checker container (and therefore before any database
connection) when APP_ENV is not production or a test-payment switch is set in the process environment.
The PHP service may not mount over, or redirect, image-owned PHP / PHP-FPM / Supervisor configuration:
a pool file with env[APP_ENV] would replace the checked value. The candidate image itself is probed offline
(fake Docker here): its FPM must keep all of EGPCS in variables_order (pool overrides included), its CLI E and
S, and every FPM pool must keep clear_env = no without env[...] for a checked key, otherwise the bare
MARKETPLACE_* / DATABASE_* values the checker read would never reach the application, or requests and
console commands would lose $_GET / $_SERVER.
Every file PHP or php-fpm could load (php.ini candidates, scanned *.ini, include= targets) and every command the
entrypoint resolves through PATH must resolve, links followed, outside the mountable roots. The four application
files the checker executes and the candidate's startup gate runs must hash the same in the candidate, and the
application user (33:33) must be able to read them. Compose may repeat the image's own identity, PATH and
PHP_INI_SCAN_DIR, and drop capabilities the entrypoint does not use.
"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('deploy_marketplace', ROOT / 'help/docker/deploy-marketplace.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

assertions = 0


def expect(ok, code):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(code)


def rejected(environment):
    try:
        deploy.require_production_environment(environment)
    except deploy.Rejected as error:
        return error.reason
    return None


def image(*entries):
    return {'Config': {'Env': list(entries)}}


def inputs(service=None, tmpfs=None):
    """Run target_inputs on the shipped release mounts plus the given overrides; return the reason or None."""
    calls = []
    network_id = 'e' * 64

    def fake_invoke(argv, **_):
        calls.append(argv)
        if argv[1:3] == ['network', 'inspect']:
            return json.dumps([{'Name': argv[3], 'Id': network_id}]).encode()
        raise AssertionError('UNEXPECTED_DOCKER_CALL')

    with tempfile.TemporaryDirectory() as folder:
        env_file = Path(folder) / '.env.application'
        env_file.write_text('', encoding='utf-8')
        php = {'image': 'php', 'networks': {'app_net': None}, 'environment': {'APP_ENV': 'production'},
               'volumes': [{'type': 'bind', 'source': str(env_file), 'target': '/run/application/.env', 'read_only': True},
                           {'type': 'bind', 'source': folder, 'target': '/var/www/.constant', 'read_only': True},
                           {'type': 'bind', 'source': folder, 'target': '/var/www/runtime'},
                           {'type': 'bind', 'source': folder, 'target': '/var/www/public/uploads'},
                           {'type': 'bind', 'source': folder, 'target': '/private'}],
               'tmpfs': list(tmpfs or [])}
        for key, value in (service or {}).items():
            php[key] = value(php[key]) if callable(value) else value
        compose = {'name': 'release', 'networks': {'app_net': {'name': 'release_app_net'}},
                   'services': {'phpfpm': php, 'nginx': {'image': 'nginx'}}}
        args = type('Args', (), {'php_service': 'phpfpm', 'nginx_service': 'nginx', 'docker': 'docker-not-invoked'})()
        original = deploy.invoke
        deploy.invoke = fake_invoke
        try:
            deploy.target_inputs(args, compose)
        except deploy.Rejected as error:
            return error.reason
        finally:
            deploy.invoke = original
    return None


def checker_command(environment):
    """Return (the docker create argv check_target builds, the env-file contents read while the file existed, and
    whether it was gone afterwards); nothing is started."""
    seen = []

    class Stop(Exception):
        pass

    def fake_invoke(argv, **_):
        seen.append((argv, env_file_contents(argv), argv[argv.index('--env-file') + 1]))
        raise Stop()

    args = type('Args', (), {'docker': 'docker-not-invoked', 'checker_image': 'sha256:' + 'c' * 64})()
    original = deploy.invoke
    deploy.invoke = fake_invoke
    try:
        deploy.check_target(args, b'{}', ('type=bind,source=/x,target=/run/application/.env,readonly', ['net'], None),
                            environment)
    except Stop:
        pass
    finally:
        deploy.invoke = original
    (argv, contents, name), = seen
    return argv, contents, not os.path.exists(name)


def env_file_contents(argv):
    """The NAME=value lines of the --env-file in a docker create argv, as a dict; the file must be private."""
    name = argv[argv.index('--env-file') + 1]
    if os.name != 'nt':
        expect(os.stat(name).st_mode & 0o777 == 0o600, 'ENV_FILE_PRIVATE')
    raw = Path(name).read_bytes().decode('utf-8')
    expect(raw == '' or raw.endswith('\n'), 'ENV_FILE_LINES_TERMINATED')
    return dict(line.split('=', 1) for line in raw.splitlines())


def paired(argv, flag, value):
    return any(argv[i] == flag and argv[i + 1] == value for i in range(len(argv) - 1))


def mounted(target, kind='bind'):
    return lambda volumes: [*volumes, {'type': kind, 'source': str(ROOT), 'target': target}]


def info_command(binary, flags=''):
    """The probe command that prints phpinfo through the in-container filter (PHPINFO_FILTER). The raw output is
    written to the probe's /tmp tmpfs first, so a failing PHP fails the probe and no shell variable carries it."""
    return (f'{shlex.quote(binary)}{flags} -i >/tmp/phpinfo 2>/dev/null || exit 1; '
            f'{deploy.php_script(deploy.PHPINFO_FILTER)} </tmp/phpinfo')


FPM_INFO = info_command('/usr/local/sbin/php-fpm')
CLI_INFO = info_command('/usr/local/bin/php')
FIXED_INFO = info_command(deploy.PHP_BINARY, deploy.STARTUP_GATE_FLAGS)
FPM_DUMP = 'exec /usr/local/sbin/php-fpm -tt 2>&1'
STAMP = '[03-Dec-2026 12:24:59] NOTICE: '


SCAN_DIR = '/usr/local/etc/php/conf.d'


def filtered(raw):
    """What PHPINFO_FILTER prints for phpinfo text (a Python port of the PHP script that runs in the probe): stops
    at the first 'Environment' / 'PHP Variables' line, keeps blank lines, section headings and the PHPINFO_FIELDS
    lines whole, reduces every other "name => value" line to "name => " and drops continuation lines."""
    lines = raw.split('\n')
    lines = lines[:-1] if lines[-1] == '' else lines
    for index, line in enumerate(lines):
        if line in deploy.PHPINFO_STOP:
            lines = lines[:index]
            break
    out = []
    for index, line in enumerate(lines):
        if line == '':
            out.append('')
        elif ' => ' in line:
            name = line.split(' => ', 1)[0]
            out.append(line if name in deploy.PHPINFO_FIELDS else name + ' => ')
        elif (index == 0 or lines[index - 1] == '') and (index + 1 == len(lines) or lines[index + 1] == ''):
            out.append(line)
    return ''.join(line + '\n' for line in out)


def info(api, order='EGPCS', master=None, ini='(none)', scan=SCAN_DIR, directory='/usr/local/etc/php',
         pdo='sqlite, mysql', core=(), environment=True):
    """What the probe returns for `php -i` / `php-fpm -i` after PHPINFO_FILTER: phpinfo() text with the look-alike
    SAPI line, the ini path block, the Core variables_order and the PDO section of tianli/crmeb-php:acceptance
    (no php.ini, image conf.d), followed by an Environment part the filter must cut off; ini / scan / pdo None
    drops that line, `core` adds lines to the Core section."""
    paths = ['Configuration File (php.ini) Path => ' + directory]
    paths += [] if ini is None else ['Loaded Configuration File => ' + ini]
    paths += [] if scan is None else ['Scan this dir for additional .ini files => ' + scan]
    paths += ['Additional .ini files parsed => ' + SCAN_DIR + '/docker-fpm.ini,',
              SCAN_DIR + '/docker-php-ext-sodium.ini', '']
    raw = ('phpinfo()\nPHP Version => 8.2.30\n\nSystem => Linux\nServer API => ' + api + '\n'
           'Server API (SAPI) Abstraction Layer => something else\n' + '\n'.join(paths) + '\nCore\n\n'
           'variables_order => ' + order + ' => ' + (order if master is None else master) + '\n'
           + ''.join(line + '\n' for line in core) + 'zend.enable_gc => On => On\n'
           + ('' if pdo is None else '\nPDO\n\nPDO drivers => ' + pdo + '\n')
           + ('\nEnvironment\n\nAPP_ENV => testing\nvariables_order => GPCS => GPCS\nPDO drivers => none\n'
              if environment else ''))
    return filtered(raw)


FPM_MAIN = '/usr/local/etc/php-fpm.conf'


def dump(*pools, before=(), main=FPM_MAIN):
    """`php-fpm -tt 2>&1`: every NOTICE line twice, blank NOTICE between sections, success line last."""
    body = [*before, '[global]', '\tpid = undefined', '\terror_log = /proc/self/fd/2', ' ']
    for name, entries in pools:
        body += ['[' + name + ']', *entries, ' ']
    lines = [STAMP + line for line in body for _ in (0, 1)]
    success = STAMP + 'configuration file ' + main + ' test is successful'
    return '\n'.join([*lines, success, '', success, '']) + '\n'


def pool(*extra, clear_env='no', chroot='undefined'):
    """One pool as -tt dumps it; an unset chroot prints as 'undefined'."""
    return ('www', ['\tuser = www-data', '\tlisten = 9000', '\tchroot = ' + chroot,
                    '\tclear_env = ' + clear_env, *extra,
                    '\tsecurity.limit_extensions = .php .phar'])


# What tianli/crmeb-php:acceptance reports: php-fpm.conf includes the image's pool directory, and its PATH finds
# the entrypoint, php and coreutils in these directories.
FPM_INCLUDE = '/usr/local/etc/php-fpm.d/*.conf'
WALKER = ('FILE ' + json.dumps(FPM_MAIN), 'INCLUDE ' + json.dumps(FPM_INCLUDE),
          'FILE ' + json.dumps('/usr/local/etc/php-fpm.d/www.conf'))
SCANNED = {SCAN_DIR: ['docker-fpm.ini', 'docker-php-ext-sodium.ini']}
COMMAND_DIRS = {'mkdir': '/usr/bin', 'chown': '/usr/bin', 'rm': '/usr/bin', 'php-fpm': '/usr/local/sbin'}
DOUBLED_COMMANDS = [COMMAND_DIRS.get(name, '/usr/local/bin/') + '/' + name for name in deploy.ENTRYPOINT_COMMANDS]
READABLE = (*deploy.CANDIDATE_SOURCES.values(), deploy.MANIFEST_PATH, 'READABLE')


def text(lines):
    return '\n'.join(lines) + '\n'


PHP_PREFIX = "exec /usr/local/bin/php -n -r 'eval(base64_decode(\""


def decoded(command):
    """(source, arguments) of a php_script probe command, or None for any other command: the source must start by
    decoding $argv, and each argument travels base64-encoded."""
    if not command.startswith(PHP_PREFIX):
        return None
    encoded, separator, rest = command[len(PHP_PREFIX):].partition("\"));' --")
    expect(separator and re.fullmatch(r"(?: '[A-Za-z0-9+/=]*')*", rest), 'PHP_SCRIPT_SHAPE')
    source = base64.b64decode(encoded, validate=True).decode()
    expect(source.startswith(deploy.PHP_ARGUMENTS), 'PHP_SCRIPT_ARGUMENTS')
    arguments = [base64.b64decode(value, validate=True).decode() for value in re.findall(r" '([^']*)'", rest)]
    return source[len(deploy.PHP_ARGUMENTS):], arguments


def walk(path, links, out, absent=frozenset(), denied=frozenset(), final=True):
    """PATH_WALKER's walk(): links maps a path to what readlink prints for it ('!' when unreadable); a path in
    absent is missing from its listed parent (it and what follows are visited, not looked up); one in denied
    cannot be looked up although its parent may hold it; the R line is printed only for a final walk."""
    todo, done, followed, missing = [part for part in path.split('/') if part], '', 0, False
    while todo:
        part = todo.pop(0)
        if part == '.':
            continue
        if part == '..':
            done = done[:done.rfind('/')] if done else ''
            continue
        following = done + '/' + part
        out.append('V ' + json.dumps(following))
        if missing:
            done = following
            continue
        if following in denied:
            out.append('!')
            return False
        if following in absent:
            missing, done = True, following
            continue
        if following in links:
            target = links[following]
            followed += 1
            if followed > deploy.PATH_LINK_LIMIT or target == '!':
                out.append('!')
                return False
            if target.startswith('/'):
                done = ''
            todo = [part for part in target.split('/') if part] + todo
            continue
        done = following
    if final:
        out.append('R ' + json.dumps(done or '/'))
    return done or '/'


def path_walker(arguments, links, scans=None, globs=None, absent=frozenset(), denied=frozenset()):
    """PATH_WALKER's output. scans maps a scan directory to its entries (None: it cannot be listed); globs maps an
    include pattern to what expand() considers: a list of final paths, or (intermediates, finals) with each
    intermediate a (path, remaining pattern) pair (default: every directory above the last component, then the
    pattern with '*' as 'x')."""
    scans = SCANNED if scans is None else scans
    out = []

    def walked(name):
        return walk(name, links, out, absent, denied)

    for index, argument in enumerate(arguments):
        kind, value = argument[:1], argument[1:]
        expect(kind in ('P', 'B', 'S', 'G'), 'PATH_WALKER_ARGUMENT')
        if kind == 'P' and not walked(value):
            return out
        if kind == 'B':
            real = walked(value)
            if not real:
                return out
            for directory in (str(PurePosixPath(value).parent), str(PurePosixPath(real).parent)):
                if not all(walked(directory + '/' + name) for name in deploy.INI_NAMES):
                    return out
        if kind == 'S':
            if not walked(value):
                return out
            entries = scans.get(value, [])
            if entries is None:
                return out + ['!']
            if not all(walked(value + '/' + name) for name in entries if name.endswith('.ini')):
                return out
        if kind == 'G':
            parts = [part for part in value.split('/') if part]
            default = ([('/' + '/'.join(parts[:i]), '/'.join(parts[i:])) for i in range(1, len(parts))],
                       [value.replace('*', 'x')])
            found = (globs or {}).get(value, default)
            intermediates, finals = found if isinstance(found, tuple) else (default[0], found)
            for name, rest in intermediates:
                real = walk(name, links, out, absent, denied, final=False)
                if not real:
                    return out
                out.append('I ' + json.dumps(('' if real == '/' else real) + '/' + rest))
            if not all(walked(name) for name in finals):
                return out
        out.append('D ' + str(index))
    return out + ['END']


def resolved_dropped(lines, index):
    """PATH_WALKER output with the last R line before the index-th D line dropped: that argument resolves one path
    too few."""
    closing = [n for n, line in enumerate(lines) if line.startswith('D ')][index]
    last = max(n for n in range(closing) if lines[n].startswith('R '))
    return lines[:last] + lines[last + 1:]


def outputs(walker=(*WALKER, 'END'), commands=None, links=None, walked=None, readable=READABLE, scans=None,
            globs=None, absent=frozenset(), denied=frozenset(), **changes):
    """Fixed phpinfo / -tt texts, plus a responder for the generated scripts: the PATH lookup, the include walker,
    the path walker (links / scans / globs / absent / denied shape the image it walks, see path_walker; walked
    rewrites its lines) and the readability check."""
    value = {FPM_INFO: info('FPM/FastCGI'), CLI_INFO: info('Command Line Interface'),
             FIXED_INFO: info('Command Line Interface'), FPM_DUMP: dump(pool())}
    names = {'fpm': FPM_INFO, 'cli': CLI_INFO, 'fixed': FIXED_INFO, 'tt': FPM_DUMP}
    value.update({names[key]: body for key, body in changes.items()})
    for name in (FPM_INFO, CLI_INFO, FIXED_INFO):
        value[name] = filtered(value[name])
    links = links or {}

    def respond(command):
        if command.startswith('for c in '):
            return text(commands if commands is not None else
                        [COMMAND_DIRS.get(name, '/usr/local/bin') + '/' + name for name in deploy.ENTRYPOINT_COMMANDS])
        script = decoded(command)
        expect(script is not None, 'UNEXPECTED_PROBE:' + command[:40])
        source, arguments = script
        if source == deploy.FPM_INCLUDE_WALKER:
            return text(walker)
        if source == deploy.PATH_WALKER:
            lines = path_walker(arguments, links, scans, globs, absent, denied)
            return text(walked(lines) if walked else lines)
        expect(source == deploy.READABLE_SCRIPT, 'UNEXPECTED_PHP_SCRIPT')
        return text(readable)

    value['*'] = respond
    return value


class FakeDocker:
    """create / start --attach / cp / container inspect / rm for the offline probes; anything else fails."""

    def __init__(self, texts, files=None):
        self.texts, self.created, self.started, self.removed = texts, {}, [], []
        self.files, self.copied, self.environments = files or {}, [], {}

    def __call__(self, argv, **_):
        if argv[1] == 'create':
            container = uuid.uuid4().hex * 2
            ownership = argv[argv.index('--label') + 1].split('=', 1)[1]
            self.created[container] = (argv, ownership)
            expect('-e' not in argv and '--env' not in argv, 'CREATE_NO_INLINE_ENVIRONMENT')
            self.environments[container] = (
                {'file': env_file_contents(argv), 'unset': [a[6:] for a in argv if a.startswith('--env=')]}
                if '--env-file' in argv or any(a.startswith('--env=') for a in argv) else None)
            return (container + '\n').encode()
        if argv[1:3] == ['start', '--attach'] and len(argv) == 4:
            self.started.append(argv[3])
            create = self.created[argv[3]][0]
            command = create[-1]
            if ' -i >/tmp/phpinfo 2>/dev/null || exit 1; ' in command:
                role = FPM_INFO if paired(create, '--user', '0:0') and 'php-fpm' in command.split(' -i', 1)[0] else (
                    CLI_INFO if paired(create, '--user', '33:33') else FIXED_INFO)
            elif command.startswith('exec ') and command.endswith(' -tt 2>&1'):
                role = FPM_DUMP
            else:
                role = None
            return (self.texts[role] if role else self.texts['*'](command)).encode()
        if argv[1] == 'cp' and len(argv) == 4 and argv[3] == '-':
            container, path = argv[2].split(':', 1)
            assert container in self.created and container not in self.removed
            self.copied.append(path)
            return self.files[path]
        if argv[1:3] == ['container', 'inspect']:
            create, ownership = self.created[argv[3]]
            return json.dumps([{'Id': argv[3], 'Image': create[create.index('--entrypoint') + 2],
                                'Config': {'Labels': {'marketplace.pre-up.owner': ownership}},
                                'State': {'Status': 'exited', 'Running': False, 'Paused': False,
                                          'Restarting': False}}]).encode()
        if argv[1:3] == ['rm', '-v'] and len(argv) == 4:
            self.removed.append(argv[3])
            return b''
        raise AssertionError('UNEXPECTED_DOCKER_CALL')


def probe(texts, scan_dir=None, call=None, path_directories=(), dropped=frozenset(), service_environment=None,
          capabilities=('--cap-drop=ALL',)):
    """Run the candidate configuration probe (or `call`) against fake Docker; return (reason or None, fake)."""
    fake = FakeDocker(texts)
    original = deploy.invoke
    deploy.invoke = fake
    try:
        if call is None:
            deploy.require_candidate_reads_environment('docker-fake', 'sha256:' + 'a' * 64, scan_dir,
                                                   path_directories, dropped, service_environment, capabilities)
        else:
            call('docker-fake', 'sha256:' + 'a' * 64)
    except deploy.Rejected as error:
        return error.reason, fake
    finally:
        deploy.invoke = original
    return None, fake


def tar_of(name, body=b'', link=None, extra=()):
    """The archive `docker cp <container>:<path> -` streams: one member named after the file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        for member_name in (name, *extra):
            member = tarfile.TarInfo(member_name)
            if link is not None:
                member.type, member.linkname = tarfile.SYMTYPE, link
                tar.addfile(member)
            else:
                member.size = len(body)
                tar.addfile(member, io.BytesIO(body))
    return buffer.getvalue()


def extract(fake, call):
    """Run one extraction against fake Docker; return (value, reason)."""
    original = deploy.invoke
    deploy.invoke = fake
    try:
        return call(), None
    except deploy.Rejected as error:
        return None, error.reason
    finally:
        deploy.invoke = original


IMAGE_PATH = 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
CHECKER_SOURCES = {'SchemaVersionGate': 'a' * 64, 'SchemaVersionRuntime': 'b' * 64,
                   'RefundSchemaReadiness': 'c' * 64, 'MarketplaceCombinedCheckoutServices': 'd' * 64}


def run_main(service_environment, image_environment=(), texts=None, candidate_hash='d' * 64, apply=False,
             image_user=None, sources=None, service=None):
    """Drive main() with every Docker touchpoint replaced; record whether the checker would start.

    The fake image carries the acceptance image's PATH unless image_environment sets one; the candidate's four
    source hashes equal the checker's unless `sources` overrides some (candidate_hash sets the combined one);
    `service` adds Compose keys (user, cap_drop) to the phpfpm service."""
    calls = []
    fake = FakeDocker(outputs() if texts is None else texts)
    environment_entries = list(image_environment)
    if not any(entry.startswith('PATH=') for entry in environment_entries):
        environment_entries.append(IMAGE_PATH)
    fake_php = {'Id': 'sha256:' + 'a' * 64, **image(*environment_entries)}
    if image_user is not None:
        fake_php['Config']['User'] = image_user
    candidate = {**CHECKER_SOURCES, 'MarketplaceCombinedCheckoutServices': candidate_hash, **(sources or {})}
    fake_nginx = {'Id': 'sha256:' + 'b' * 64}
    checker = 'sha256:' + 'c' * 64
    compose = {'name': 'release', 'services': {'phpfpm': {'image': 'php', **(service or {})}, 'nginx': {'image': 'nginx'}}}
    replaced = {
        'inspect_image': lambda docker, reference: {'Id': checker} if reference == checker
        else (fake_php if reference == 'php' else fake_nginx),
        'read_compose': lambda args: compose,
        'target_inputs': lambda args, value: ('type=volume', ['n' * 64], dict(service_environment)),
        'manifest_from_image': lambda docker, image_id: calls.append('manifest') or b'{}',
        'candidate_source_hashes': lambda docker, image_id: calls.append('sources') or dict(candidate),
        'check_target': lambda args, manifest, inputs, environment: calls.append(('check', environment)) or {
            'status': 'COMPATIBLE', 'source_sha256': dict(CHECKER_SOURCES)},
    }
    original = {name: getattr(deploy, name) for name in replaced}
    with tempfile.TemporaryDirectory() as folder:
        compose_file = Path(folder) / 'compose.yml'
        env_file = Path(folder) / '.env.runtime'
        compose_file.write_text('services: {}\n', encoding='utf-8')
        env_file.write_text('', encoding='utf-8')
        argv = sys.argv
        output = io.StringIO()
        original_invoke = deploy.invoke
        try:
            deploy.invoke = fake
            for name, value in replaced.items():
                setattr(deploy, name, value)
            sys.argv = ['deploy-marketplace.py', '--compose-file', str(compose_file), '--env-file', str(env_file),
                        '--checker-image', checker, '--docker', 'docker-not-invoked'] + (['--apply'] if apply else [])
            with contextlib.redirect_stdout(output):
                code = deploy.main()
        finally:
            sys.argv = argv
            deploy.invoke = original_invoke
            for name, value in original.items():
                setattr(deploy, name, value)
    return code, json.loads(output.getvalue()), calls, fake


try:
    reason = 'PRODUCTION_ENVIRONMENT_REQUIRED'
    expect(reason in deploy.FAILURES, 'REASON_IS_A_KNOWN_FAILURE')

    # The test-payment switches reach the checker so it can re-check them in the trusted image.
    merged = deploy.effective_environment(
        image('APP_ENV=testing', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED=true', 'PATH=/bin'),
        {'APP_ENV': 'production', 'MARKETPLACE_PAYMENT_TEST_ENABLED': 'false'})
    expect(merged == {'APP_ENV': 'production', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED': 'true',
                      'MARKETPLACE_PAYMENT_TEST_ENABLED': 'false'}, 'PAYMENT_SWITCHES_FORWARDED')

    # The checker's catalog readiness reason survives, and the catalog keys it reads reach it.
    expect('CATALOG_UNAVAILABLE' in deploy.FAILURES, 'CATALOG_REASON_IS_A_KNOWN_FAILURE')
    expect(deploy.Rejected('CATALOG_UNAVAILABLE').reason == 'CATALOG_UNAVAILABLE', 'CATALOG_REASON_KEPT')
    # The checker's combined-checkout table probe reports its own reason.
    expect('COMBINED_TABLES_UNAVAILABLE' in deploy.FAILURES, 'TABLES_REASON_IS_A_KNOWN_FAILURE')
    expect(deploy.Rejected('COMBINED_TABLES_UNAVAILABLE').reason == 'COMBINED_TABLES_UNAVAILABLE', 'TABLES_REASON_KEPT')
    # The receipt hashes every class the checker executes, the application's table probe included.
    hashed = {'SchemaVersionGate': 'a' * 64, 'SchemaVersionRuntime': 'b' * 64, 'RefundSchemaReadiness': 'c' * 64,
              'MarketplaceCombinedCheckoutServices': 'd' * 64}
    checker_result = {'status': 'COMPATIBLE',
                      'manifest': {'product': 'generic-multi-merchant', 'app_version': '1', 'schema_min': 1, 'schema_max': 1},
                      'schema': {'id': 1, 'schema_version': 1, 'min_app_version': '1', 'updated_at': 1},
                      'database': 'shop', 'prefix': 'eb_', 'config_sha256': 'e' * 64, 'source_sha256': hashed}
    expect(deploy.checked_result(json.dumps(checker_result).encode())['source_sha256'] == hashed, 'RECEIPT_ACCEPTS_PROBE_HASH')
    without_probe = dict(checker_result, source_sha256={key: value for key, value in hashed.items()
                                                        if key != 'MarketplaceCombinedCheckoutServices'})
    try:
        deploy.checked_result(json.dumps(without_probe).encode())
        missing_probe = None
    except deploy.Rejected as error:
        missing_probe = error.reason
    expect(missing_probe == 'RELEASE_IDENTITY_INVALID', 'RECEIPT_REQUIRES_PROBE_HASH')
    # The checker runs its own copies of the schema gate and the application's table probe; the candidate's startup
    # gate runs the candidate's. Both must be the same bytes, or the checker can pass a candidate whose own gate
    # (or table probe) then refuses after up has replaced the old service.
    service_path = '/var/www/app/services/marketplace/order/MarketplaceCombinedCheckoutServices.php'
    checker_source = (ROOT / 'help/docker/marketplace-pre-up.php').read_text(encoding='utf-8')
    repository = {'SchemaVersionGate': 'crmeb/crmeb/services/marketplace/SchemaVersionGate.php',
                  'SchemaVersionRuntime': 'crmeb/crmeb/services/marketplace/SchemaVersionRuntime.php',
                  'RefundSchemaReadiness': 'crmeb/crmeb/services/marketplace/RefundSchemaReadiness.php',
                  'MarketplaceCombinedCheckoutServices':
                      'crmeb/app/services/marketplace/order/MarketplaceCombinedCheckoutServices.php'}
    expect(set(deploy.CANDIDATE_SOURCES) == set(repository) == set(hashed)
           and deploy.CANDIDATE_SOURCES['MarketplaceCombinedCheckoutServices'] == service_path, 'SOURCE_SET_MATCHES_RECEIPT')
    for name, path in deploy.CANDIDATE_SOURCES.items():
        expect("'" + path + "'" in checker_source, 'SOURCE_PATH_MATCHES_CHECKER:' + name)
    bodies = {name: (ROOT / path).read_bytes() for name, path in repository.items()}
    archives = {path: tar_of(Path(path).name, bodies[name]) for name, path in deploy.CANDIDATE_SOURCES.items()}
    candidate = 'sha256:' + 'a' * 64
    fake = FakeDocker({}, archives)
    found, failed = extract(fake, lambda: deploy.candidate_source_hashes('docker-fake', candidate))
    expect(failed is None and found == {name: hashlib.sha256(body).hexdigest() for name, body in bodies.items()},
           'SOURCE_HASHED_FROM_CANDIDATE')
    created = [argv for argv, _ in fake.created.values()]
    expect(len(created) == 4 and all(argv[-1] == candidate and '--network=none' in argv and '--pull=never' in argv
                                     for argv in created)
           and fake.copied == list(deploy.CANDIDATE_SOURCES.values()), 'SOURCE_READ_FROM_STOPPED_CANDIDATE')
    expect(sorted(fake.removed) == sorted(fake.created), 'SOURCE_HELPER_REMOVED')
    manifest_path = '/var/www/marketplace-release.json'
    fake = FakeDocker({}, {manifest_path: tar_of('marketplace-release.json', b'{"product":"x"}')})
    found, failed = extract(fake, lambda: deploy.manifest_from_image('docker-fake', candidate))
    expect(failed is None and found == b'{"product":"x"}' and fake.copied == [manifest_path]
           and sorted(fake.removed) == sorted(fake.created), 'MANIFEST_READ_FROM_CANDIDATE')
    fake = FakeDocker({}, {manifest_path: tar_of('marketplace-release.json', b'x' * 4097)})
    found, failed = extract(fake, lambda: deploy.manifest_from_image('docker-fake', candidate))
    expect(failed == 'RELEASE_IDENTITY_INVALID' and sorted(fake.removed) == sorted(fake.created), 'MANIFEST_SIZE_LIMIT_KEPT')
    for label, archive in (
            ('SYMLINK', tar_of('MarketplaceCombinedCheckoutServices.php', link='/private/x.php')),
            ('RENAMED', tar_of('Other.php', bodies['MarketplaceCombinedCheckoutServices'])),
            ('EXTRA_MEMBER', tar_of('MarketplaceCombinedCheckoutServices.php', bodies['MarketplaceCombinedCheckoutServices'], extra=('x.php',))),
            ('EMPTY', tar_of('MarketplaceCombinedCheckoutServices.php', b'')),
            ('OVERSIZE', tar_of('MarketplaceCombinedCheckoutServices.php', b'x' * (deploy.SOURCE_MAX_BYTES + 1)))):
        fake = FakeDocker({}, {**archives, service_path: archive})
        found, failed = extract(fake, lambda: deploy.candidate_source_hashes('docker-fake', candidate))
        expect(found is None and failed == 'RELEASE_IDENTITY_INVALID', 'SOURCE_REJECTED:' + label)
        expect(sorted(fake.removed) == sorted(fake.created), 'SOURCE_REJECTED_CLEANS_UP:' + label)
    # think\Env reads the bare form from $_ENV before the PHP_ form, so both forms reach the checker.
    catalog = deploy.effective_environment(
        image('PHP_MARKETPLACE_SELF_OPERATED_MER_ID=7', 'PHP_MARKETPLACE_ENABLED=true', 'MARKETPLACE_ENABLED=false'),
        {'PHP_MARKETPLACE_ENABLED': None, 'MARKETPLACE_SELF_OPERATED_MER_ID': '9'})
    expect(catalog == {'PHP_MARKETPLACE_SELF_OPERATED_MER_ID': '7', 'MARKETPLACE_SELF_OPERATED_MER_ID': '9',
                       'MARKETPLACE_ENABLED': 'false'}, 'CATALOG_KEYS_FORWARDED')
    for key in ('MARKETPLACE_ENABLED', 'PHP_MARKETPLACE_ENABLED', 'MARKETPLACE_SELF_OPERATED_MER_ID',
                'PHP_MARKETPLACE_SELF_OPERATED_MER_ID'):
        expect(key in deploy.ENV_KEYS, 'CATALOG_KEY_FORWARDABLE:' + key)
    # The checker reads bare keys through $_ENV; pin EGPCS so a checker php.ini cannot silently drop them.
    command, contents, gone = checker_command({'APP_ENV': 'production', 'MARKETPLACE_SELF_OPERATED_MER_ID': '9'})
    expect(paired(command, '-d', 'variables_order=EGPCS'), 'CHECKER_VARIABLES_ORDER_PINNED')
    # Round 9: the environment travels in a private --env-file (never argv), so the bare self id is read from it.
    expect(contents.get('MARKETPLACE_SELF_OPERATED_MER_ID') == '9', 'CHECKER_RECEIVES_BARE_SELF_ID')
    expect(contents == {'APP_ENV': 'production', 'MARKETPLACE_SELF_OPERATED_MER_ID': '9',
                        'MARKETPLACE_PRE_UP_ENV_KEYS': json.dumps(['APP_ENV', 'MARKETPLACE_SELF_OPERATED_MER_ID'])},
           'CHECKER_ENV_FILE_CONTENTS')
    expect('-e' not in command and '9' not in command and 'production' not in command, 'CHECKER_ARGV_HOLDS_NO_VALUES')
    expect(gone, 'CHECKER_ENV_FILE_REMOVED')
    secret = 'R9_UNIQUE_SECRET_VALUE_837265'
    secret_command, secret_contents, secret_gone = checker_command({'APP_ENV': 'production', 'DATABASE_PASSWORD': secret})
    expect(secret_contents.get('DATABASE_PASSWORD') == secret and secret not in ' '.join(secret_command)
           and secret_gone, 'CHECKER_VALUES_ABSENT_FROM_ARGV')

    # Positive controls: the shipped release Compose result, with and without an explicit false switch.
    expect(rejected({'APP_ENV': 'production'}) is None, 'PRODUCTION_ACCEPTED')
    expect(rejected({'APP_ENV': 'production', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED': 'false',
                     'MARKETPLACE_PAYMENT_TEST_ENABLED': 'false'}) is None, 'EXPLICIT_FALSE_ACCEPTED')

    expect(rejected({'APP_ENV': 'testing'}) == reason, 'TESTING_REJECTED')
    expect(rejected({}) == reason, 'MISSING_APP_ENV_REJECTED')
    expect(rejected({'APP_ENV': 'Production'}) == reason, 'APP_ENV_EXACT')
    expect(rejected({'APP_ENV': 'production '}) == reason, 'APP_ENV_NO_PADDING')
    for key in ('PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED'):
        for value in ('true', 'on', '1', 'TRUE', ''):
            expect(rejected({'APP_ENV': 'production', key: value}) == reason, 'SWITCH_REJECTED:' + key + '=' + value)

    # A service that unsets APP_ENV falls back to nothing, never to the image default.
    removed = deploy.effective_environment(image('APP_ENV=production'), {'APP_ENV': None})
    expect(rejected(removed) == reason, 'UNSET_APP_ENV_REJECTED')

    # PHP-FPM workers inherit the container environment (clear_env = no), but a pool file can replace it.
    expect(inputs() is None, 'SHIPPED_RELEASE_MOUNTS_ACCEPTED')
    expect(inputs(tmpfs=['/tmp', '/var/tmp:size=8m']) is None, 'SCRATCH_TMPFS_ACCEPTED')
    expect(inputs(service={'volumes': mounted('/var/www/runtime/log')}) is None, 'DATA_SUBDIRECTORY_ACCEPTED')
    expect(inputs(service={'environment': {'APP_ENV': 'production', 'PHPRC': None}}) is None, 'UNSET_PHPRC_ACCEPTED')
    for target in ('/usr/local/etc/php-fpm.d/zz-override.conf', '/usr/local/etc/php-fpm.d', '/usr/local/etc/php-fpm.conf',
                   '/usr/local/etc/php/conf.d/zz-override.ini', '/usr/local/etc/php/php.ini', '/usr/local/etc',
                   '/usr/local', '/usr', '/etc/supervisor/supervisord.conf', '/etc/supervisor', '/etc/ld.so.preload',
                   '/usr/local/bin/runtime-entrypoint', '/usr/local/lib/php/extensions', '/var/log/php'):
        expect(inputs(service={'volumes': mounted(target)}) is not None, 'CONFIG_MOUNT_REJECTED:' + target)
        expect(inputs(service={'volumes': mounted(target, 'volume')}) is not None, 'CONFIG_VOLUME_REJECTED:' + target)
        expect(inputs(tmpfs=[target]) is not None, 'CONFIG_TMPFS_REJECTED:' + target)
    for key, value in (('entrypoint', ['php-fpm', '-d', 'variables_order=EGPCS']), ('command', ['php-fpm', '-y', '/tmp/fpm.conf'])):
        expect(inputs(service={key: value}) == reason, 'START_OVERRIDE_REJECTED:' + key)
    # Only an absent or null start key keeps the image's runtime-entrypoint and Supervisor command; an empty
    # list or string is an explicit override that drops them.
    for key in ('entrypoint', 'command'):
        expect(inputs(service={key: None}) is None, 'START_NULL_ACCEPTED:' + key)
        for value in ([], ''):
            expect(inputs(service={key: value}) == reason, 'START_EMPTY_REJECTED:' + key + '=' + repr(value))
    # volumes_from inherits another container's mounts, which the target whitelist never sees.
    for value in (['legacy'], ['container:x'], ['legacy:ro']):
        expect(inputs(service={'volumes_from': value}) == reason, 'VOLUMES_FROM_REJECTED:' + value[0])
    expect(inputs(service={'volumes_from': []}) is None, 'EMPTY_VOLUMES_FROM_ACCEPTED')
    for key in ('PHPRC', 'PHP_INI_SCAN_DIR', 'LD_PRELOAD', 'LD_LIBRARY_PATH', 'LD_AUDIT', 'PATH'):
        expect(inputs(service={'environment': {'APP_ENV': 'production', key: '/tmp'}}) == reason,
               'CONFIG_REDIRECT_REJECTED:' + key)
    # The image resolves runtime-entrypoint, docker-php-entrypoint, php and php-fpm through PATH; another PATH can
    # pick a file from a writable data mount instead of the binaries the offline probe ran.
    expect(inputs(service={'environment': {'APP_ENV': 'production', 'PATH': None}}) is None, 'UNSET_PATH_ACCEPTED')
    # Image-owned directories pass here; require_image_environment then compares them with the probed image.
    for key, value in (('PATH', '/usr/local/bin:/usr/bin'), ('PHP_INI_SCAN_DIR', SCAN_DIR)):
        expect(inputs(service={'environment': {'APP_ENV': 'production', key: value}}) is None,
               'IMAGE_OWNED_DIRECTORIES_ACCEPTED:' + key)
    for value in ('/usr/bin:', ':/usr/bin', '/usr/bin::/bin', 'usr/bin', '/usr/bin:/var/www/runtime'):
        expect(inputs(service={'environment': {'APP_ENV': 'production', 'PATH': value}}) == reason,
               'PATH_WITH_UNOWNED_ENTRY_REJECTED:' + value)
    # The image entrypoint runs as root: it chowns the data directories under `set -eu`, Supervisor writes its pid
    # and socket under /var/run, then drops the workers to www-data. Another user, a dropped capability the
    # entrypoint uses or a read-only root stop the container before any worker starts.
    expect(inputs(service={'user': None, 'cap_drop': [], 'read_only': False}) is None, 'IMAGE_USER_AND_CAPS_ACCEPTED')
    expect(inputs(service={'cap_add': ['INVALID-NAME']}) == reason, 'INVALID_CAP_ADD_REJECTED')
    for key, value in (('user', 'www-data'), ('user', '33:33'), ('user', '33'), ('user', ''), ('user', '0:33'),
                       ('cap_drop', ['ALL']), ('cap_drop', ['CHOWN']), ('cap_drop', ['KILL']),
                       ('cap_drop', ['SETUID']), ('cap_drop', ['SETGID']), ('cap_drop', ['DAC_OVERRIDE']),
                       ('cap_drop', ['FOWNER']), ('cap_drop', ['CAP_CHOWN']), ('cap_drop', ['chown']),
                       ('cap_drop', ['NET_RAW', 'CHOWN']), ('cap_drop', 'CHOWN'), ('cap_drop', ['']),
                       ('read_only', True)):
        expect(inputs(service={key: value}) == reason, 'RUNTIME_IDENTITY_REJECTED:' + key + '=' + repr(value))
    # Root spelled out is the image's own identity; capabilities the entrypoint never uses may be dropped.
    for key, value in (('user', '0'), ('user', '0:0'), ('user', 'root'), ('user', 'root:root'),
                       ('cap_drop', ['NET_RAW']), ('cap_drop', ['CAP_NET_RAW', 'MKNOD', 'AUDIT_WRITE'])):
        expect(inputs(service={key: value}) is None, 'EQUIVALENT_RUNTIME_IDENTITY_ACCEPTED:' + key + '=' + repr(value))

    # The candidate's own PHP must fill $_ENV, or the bare keys the checker read never reach the application.
    found, fake = probe(outputs())
    expect(found is None, 'PROBE_SHIPPED_IMAGE_ACCEPTED')
    # Round 9 adds the fixed-flags phpinfo probe (PHP_BINARY with STARTUP_GATE_FLAGS): seven containers, not six.
    expect(len(fake.created) == 7 and sorted(fake.started) == sorted(fake.created), 'PROBE_RUNS_SEVEN_CONTAINERS')
    expect(sorted(fake.removed) == sorted(fake.created), 'PROBE_REMOVES_EVERY_CONTAINER')
    for argv, _ in fake.created.values():
        expect(argv[argv.index('--entrypoint') + 1:argv.index('--entrypoint') + 3] == ['/bin/sh', 'sha256:' + 'a' * 64]
               and argv[-2] == '-c', 'PROBE_RUNS_IMAGE_SHELL:' + argv[-1])
        for flag in ('--pull=never', '--network=none', '--log-driver=none', '--read-only', '--cap-drop=ALL',
                     '--security-opt=no-new-privileges:true'):
            expect(flag in argv, 'PROBE_FLAG:' + flag + ':' + argv[-1])
        expect(paired(argv, '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777'), 'PROBE_SCRATCH:' + argv[-1])
        expect(not any(flag in argv for flag in ('-e', '--env', '--mount', '-v', '--volume', '--network')),
               'PROBE_NO_INLINE_ENV_OR_MOUNTS:' + argv[-1])
    commands = {argv[-1]: argv for argv, _ in fake.created.values()}
    # Only the four probes that start PHP with the service environment get it, through a private --env-file.
    for command, argv in commands.items():
        expect(('--env-file' in argv) == (command in (FPM_INFO, CLI_INFO, FIXED_INFO, FPM_DUMP)),
               'PROBE_ENV_FILE_ONLY_ON_ENV_PROBES:' + command[:40])
    fixed = {FPM_INFO, CLI_INFO, FIXED_INFO, FPM_DUMP}
    generated = sorted(command for command in commands if command not in fixed)
    scripts = {decoded(command)[0]: decoded(command)[1] for command in generated if decoded(command)}
    expect(fixed <= set(commands) and len(generated) == 3
           and sum(command.startswith('for c in ') for command in generated) == 1
           and set(scripts) == {deploy.FPM_INCLUDE_WALKER, deploy.PATH_WALKER}, 'PROBE_COMMANDS')
    # PHP scripts run with the image's absolute binary and no ini file, which the entrypoint uses as well.
    expect(all(command.startswith(PHP_PREFIX) for command in generated if not command.startswith('for c in ')),
           'PROBE_SCRIPTS_USE_ABSOLUTE_PHP')
    # The walker starts at the file php-fpm -tt reported testing; the PATH lookup names every entrypoint command.
    expect(scripts[deploy.FPM_INCLUDE_WALKER] == [FPM_MAIN], 'PROBE_WALKER_STARTS_AT_MAIN_CONFIG')
    lookup = next(command for command in generated if command.startswith('for c in '))
    expect(lookup.startswith('for c in ' + ' '.join(deploy.ENTRYPOINT_COMMANDS) + ';'), 'PROBE_LOOKS_UP_ENTRYPOINT_COMMANDS')
    # Every php.ini candidate, scan directory, FPM file and command is walked in the image. The binaries are walked
    # as B, which also walks the php.ini names next to them (spelt and resolved); a scan directory as S, which
    # walks every *.ini entry it lists, hidden ones too; include patterns as G.
    walked_arguments = scripts[deploy.PATH_WALKER]
    for path in ('/usr/local/etc/php/php.ini', '/usr/local/etc/php/php-fpm-fcgi.ini', FPM_MAIN,
                 '/usr/local/etc/php-fpm.d/www.conf', '/usr/bin/mkdir', '/usr/local/bin/runtime-entrypoint'):
        expect('P' + path in walked_arguments, 'PROBE_RESOLVES:' + path)
    for binary in ('/usr/local/bin/php', '/usr/local/sbin/php-fpm'):
        expect('B' + binary in walked_arguments, 'PROBE_RESOLVES_BINARY:' + binary)
    expect('S' + SCAN_DIR in walked_arguments, 'PROBE_RESOLVES_SCAN_DIR')
    expect('G' + FPM_INCLUDE in walked_arguments, 'PROBE_RESOLVES_GLOB:' + FPM_INCLUDE)
    # Root probes carry the service's own capability set (Compose cap_add, then cap_drop); the www-data probe
    # always drops them all. Round 9 replaces the fixed DAC_READ_SEARCH grant with this rule.
    for argv, _ in fake.created.values():
        expect(not any(a.startswith('--cap-add') or a == '--cap-add=DAC_READ_SEARCH' for a in argv),
               'PROBE_NO_DEFAULT_CAP_ADD:' + argv[-1])
    granted = ('--cap-add=NET_ADMIN', '--cap-drop=CHOWN', '--cap-drop=KILL')
    found, fake = probe(outputs(), capabilities=granted)
    expect(found is None, 'PROBE_CAPABILITIES_ACCEPTED')
    for argv, _ in fake.created.values():
        root = paired(argv, '--user', '0:0')
        expect(all((flag in argv) == root for flag in granted), 'PROBE_ROOT_CAPABILITIES_ONLY:' + argv[-1])
        expect(argv.count('--cap-drop=ALL') == (0 if root else 1), 'PROBE_NON_ROOT_DROPS_ALL:' + argv[-1])
        expect(root or not any(a.startswith('--cap-add') for a in argv), 'PROBE_NON_ROOT_ADDS_NOTHING')
        if root:
            expect(argv.index('--cap-add=NET_ADMIN') < argv.index('--cap-drop=CHOWN'), 'PROBE_CAP_ADD_BEFORE_DROP')
    # Supervisor starts the FPM master as root (the identity require_image_environment verified) and the CLI
    # workers as www-data; every other probe runs as root too.
    expect(paired(commands[CLI_INFO], '--user', '33:33'), 'PROBE_CLI_AS_WWW_DATA')
    expect(all(paired(argv, '--user', '0:0') for command, argv in commands.items() if command != CLI_INFO),
           'PROBE_FPM_AS_ROOT')
    expect(paired(commands[FIXED_INFO], '--user', '0:0'), 'PROBE_FIXED_INFO_AS_ROOT')
    expect(probe(outputs(fpm=info('FPM/FastCGI', 'egpcs')))[0] is None, 'PROBE_LOWERCASE_E_ACCEPTED')
    # The CLI workers need only $_ENV and $_SERVER (console argv); FPM requests need every superglobal.
    expect(probe(outputs(cli=info('Command Line Interface', 'ES')))[0] is None, 'PROBE_CLI_ES_ACCEPTED')
    expect(probe(outputs(cli=info('Command Line Interface', 'EPCS')))[0] is None, 'PROBE_CLI_EPCS_ACCEPTED')
    expect(probe(outputs(tt=dump(pool('\tphp_value[variables_order] = SCPGE'))))[0] is None,
           'PROBE_POOL_ANY_ORDER_ACCEPTED')
    expect(probe(outputs(tt=dump(pool('\tphp_admin_value[variables_order] = EGPCS', '\tenv[TZ] = UTC'))))[0] is None,
           'PROBE_POOL_E_AND_OTHER_ENV_ACCEPTED')
    # php.ini and conf.d must be image-owned: the probe runs without mounts, so an ini file under a mountable root
    # is absent here yet loaded in production, where it could reset variables_order or prepend code.
    for label, ini, scan in (('IMAGE_PHP_INI', '/usr/local/etc/php/php.ini', SCAN_DIR),
                             ('NO_SCAN_DIR', '(none)', '(none)'),
                             ('TWO_IMAGE_SCAN_DIRS', '(none)', SCAN_DIR + ':/etc/php/extra.d'),
                             ('LOOKALIKE_ROOT', '/var/wwwx/php.ini', '/tmpx/conf.d:/privatex')):
        expect(probe(outputs(fpm=info('FPM/FastCGI', ini=ini, scan=scan),
                             cli=info('Command Line Interface', ini=ini, scan=scan)))[0] is None,
               'PROBE_INI_ACCEPTED:' + label)
    ini_cases = []
    for path in ('/private/php.ini', '/run/application/php.ini', '/var/www/runtime/php.ini', '/var/www/php.ini',
                 '/tmp/php.ini', 'php.ini', '/usr/local/etc/../../../private/php.ini', '/usr/local/etc//php.ini'):
        ini_cases += [('FPM_INI:' + path, outputs(fpm=info('FPM/FastCGI', ini=path))),
                      ('CLI_INI:' + path, outputs(cli=info('Command Line Interface', ini=path)))]
    for path in ('/var/www/runtime/conf.d', '/run/application', '/run', '/tmp/x', '/var/tmp', '/var/www/public/uploads/x',
                 '/var/www/.constant', '/var/www', '/', SCAN_DIR + ':/var/www/runtime', SCAN_DIR + ':', ':' + SCAN_DIR,
                 'conf.d', SCAN_DIR + '/../../../../../private'):
        ini_cases += [('FPM_SCAN:' + path, outputs(fpm=info('FPM/FastCGI', scan=path))),
                      ('CLI_SCAN:' + path, outputs(cli=info('Command Line Interface', scan=path)))]
    ini_cases += [('FPM_INI_LINE_MISSING', outputs(fpm=info('FPM/FastCGI', ini=None))),
                  ('CLI_SCAN_LINE_MISSING', outputs(cli=info('Command Line Interface', scan=None)))]
    # With no php.ini loaded, PHP still looks for one in its configuration directory (and the CLI next to its
    # binary) at every start: a directory under a mountable root is empty offline but filled in production.
    for directory in ('/run/application', '/var/www/runtime', '/private/etc', '/tmp'):
        ini_cases += [('FPM_INI_DIRECTORY:' + directory, outputs(fpm=info('FPM/FastCGI', directory=directory))),
                      ('CLI_INI_DIRECTORY:' + directory, outputs(cli=info('Command Line Interface', directory=directory)))]
    every_command = [COMMAND_DIRS.get(name, '/usr/local/bin') + '/' + name for name in deploy.ENTRYPOINT_COMMANDS]
    # The entrypoint runs mkdir / chown under `set -eu`: a PATH that misses one stops the container.
    path_cases = [('COMMAND_MISSING:' + name, outputs(commands=[line if not line.endswith('/' + name) else '!'
                                                                for line in every_command]))
                  for name in ('mkdir', 'chown', 'rm', 'php-fpm', 'runtime-entrypoint')]
    path_cases += [('COMMAND_IN_DATA_ROOT:/var/www', outputs(commands=['/var/www/runtime/mkdir', *every_command[1:]])),
                   ('COMMAND_IN_DATA_ROOT:/tmp', outputs(commands=[*every_command[:-1], '/tmp/php-fpm'])),
                   ('COMMAND_LOOKUP_SHORT', outputs(commands=every_command[:-1])),
                   ('COMMAND_BUILTIN', outputs(commands=['mkdir', *every_command[1:]])),
                   ('COMMAND_OTHER_NAME', outputs(commands=[*every_command[:-1], '/usr/local/sbin/php-fpm8.2'])),
                   ('COMMAND_PATH_UNNORMALISED', outputs(commands=['/usr/bin/../bin/mkdir', *every_command[1:]]))]
    # Links are followed: an image file that points into a mountable root loads that root's file in production.
    for path, target in (('/usr/local/etc/php/php.ini', '/run/application/php.ini'),
                         ('/usr/local/bin/php.ini', '/private/php.ini'),
                         (SCAN_DIR + '/x.ini', '/var/www/runtime/zz.ini'),
                         ('/usr/local/etc/php-fpm.d/www.conf', '/run/application/www.conf'),
                         ('/usr/local/etc/php-fpm.d/x.conf', '/private/pool.conf'),
                         ('/usr/local/sbin/php-fpm', '/tmp/php-fpm'),
                         ('/usr/bin/chown', '!'),
                         # A link on the way, not only the end point: a mount at /private hides the pool directory
                         # even though the chain leads back into the image.
                         ('/usr/local/etc/php-fpm.d', '/private/d/../../usr/local/etc/pool.d'),
                         ('/usr/local/etc/php', '../../../var/www/../../usr/local/etc/php-real')):
        path_cases.append(('LINK_INTO_MOUNT:' + path, outputs(links={path: target}, scans={
            SCAN_DIR: [*SCANNED[SCAN_DIR], 'x.ini']})))
    # A scan directory under a mountable root fails on the directory itself, even when it links back to an
    # image directory whose files all resolve outside the roots.
    path_cases.append(('SCAN_DIR_LINK_FROM_MOUNT', outputs(
        fpm=info('FPM/FastCGI', scan='/var/www/conf.d'), cli=info('Command Line Interface', scan='/var/www/conf.d'),
        links={'/var/www/conf.d': SCAN_DIR})))
    chain = {f'/usr/local/etc/l{n}': f'/usr/local/etc/l{n + 1}' for n in range(deploy.PATH_LINK_LIMIT)}
    chain['/usr/local/etc/l' + str(deploy.PATH_LINK_LIMIT)] = '/usr/local/etc/php-real'
    path_cases += [('LINK_LIMIT', outputs(links={'/usr/local/etc/php': '/usr/local/etc/l0', **chain})),
                   ('WALKER_RESOLVED_END_MISSING', outputs(walked=lambda lines: lines[:-1])),
                   # Arguments 0 and 8 of the shipped image's walk are the first php.ini path and B/usr/local/bin/php.
                   ('WALKER_PATH_RESOLVED_TOO_FEW', outputs(walked=lambda lines: resolved_dropped(lines, 0))),
                   ('WALKER_BINARY_RESOLVED_TOO_FEW', outputs(walked=lambda lines: resolved_dropped(lines, 8))),
                   ('WALKER_CLOSE_MISSING', outputs(walked=lambda lines: [line for line in lines if line != 'D 3'])),
                   ('WALKER_CLOSE_OUT_OF_ORDER', outputs(walked=lambda lines: ['D 2' if line == 'D 1' else line
                                                                               for line in lines])),
                   ('WALKER_UNKNOWN_KIND', outputs(walked=lambda lines: ['X "/usr"', *lines])),
                   ('WALKER_BAD_JSON', outputs(walked=lambda lines: ['V /private', *lines])),
                   ('WALKER_RELATIVE', outputs(walked=lambda lines: ['R "usr"', *lines]))]
    # php-fpm include= targets must stay image-owned too, wherever the chain leads.
    for label, walker in (('INCLUDE_DATA_ROOT', (*WALKER, 'INCLUDE ' + json.dumps('/var/www/*.conf'), 'END')),
                          ('INCLUDE_CONFIG_ROOT', (*WALKER, 'INCLUDE ' + json.dumps('/run/application/fpm/*.conf'),
                                                   'END')),
                          ('FILE_CONFIG_ROOT', (*WALKER, 'FILE ' + json.dumps('/run/application/x.conf'), 'END')),
                          ('INCLUDE_RELATIVE', (*WALKER, 'INCLUDE ' + json.dumps('pool.d/*.conf'), 'END')),
                          ('INCLUDE_UNREADABLE', (*WALKER, '!', 'END')),
                          ('WALKER_STOPPED', (*WALKER, '!')),
                          ('WALKER_END_MISSING', WALKER),
                          ('WALKER_OTHER_START', ('FILE ' + json.dumps('/usr/local/etc/other.conf'), 'END')),
                          ('WALKER_UNKNOWN_LINE', (*WALKER, 'SKIP ' + json.dumps('/x'), 'END')),
                          ('WALKER_UNQUOTED', (*WALKER, 'FILE /usr/local/etc/x.conf', 'END'))):
        path_cases.append(('FPM_' + label, outputs(walker=walker)))
    path_cases += [('FPM_MAIN_CONFIG_IN_MOUNT', outputs(tt=dump(pool(), main='/var/www/x.conf'))),
                   ('FPM_MAIN_CONFIG_QUOTED', outputs(tt=dump(pool(), main="/usr/local/etc/x'.conf"))),
                   ('FPM_TWO_MAIN_CONFIGS', outputs(tt=dump(pool()) + STAMP + 'configuration file /etc/x.conf test is successful\n'))]
    for label, texts in (
            *ini_cases,
            *path_cases,
            ('FPM_GPCS', outputs(fpm=info('FPM/FastCGI', 'GPCS'))),
            ('FPM_MASTER_GPCS', outputs(fpm=info('FPM/FastCGI', 'EGPCS', 'GPCS'))),
            ('FPM_EPCS', outputs(fpm=info('FPM/FastCGI', 'EPCS'))),
            ('FPM_EGPC', outputs(fpm=info('FPM/FastCGI', 'EGPC'))),
            ('FPM_EGCS', outputs(fpm=info('FPM/FastCGI', 'EGCS'))),
            ('FPM_EGPS', outputs(fpm=info('FPM/FastCGI', 'EGPS'))),
            ('FPM_MASTER_EPCS', outputs(fpm=info('FPM/FastCGI', 'EGPCS', 'EPCS'))),
            ('CLI_GPCS', outputs(cli=info('Command Line Interface', 'GPCS'))),
            ('CLI_EGPC', outputs(cli=info('Command Line Interface', 'EGPC'))),
            ('CLI_MASTER_E', outputs(cli=info('Command Line Interface', 'EGPCS', 'E'))),
            ('CLI_NO_VALUE', outputs(cli=info('Command Line Interface', 'no value'))),
            ('FPM_WRONG_SAPI', outputs(fpm=info('Command Line Interface'))),
            ('CLI_WRONG_SAPI', outputs(cli=info('FPM/FastCGI'))),
            ('FPM_ORDER_MISSING', outputs(fpm='phpinfo()\nServer API => FPM/FastCGI\n')),
            ('CLI_ORDER_TWICE', outputs(cli=info('Command Line Interface', core=('variables_order => GPCS => GPCS',)))),
            ('POOL_ADMIN_GPCS', outputs(tt=dump(pool('\tphp_admin_value[variables_order] = GPCS')))),
            ('POOL_VALUE_GPCS', outputs(tt=dump(pool('\tphp_value[variables_order] = GPCS')))),
            ('POOL_VALUE_EPCS', outputs(tt=dump(pool('\tphp_value[variables_order] = EPCS')))),
            ('POOL_ADMIN_EGPC', outputs(tt=dump(pool('\tphp_admin_value[variables_order] = EGPC')))),
            ('POOL_ADMIN_ES', outputs(tt=dump(pool('\tphp_admin_value[variables_order] = ES')))),
            ('POOL_CLEAR_ENV', outputs(tt=dump(pool(clear_env='yes')))),
            ('POOL_CLEAR_ENV_MISSING', outputs(tt=dump(('www', ['\tuser = www-data'])))),
            ('SECOND_POOL_CLEAR_ENV', outputs(tt=dump(pool(), ('admin', ['\tclear_env = yes'])))),
            ('POOL_ENV_APP_ENV', outputs(tt=dump(pool('\tenv[APP_ENV] = testing')))),
            ('POOL_ENV_MARKETPLACE', outputs(tt=dump(pool('\tenv[MARKETPLACE_ENABLED] = false')))),
            ('POOL_ENV_DATABASE', outputs(tt=dump(pool('\tenv[DATABASE_HOSTNAME] = elsewhere')))),
            ('NO_POOL', outputs(tt=dump())),
            ('EMPTY_DUMP', outputs(tt='')),
            ('ENTRY_BEFORE_SECTION', outputs(tt=dump(pool(), before=('\tclear_env = yes',)))),
            ('UNKNOWN_LINE', outputs(tt='[03-Dec-2026 12:24:59] WARNING: [pool www] something\n' + dump(pool())))):
        found, fake = probe(texts)
        expect(found == reason, 'PROBE_REJECTED:' + label)
        expect(sorted(fake.removed) == sorted(fake.created), 'PROBE_REJECTED_CLEANS_UP:' + label)
    # The scan directory in force must be the one both SAPIs report.
    expect(probe(outputs(), scan_dir=SCAN_DIR)[0] is None, 'PROBE_SCAN_DIR_MATCH_ACCEPTED')
    expect(probe(outputs(), scan_dir='/etc/php/other.d')[0] == reason, 'PROBE_SCAN_DIR_MISMATCH_REJECTED')
    expect(probe(outputs(cli=info('Command Line Interface', scan='/etc/php/other.d')), scan_dir=SCAN_DIR)[0] == reason,
           'PROBE_CLI_SCAN_DIR_MISMATCH_REJECTED')

    # The PHP_INI_SCAN_DIR in force reaches the PHP probes, so they read what production reads.
    # Docker reads each value from its own environment (`-e NAME`), so none enters argv; the Compose service
    # environment reaches the same probes, and an unset (null) key is left out.
    found, fake = probe(outputs(), scan_dir=SCAN_DIR,
                        service_environment={'APP_ENV': 'production', 'TZ': 'Asia/Shanghai', 'UNSET': None})
    expect(found is None, 'PROBE_SERVICE_ENVIRONMENT_ACCEPTED')
    wanted = {'APP_ENV': 'production', 'TZ': 'Asia/Shanghai', 'PHP_INI_SCAN_DIR': SCAN_DIR}
    for container, (argv, _) in fake.created.items():
        command, environment = argv[-1], fake.environments[container]
        if command in (FPM_INFO, CLI_INFO, FIXED_INFO, FPM_DUMP):
            expect(environment is not None and environment['file'] == wanted
                   and environment['unset'] == ['UNSET'] and '--env=UNSET' in argv,
                   'PROBE_SCAN_DIR_PASSED:' + command)
            expect(not any(value in argv for value in wanted.values()) and '--env' not in argv,
                   'PROBE_ENVIRONMENT_NOT_IN_ARGV:' + command)
        else:
            expect('-e' not in argv and environment is None, 'PROBE_SCRIPTS_WITHOUT_SERVICE_ENVIRONMENT:' + command)
        expect(not any(value in ' '.join(argv) for value in ('production', 'Asia/Shanghai')),
               'PROBE_VALUES_ABSENT_FROM_ARGV')
        if '--env-file' in argv:
            expect(not os.path.exists(argv[argv.index('--env-file') + 1]), 'PROBE_ENV_FILE_REMOVED')
    expect('UNSET' not in deploy.effective_environment(image('UNSET=image-default'), {'UNSET': None}),
           'NULL_REMOVES_IMAGE_DEFAULT')
    collision = 'MARKETPLACE_TEST_NULL_COLLISION_R9'
    previous = os.environ.get(collision)
    os.environ[collision] = 'local-value'
    try:
        expect(probe(outputs(), service_environment={collision: None})[0] == reason,
               'NULL_LOCAL_ENVIRONMENT_REJECTED')
    finally:
        if previous is None:
            del os.environ[collision]
        else:
            os.environ[collision] = previous
    expect(probe(outputs(), service_environment={'R9_VALUE': 'first\nsecond'})[0] == reason,
           'ENVIRONMENT_NEWLINE_REJECTED')
    secret = 'R9_PROBE_SECRET_VALUE_925673'
    found, secret_fake = probe(outputs(), service_environment={'R9_SECRET': secret})
    expect(found is None and all(secret not in ' '.join(argv) for argv, _ in secret_fake.created.values())
           and all(environment is None or environment['file'].get('R9_SECRET') == secret
                   for environment in secret_fake.environments.values()), 'PROBE_SECRET_ABSENT_FROM_ARGV')
    # runtime-entrypoint runs /usr/local/bin/php itself: a PATH that finds PHP elsewhere is not what starts.
    every_command = [COMMAND_DIRS.get(name, '/usr/local/bin') + '/' + name for name in deploy.ENTRYPOINT_COMMANDS]
    elsewhere = [line if not line.endswith('/php') else '/usr/bin/php' for line in every_command]
    expect(probe(outputs(commands=elsewhere))[0] == reason, 'PROBE_PHP_ELSEWHERE_REJECTED')
    # A link to that binary is the same program: both resolve to one file.
    expect(probe(outputs(commands=elsewhere, links={'/usr/bin/php': '/usr/local/bin/php'}))[0] is None,
           'PROBE_PHP_LINK_ACCEPTED')
    # `command -v` joins a PATH entry spelt `/usr/local/bin/` and the name as `/usr/local/bin//php`: the same file.
    found, fake = probe(outputs(commands=DOUBLED_COMMANDS))
    expect(found is None, 'PROBE_COMMAND_DOUBLE_SLASH_ACCEPTED')
    walked_arguments = next(script[1] for script in map(decoded, (argv[-1] for argv, _ in fake.created.values()))
                            if script and script[0] == deploy.PATH_WALKER)
    expect('B/usr/local/bin/php' in walked_arguments and not any('//' in a for a in walked_arguments),
           'PROBE_COMMAND_DOUBLE_SLASH_NORMALISED')
    # A pool that chroots needs SYS_CHROOT; php-fpm -tt never starts a worker, so only the pair is refused.
    chrooted = outputs(tt=dump(pool(chroot='/var/www')))
    expect(probe(chrooted, dropped=frozenset({'SYS_CHROOT'}))[0] == reason, 'PROBE_CHROOT_WITHOUT_CAPABILITY_REJECTED')
    expect(probe(chrooted)[0] is None, 'PROBE_CHROOT_WITH_CAPABILITY_ACCEPTED')
    expect(probe(outputs(), dropped=frozenset({'SYS_CHROOT'}))[0] is None, 'PROBE_SYS_CHROOT_DROPPED_ACCEPTED')
    # Every PATH directory is walked, with each command name in it: a directory that is a mount (or links into
    # one) is empty offline, and a name in an earlier directory that dangles into a mount wins in production.
    directories = ('/opt/bin', '/usr/local/sbin', '/usr/local/bin', '/usr/bin')
    expect(probe(outputs(), path_directories=directories)[0] is None, 'PROBE_PATH_DIRECTORIES_ACCEPTED')
    for label, links in (('DIRECTORY_LINK', {'/opt/bin': '/var/www/bin'}),
                         ('DIRECTORY_THROUGH_MOUNT', {'/opt/bin': '/private/x/../../usr/bin'}),
                         ('DANGLING_EARLIER_COMMAND', {'/opt/bin/php-fpm': '/var/www/runtime/php-fpm'}),
                         ('UNREADABLE_EARLIER_COMMAND', {'/opt/bin/mkdir': '!'})):
        found, fake = probe(outputs(links=links), path_directories=directories)
        expect(found == reason, 'PROBE_PATH_REJECTED:' + label)
        expect(sorted(fake.removed) == sorted(fake.created), 'PROBE_PATH_REJECTED_CLEANS_UP:' + label)
    # A directory name with characters a shell or regex would treat specially is still just a directory.
    expect(probe(outputs(), path_directories=('/opt/c++/bin', *directories))[0] is None, 'PROBE_PATH_PLUS_ACCEPTED')

    # Both SAPIs need pdo_mysql: a scan directory that drops the driver's ini leaves the application offline.
    for label, change in (('FPM_SQLITE_ONLY', {'fpm': info('FPM/FastCGI', pdo='sqlite')}),
                          ('FPM_NO_PDO', {'fpm': info('FPM/FastCGI', pdo=None)}),
                          ('FPM_LOOKALIKE', {'fpm': info('FPM/FastCGI', pdo='sqlite, mysqlx')}),
                          ('CLI_SQLITE_ONLY', {'cli': info('Command Line Interface', pdo='sqlite')}),
                          ('CLI_NO_PDO', {'cli': info('Command Line Interface', pdo=None)})):
        expect(probe(outputs(**change))[0] == reason, 'PROBE_PDO_MYSQL_MISSING_REJECTED:' + label)
    expect(probe(outputs(fixed=info('Command Line Interface', pdo='sqlite')))[0] == reason,
           'PROBE_FIXED_PDO_MYSQL_MISSING_REJECTED')
    expect(probe(outputs(fpm=info('FPM/FastCGI', pdo='mysql'), cli=info('Command Line Interface', pdo='mysql')))[0]
           is None, 'PROBE_PDO_MYSQL_ONLY_ACCEPTED')

    # The path walker's other outcomes: a path that cannot be looked up, a scan directory that cannot be listed,
    # and a path that simply does not exist (nothing to load now or after the mounts).
    expect(probe(outputs(denied=frozenset({'/usr/local/etc/php'})))[0] == reason, 'PROBE_PATH_DENIED_REJECTED')
    expect(probe(outputs(scans={SCAN_DIR: None}))[0] == reason, 'PROBE_SCAN_DIR_UNLISTABLE_REJECTED')
    expect(probe(outputs(absent=frozenset({'/usr/local/etc/php/php.ini'})))[0] is None, 'PROBE_PATH_ABSENT_ACCEPTED')

    # An include pattern with '*' in a directory level is expanded inside the image: every directory it matches
    # is walked, so an image-owned layout passes and a matched directory that links into a mount does not, even
    # when it holds no file the include walker reported.
    nested = '/usr/local/etc/pools/*/www.conf'
    nested_walker = (*WALKER, 'INCLUDE ' + json.dumps(nested), 'FILE ' + json.dumps('/usr/local/etc/pools/a/www.conf'),
                     'END')
    expanded = {nested: ([('/usr/local/etc/pools', '*/www.conf'),
                          ('/usr/local/etc/pools/a', 'www.conf'),
                          ('/usr/local/etc/pools/b', 'www.conf')], ['/usr/local/etc/pools/a/www.conf'])}
    expect(probe(outputs(walker=nested_walker, globs=expanded))[0] is None, 'PROBE_NESTED_INCLUDE_ACCEPTED')
    expect(probe(outputs(walker=nested_walker, globs=expanded, links={'/usr/local/etc/pools/b': '/var/www/pools'}))[0]
           == reason, 'PROBE_NESTED_INCLUDE_LINK_INTO_MOUNT_REJECTED')
    var_pattern = '/var/lib/r9-pools/*/www.conf'
    var_walker = (*WALKER, 'INCLUDE ' + json.dumps(var_pattern), 'END')
    var_glob = {var_pattern: ([('/var/lib/r9-pools', '*/www.conf'),
                               ('/var/lib/r9-pools/a', 'www.conf')], [])}
    expect(probe(outputs(walker=var_walker, globs=var_glob))[0] is None,
           'GLOB_VAR_LIB_INTERMEDIATE_ACCEPTED')
    expect(probe(outputs(walker=var_walker, globs=var_glob,
                         links={'/var/lib/r9-pools/a': '/var/www/runtime/r9'}))[0] == reason,
           'GLOB_MOUNT_INTERMEDIATE_REJECTED')

    # The hashed sources must open for UID 33 at their literal paths.
    found, fake = probe(outputs(), call=deploy.require_sources_readable)
    expect(found is None, 'READABLE_ACCEPTED')
    (argv, _), = fake.created.values()
    expect(paired(argv, '--user', '33:33') and '--network=none' in argv, 'READABLE_RUNS_AS_UID_33_OFFLINE')
    expect(sorted(fake.removed) == sorted(fake.created), 'READABLE_CLEANS_UP')
    for label, lines in (('UNREADABLE', (*READABLE[:-1], 'UNREADABLE')),
                         ('LINKED', ('/private/x.php', *READABLE[1:])),
                         ('DANGLING', ('!', *READABLE[1:])),
                         ('SHORT', READABLE[:-1]),
                         ('EXTRA', (*READABLE, 'READABLE'))):
        found, fake = probe(outputs(readable=lines), call=deploy.require_sources_readable)
        expect(found == 'RELEASE_IDENTITY_INVALID', 'READABLE_REJECTED:' + label)
        expect(sorted(fake.removed) == sorted(fake.created), 'READABLE_REJECTED_CLEANS_UP:' + label)

    # End to end through main(): rejection happens before the checker (and its database connection) starts.
    code, receipt, calls, fake = run_main({'APP_ENV': 'testing'})
    expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': reason, 'changes_may_have_occurred': False},
           'MAIN_REJECTS_TESTING')
    expect(not any(isinstance(call, tuple) for call in calls), 'MAIN_TESTING_NEVER_CHECKS_TARGET')
    expect(not fake.created, 'MAIN_TESTING_STARTS_NO_CONTAINER')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, ('PHP_MARKETPLACE_PAYMENT_TEST_ENABLED=true',))
    expect(code == 2 and receipt.get('reason') == reason, 'MAIN_REJECTS_IMAGE_SWITCH')
    expect(not any(isinstance(call, tuple) for call in calls), 'MAIN_SWITCH_NEVER_CHECKS_TARGET')
    expect(not fake.created, 'MAIN_SWITCH_STARTS_NO_CONTAINER')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, texts=outputs(fpm=info('FPM/FastCGI', 'GPCS')))
    expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': reason, 'changes_may_have_occurred': False},
           'MAIN_REJECTS_CANDIDATE_WITHOUT_E')
    expect(not calls, 'MAIN_CANDIDATE_WITHOUT_E_NEVER_CHECKS_TARGET')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'})
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_PRODUCTION_CHECKED')
    expect(('check', {'APP_ENV': 'production'}) in calls, 'MAIN_PRODUCTION_REACHES_CHECKER')
    # The fixed-binary -i probe adds one configuration container before readability.
    expect(len(fake.created) == 8 and calls[0] == 'manifest', 'MAIN_PROBES_BEFORE_MANIFEST')
    expect(sorted(fake.removed) == sorted(fake.created), 'MAIN_PROBES_CLEAN_UP')
    expect(calls[1] == 'sources', 'MAIN_HASHES_CANDIDATE_BEFORE_CHECKER')
    expect((decoded(fake.created[fake.started[-1]][0][-1]) or ('',))[0] == deploy.READABLE_SCRIPT,
           'MAIN_READABILITY_PROBE_LAST')
    # The Compose service environment main() resolved is what the PHP probes run with.
    code, receipt, calls, fake = run_main({'APP_ENV': 'production', 'TZ': 'UTC'})
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_SERVICE_ENVIRONMENT_CHECKED')
    probed = [fake.environments[container] for container, (argv, _) in fake.created.items()
              if argv[-1] in (FPM_INFO, CLI_INFO, FIXED_INFO, FPM_DUMP)]
    # The fixed-binary -i probe also receives the service environment.
    expect(len(probed) == 4 and all(environment and environment['file'].get('APP_ENV') == 'production'
                                    and environment['file'].get('TZ') == 'UTC' for environment in probed),
           'MAIN_SERVICE_ENVIRONMENT_REACHES_PROBES')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'},
                                           service={'cap_add': ['NET_ADMIN'], 'cap_drop': ['NET_RAW']})
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_SERVICE_CAPABILITIES_ACCEPTED')
    for argv, _ in fake.created.values():
        root = paired(argv, '--user', '0:0')
        expect(('--cap-add=NET_ADMIN' in argv) == root and ('--cap-drop=NET_RAW' in argv) == root
               and ('--cap-drop=ALL' in argv) == (not root), 'MAIN_SERVICE_CAPABILITIES_PROPAGATED')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production', 'PATH': None})
    expect(code == 2 and receipt.get('reason') == reason, 'MAIN_NULL_PATH_REJECTED')
    # Review round 9: a PHP that prints phpinfo and then exits non-zero must fail its probe, not pass through the
    # filter's exit status. Stand-in binary: `sh -c '...' -i` prints a phpinfo line, then exits 1.
    shell = shutil.which('sh')
    expect(shell is not None, 'SHELL_AVAILABLE_FOR_PROBE_STATUS')
    with tempfile.TemporaryDirectory() as scratch:
        failing = deploy.info_probe_command('sh', " -c 'echo phpinfo; exit 1'").replace(
            deploy.PHPINFO_SCRATCH, PurePosixPath(Path(scratch, 'phpinfo').as_posix()).as_posix())
        result = subprocess.run([shell, '-c', failing], capture_output=True, timeout=60)
    expect(result.returncode == 1 and result.stdout == b'', 'PROBE_PHP_FAILURE_FAILS_PROBE')
    expect(deploy.PHPINFO_SCRATCH.startswith(deploy.PROBE_TMPFS.split(':', 1)[0] + '/'), 'PHPINFO_SCRATCH_ON_TMPFS')
    # Windows Python before 3.12.4 creates the 0o700 env-file folder without an owner-only ACL (CVE-2024-4030).
    final = lambda *v: type('V', (tuple,), {'releaselevel': 'final'})(v)
    alpha = type('V', (tuple,), {'releaselevel': 'alpha'})((3, 13, 0))
    for version, rejected in ((final(3, 12, 3), True), (final(3, 12, 4), False), (alpha, True),
                              (final(3, 14, 0), False)):
        original_sys, argv, output = deploy.sys, sys.argv, io.StringIO()
        deploy.sys = type('Sys', (), {'version_info': version, 'platform': 'win32'})()
        sys.argv = ['deploy-marketplace.py', '--compose-file', 'missing.yml', '--env-file', 'missing.env',
                    '--checker-image', 'not-an-image-id']
        try:
            with contextlib.redirect_stdout(output):
                code = deploy.main()
        finally:
            deploy.sys, sys.argv = original_sys, argv
        printed = json.loads(output.getvalue().strip().splitlines()[-1])
        expect(code == 2 and (printed.get('reason') == 'PYTHON_VERSION_UNSUPPORTED') == rejected,
               'WINDOWS_PYTHON_GATE:' + '.'.join(map(str, version)))
    # An image PATH with a '+' in a directory name is walked like any other.
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, (
        'PATH=/opt/c++/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',))
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_PATH_WITH_PLUS_CHECKED')
    # Every directory of the PATH in force, and each entrypoint command name in it, is walked too.
    walked_arguments = next(script[1] for script in map(decoded, (argv[-1] for argv, _ in fake.created.values()))
                            if script and script[0] == deploy.PATH_WALKER)
    expect({'P/usr/sbin', 'P/bin', 'P/usr/sbin/php', 'P/bin/runtime-entrypoint'} <= set(walked_arguments),
           'MAIN_WALKS_PATH_DIRECTORIES')
    # A candidate whose table probe or startup gate differs from the checker's copy is refused before any up:
    # the checker could pass a target the candidate's own gate then refuses after the old service is replaced.
    for name in CHECKER_SOURCES:
        for apply in (False, True):
            code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, sources={name: 'f' * 64}, apply=apply)
            label = ':' + name + (':APPLY' if apply else '')
            expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': 'RELEASE_IDENTITY_INVALID',
                                             'changes_may_have_occurred': False}, 'MAIN_REJECTS_SOURCE_MISMATCH' + label)
            expect(calls.count(('check', {'APP_ENV': 'production'})) == 1,
                   'MAIN_SOURCE_MISMATCH_STOPS_AFTER_FIRST_CHECK' + label)
    # Bytes that match but that UID 33 cannot open would load fine for the checker and fail in the worker.
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'},
                                          texts=outputs(readable=(*READABLE[:-1], 'UNREADABLE')))
    expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': 'RELEASE_IDENTITY_INVALID',
                                     'changes_may_have_occurred': False}, 'MAIN_REJECTS_UNREADABLE_SOURCE')
    expect(calls == ['manifest', 'sources'], 'MAIN_UNREADABLE_SOURCE_NEVER_CHECKS_TARGET')
    expect(sorted(fake.removed) == sorted(fake.created), 'MAIN_UNREADABLE_SOURCE_CLEANS_UP')
    # Repeating what the image already sets, or running as the image's own root identity, changes nothing.
    image_path = IMAGE_PATH.split('=', 1)[1]
    for label, service, image_environment, user in (
            ('COMPOSE_SAME_PATH', {'PATH': image_path}, (), None),
            ('IMAGE_SCAN_DIR', {}, ('PHP_INI_SCAN_DIR=' + SCAN_DIR,), None),
            ('COMPOSE_SCAN_DIR', {'PHP_INI_SCAN_DIR': SCAN_DIR}, (), None),
            ('COMPOSE_SAME_SCAN_DIR', {'PHP_INI_SCAN_DIR': SCAN_DIR}, ('PHP_INI_SCAN_DIR=' + SCAN_DIR,), None),
            ('IMAGE_USER_0:0', {}, (), '0:0'),
            ('IMAGE_USER_ROOT', {}, (), 'root')):
        code, receipt, calls, fake = run_main({'APP_ENV': 'production', **service}, image_environment, image_user=user)
        expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_EQUIVALENT_ACCEPTED:' + label)
    # A trailing '/' on a PATH entry: the image's lookup prints `dir//name` (what tianli/crmeb-php:acceptance's
    # dash does), which names the same files.
    code, receipt, calls, fake = run_main(
        {'APP_ENV': 'production'}, ('PATH=/usr/local/sbin:/usr/local/bin/:/usr/sbin:/usr/bin:/sbin:/bin',),
        texts=outputs(commands=DOUBLED_COMMANDS))
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_EQUIVALENT_ACCEPTED:IMAGE_PATH_TRAILING_SLASH')
    # Compose's user is the identity in force: root there runs the entrypoint as root whatever the image says.
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, image_user='33:33', service={'user': '0:0'})
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_COMPOSE_ROOT_OVER_IMAGE_USER_ACCEPTED')
    # Compose's cap_drop reaches the pool check.
    for label, service, texts, accepted in (
            ('CHROOT_DROPPED', {'cap_drop': ['CAP_SYS_CHROOT']}, outputs(tt=dump(pool(chroot='/var/www'))), False),
            ('CHROOT_KEPT', {'cap_drop': ['NET_RAW']}, outputs(tt=dump(pool(chroot='/var/www'))), True),
            ('NO_CHROOT_DROPPED', {'cap_drop': ['SYS_CHROOT']}, outputs(), True)):
        code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, texts=texts, service=service)
        expect((code == 0) == accepted and (accepted or receipt.get('reason') == reason), 'MAIN_CHROOT:' + label)
    # A scan directory PHP does not report, another PATH, or a non-root image user is refused before the checker.
    for label, service, image_environment, user, probes in (
            ('COMPOSE_OTHER_SCAN_DIR', {'PHP_INI_SCAN_DIR': '/etc/php/other.d'}, (), None, True),
            ('IMAGE_OTHER_SCAN_DIR', {}, ('PHP_INI_SCAN_DIR=/etc/php/other.d',), None, True),
            ('COMPOSE_SCAN_DIR_UNSET', {'PHP_INI_SCAN_DIR': None}, ('PHP_INI_SCAN_DIR=' + SCAN_DIR,), None, False),
            ('COMPOSE_OTHER_PATH', {'PATH': '/usr/local/bin:/usr/bin'}, (), None, False),
            ('IMAGE_PATH_EMPTY', {}, ('PATH=',), None, False),
            ('IMAGE_PATH_MOUNT', {}, ('PATH=/usr/local/bin:/var/www/runtime',), None, False),
            ('IMAGE_USER_WWW_DATA', {}, (), 'www-data', False),
            ('IMAGE_USER_33', {}, (), '33:33', False)):
        code, receipt, calls, fake = run_main({'APP_ENV': 'production', **service}, image_environment, image_user=user)
        expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': reason, 'changes_may_have_occurred': False},
               'MAIN_REJECTS_IMAGE_IDENTITY:' + label)
        expect(not calls and bool(fake.created) == probes, 'MAIN_IMAGE_IDENTITY_NEVER_CHECKS_TARGET:' + label)
        expect(sorted(fake.removed) == sorted(fake.created), 'MAIN_IMAGE_IDENTITY_CLEANS_UP:' + label)
    # The acceptance image's own Env (PHP_INI_DIR is a build-time path PHP itself never reads).
    shipped_env = ('PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'PHPIZE_DEPS=autoconf file g++',
                   'PHP_INI_DIR=/usr/local/etc/php', 'PHP_LDFLAGS=-Wl,-O1 -pie', 'PHP_VERSION=8.2.30')
    code, receipt, calls, fake = run_main({'APP_ENV': 'production'}, shipped_env)
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_SHIPPED_IMAGE_ENV_CHECKED')
    # An image-set loader variable can point into a data volume: missing in the offline probe, loaded in production.
    # Compose cannot clear it either (a null only drops the key from the merged environment checked here).
    for entry in ('PHPRC=/var/www/runtime', 'PHPRC=/usr/local/etc/php', 'PHP_INI_SCAN_DIR=' + SCAN_DIR + ':/private',
                  'PHP_INI_SCAN_DIR=', 'LD_PRELOAD=/private/x.so', 'LD_LIBRARY_PATH=/var/www/runtime', 'LD_AUDIT=/tmp/a.so'):
        for service in ({'APP_ENV': 'production'}, {'APP_ENV': 'production', entry.split('=', 1)[0]: None}):
            code, receipt, calls, fake = run_main(service, (*shipped_env, entry))
            label = entry + (':UNSET' if len(service) > 1 else '')
            expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': reason, 'changes_may_have_occurred': False},
                   'MAIN_REJECTS_IMAGE_LOADER_ENV:' + label)
            expect(not calls and not fake.created, 'MAIN_IMAGE_LOADER_ENV_STARTS_NOTHING:' + label)

    print(json.dumps({'status': 'PASS', 'assertions': assertions, 'checker_image_run': 'NOT RUN'}))
except Exception as error:
    print(json.dumps({'status': 'FAIL', 'class': type(error).__name__, 'detail': str(error)}))
    raise SystemExit(1)
