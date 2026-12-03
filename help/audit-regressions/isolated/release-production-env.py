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
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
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
    """Return the docker create argv check_target builds; nothing is started."""
    seen = []

    class Stop(Exception):
        pass

    def fake_invoke(argv, **_):
        seen.append(argv)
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
    return seen[0]


def paired(argv, flag, value):
    return any(argv[i] == flag and argv[i + 1] == value for i in range(len(argv) - 1))


def mounted(target, kind='bind'):
    return lambda volumes: [*volumes, {'type': kind, 'source': str(ROOT), 'target': target}]


FPM_INFO, CLI_INFO, FPM_DUMP = 'exec php-fpm -i', 'exec php -i', 'exec php-fpm -tt 2>&1'
STAMP = '[03-Dec-2026 12:24:59] NOTICE: '


SCAN_DIR = '/usr/local/etc/php/conf.d'


def info(api, order='EGPCS', master=None, ini='(none)', scan=SCAN_DIR, directory='/usr/local/etc/php'):
    """phpinfo() text as `php -i` / `php-fpm -i` print it, with the look-alike SAPI line and the ini path block
    of tianli/crmeb-php:acceptance (no php.ini, image conf.d); ini / scan None drops that line."""
    paths = ['Configuration File (php.ini) Path => ' + directory]
    paths += [] if ini is None else ['Loaded Configuration File => ' + ini]
    paths += [] if scan is None else ['Scan this dir for additional .ini files => ' + scan]
    paths += ['Additional .ini files parsed => ' + SCAN_DIR + '/docker-fpm.ini,',
              SCAN_DIR + '/docker-php-ext-sodium.ini', '']
    return ('phpinfo()\nPHP Version => 8.2.30\n\nSystem => Linux\nServer API => ' + api + '\n'
            'Server API (SAPI) Abstraction Layer => something else\n' + '\n'.join(paths) + '\nCore\n\n'
            'variables_order => ' + order + ' => ' + (order if master is None else master) + '\n'
            'zend.enable_gc => On => On\n')


FPM_MAIN = '/usr/local/etc/php-fpm.conf'


def dump(*pools, before=(), main=FPM_MAIN):
    """`php-fpm -tt 2>&1`: every NOTICE line twice, blank NOTICE between sections, success line last."""
    body = [*before, '[global]', '\tpid = undefined', '\terror_log = /proc/self/fd/2', ' ']
    for name, entries in pools:
        body += ['[' + name + ']', *entries, ' ']
    lines = [STAMP + line for line in body for _ in (0, 1)]
    success = STAMP + 'configuration file ' + main + ' test is successful'
    return '\n'.join([*lines, success, '', success, '']) + '\n'


def pool(*extra, clear_env='no'):
    return ('www', ['\tuser = www-data', '\tlisten = 9000', '\tclear_env = ' + clear_env, *extra,
                    '\tsecurity.limit_extensions = .php .phar'])


# What tianli/crmeb-php:acceptance reports: php-fpm.conf includes the image's pool directory, and its PATH finds
# the entrypoint, php and coreutils in these directories.
WALKER = ('FILE ' + FPM_MAIN, 'INCLUDE /usr/local/etc/php-fpm.d/*.conf', 'FILE /usr/local/etc/php-fpm.d/www.conf')
COMMAND_DIRS = {'mkdir': '/usr/bin', 'chown': '/usr/bin', 'rm': '/usr/bin', 'php-fpm': '/usr/local/sbin'}
READABLE = (*deploy.CANDIDATE_SOURCES.values(), deploy.MANIFEST_PATH, 'READABLE')


def text(lines):
    return '\n'.join(lines) + '\n'


def outputs(walker=(*WALKER, 'END'), commands=None, links=None, resolved_end='END', readable=READABLE, **changes):
    """Fixed phpinfo / -tt texts, plus a responder for the generated scripts: the include walker, the PATH lookup,
    the readlink resolver (links maps a path or glob match to what readlink -m prints) and the readability check."""
    value = {FPM_INFO: info('FPM/FastCGI'), CLI_INFO: info('Command Line Interface'), FPM_DUMP: dump(pool())}
    names = {'fpm': FPM_INFO, 'cli': CLI_INFO, 'tt': FPM_DUMP}
    value.update({names[key]: body for key, body in changes.items()})
    links = links or {}

    def resolve(script):
        out = []
        for line in script.splitlines()[1:]:
            if line.startswith("r '") and line.endswith("'"):
                out.append(links.get(line[3:-1], line[3:-1]))
            elif line.startswith('for f in ') and line.endswith('; do r "$f"; done'):
                match = line[len('for f in '):-len('; do r "$f"; done')].replace('*', 'x')
                out.append(links.get(match, match))
            else:
                expect(line == 'echo END', 'RESOLVER_SCRIPT_SHAPE')
        return text(out + ([resolved_end] if resolved_end else []))

    def respond(command):
        if command.startswith('exec php -n -r \'eval(base64_decode("'):
            return text(walker)
        if command.startswith('for c in '):
            return text(commands if commands is not None else
                        [COMMAND_DIRS.get(name, '/usr/local/bin') + '/' + name for name in deploy.ENTRYPOINT_COMMANDS])
        if command.startswith('r() { readlink -m -- "$1" 2>/dev/null || echo \'!\'; }\n'):
            return resolve(command)
        if command.startswith("for p in '"):
            return text(readable)
        raise AssertionError('UNEXPECTED_PROBE:' + command[:40])

    value['*'] = respond
    return value


class FakeDocker:
    """create / start --attach / cp / container inspect / rm for the offline probes; anything else fails."""

    def __init__(self, texts, files=None):
        self.texts, self.created, self.started, self.removed = texts, {}, [], []
        self.files, self.copied = files or {}, []

    def __call__(self, argv, **_):
        if argv[1] == 'create':
            container = uuid.uuid4().hex * 2
            ownership = argv[argv.index('--label') + 1].split('=', 1)[1]
            self.created[container] = (argv, ownership)
            return (container + '\n').encode()
        if argv[1:3] == ['start', '--attach'] and len(argv) == 4:
            self.started.append(argv[3])
            command = self.created[argv[3]][0][-1]
            return (self.texts[command] if command in self.texts else self.texts['*'](command)).encode()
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


def probe(texts, scan_dir=None, call=None):
    """Run the candidate configuration probe (or `call`) against fake Docker; return (reason or None, fake)."""
    fake = FakeDocker(texts)
    original = deploy.invoke
    deploy.invoke = fake
    try:
        if call is None:
            deploy.require_candidate_reads_environment('docker-fake', 'sha256:' + 'a' * 64, scan_dir)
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
             image_user=None, sources=None):
    """Drive main() with every Docker touchpoint replaced; record whether the checker would start.

    The fake image carries the acceptance image's PATH unless image_environment sets one; the candidate's four
    source hashes equal the checker's unless `sources` overrides some (candidate_hash sets the combined one)."""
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
    compose = {'name': 'release', 'services': {'phpfpm': {'image': 'php'}, 'nginx': {'image': 'nginx'}}}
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
    command = checker_command({'APP_ENV': 'production', 'MARKETPLACE_SELF_OPERATED_MER_ID': '9'})
    expect(paired(command, '-d', 'variables_order=EGPCS'), 'CHECKER_VARIABLES_ORDER_PINNED')
    expect(paired(command, '-e', 'MARKETPLACE_SELF_OPERATED_MER_ID'), 'CHECKER_RECEIVES_BARE_SELF_ID')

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
    expect(len(fake.created) == 6 and sorted(fake.started) == sorted(fake.created), 'PROBE_RUNS_SIX_CONTAINERS')
    expect(sorted(fake.removed) == sorted(fake.created), 'PROBE_REMOVES_EVERY_CONTAINER')
    for argv, _ in fake.created.values():
        expect(argv[argv.index('--entrypoint') + 1:argv.index('--entrypoint') + 3] == ['/bin/sh', 'sha256:' + 'a' * 64]
               and argv[-2] == '-c', 'PROBE_RUNS_IMAGE_SHELL:' + argv[-1])
        for flag in ('--pull=never', '--network=none', '--read-only', '--cap-drop=ALL',
                     '--security-opt=no-new-privileges:true'):
            expect(flag in argv, 'PROBE_FLAG:' + flag + ':' + argv[-1])
        expect(paired(argv, '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777'), 'PROBE_SCRATCH:' + argv[-1])
        expect(not any(flag in argv for flag in ('-e', '--env', '--env-file', '--mount', '-v', '--volume', '--network')),
               'PROBE_NO_ENV_OR_MOUNTS:' + argv[-1])
    commands = {argv[-1]: argv for argv, _ in fake.created.values()}
    fixed = {FPM_INFO, CLI_INFO, FPM_DUMP}
    generated = sorted(command for command in commands if command not in fixed)
    expect(fixed <= set(commands) and len(generated) == 3
           and [sum(command.startswith(prefix) for command in generated)
                for prefix in ('exec php -n -r ', 'for c in ', 'r() { ')] == [1, 1, 1], 'PROBE_COMMANDS')
    # The walker starts at the file php-fpm -tt reported testing; the PATH lookup names every entrypoint command.
    walker = next(command for command in generated if command.startswith('exec php -n -r '))
    expect(walker.endswith("-- '" + FPM_MAIN + "'"), 'PROBE_WALKER_STARTS_AT_MAIN_CONFIG')
    lookup = next(command for command in generated if command.startswith('for c in '))
    expect(lookup.startswith('for c in ' + ' '.join(deploy.ENTRYPOINT_COMMANDS) + ';'), 'PROBE_LOOKS_UP_ENTRYPOINT_COMMANDS')
    # Every php.ini candidate, scanned glob, FPM file and command is resolved in the image.
    resolver = next(command for command in generated if command.startswith('r() { '))
    for path in ('/usr/local/etc/php/php.ini', '/usr/local/etc/php/php-fpm-fcgi.ini', '/usr/local/bin/php.ini',
                 '/usr/local/sbin/php-fpm.ini', FPM_MAIN, '/usr/local/etc/php-fpm.d/www.conf', '/usr/bin/mkdir',
                 '/usr/local/bin/runtime-entrypoint'):
        expect("\nr '" + path + "'\n" in resolver, 'PROBE_RESOLVES:' + path)
    for pattern in (SCAN_DIR + '/*.ini', SCAN_DIR + '/.*.ini', '/usr/local/etc/php-fpm.d/*.conf'):
        expect('\nfor f in ' + pattern + '; do r "$f"; done\n' in resolver, 'PROBE_RESOLVES_GLOB:' + pattern)
    # Supervisor starts the FPM master as the image user and the CLI workers as www-data.
    expect(paired(commands[CLI_INFO], '--user', '33:33'), 'PROBE_CLI_AS_WWW_DATA')
    expect([command for command, argv in commands.items() if '--user' in argv] == [CLI_INFO], 'PROBE_FPM_AS_IMAGE_USER')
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
                   ('COMMAND_BUILTIN', outputs(commands=['mkdir', *every_command[1:]]))]
    # Links are followed: an image file that points into a mountable root loads that root's file in production.
    for path, target in (('/usr/local/etc/php/php.ini', '/run/application/php.ini'),
                         ('/usr/local/bin/php.ini', '/private/php.ini'),
                         (SCAN_DIR + '/x.ini', '/var/www/runtime/zz.ini'),
                         ('/usr/local/etc/php-fpm.d/www.conf', '/run/application/www.conf'),
                         ('/usr/local/etc/php-fpm.d/x.conf', '/private/pool.conf'),
                         ('/usr/local/sbin/php-fpm', '/tmp/php-fpm'),
                         ('/usr/bin/chown', '!')):
        path_cases.append(('LINK_INTO_MOUNT:' + path, outputs(links={path: target})))
    path_cases += [('RESOLVER_END_MISSING', outputs(resolved_end=None))]
    # php-fpm include= targets must stay image-owned too, wherever the chain leads.
    for label, walker in (('INCLUDE_DATA_ROOT', (*WALKER, 'INCLUDE /var/www/*.conf', 'END')),
                          ('INCLUDE_CONFIG_ROOT', (*WALKER, 'INCLUDE /run/application/fpm/*.conf', 'END')),
                          ('FILE_CONFIG_ROOT', (*WALKER, 'FILE /run/application/x.conf', 'END')),
                          ('INCLUDE_UNREADABLE', (*WALKER, '!', 'END')),
                          ('WALKER_STOPPED', (*WALKER, '!')),
                          ('WALKER_END_MISSING', WALKER),
                          ('WALKER_OTHER_START', ('FILE /usr/local/etc/other.conf', 'END')),
                          ('WALKER_UNKNOWN_LINE', (*WALKER, 'SKIP /x', 'END'))):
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
            ('CLI_ORDER_TWICE', outputs(cli=info('Command Line Interface') + 'variables_order => GPCS => GPCS\n')),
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
    # Six configuration probes, then the readability probe once the sources are hashed.
    expect(len(fake.created) == 7 and calls[0] == 'manifest', 'MAIN_PROBES_BEFORE_MANIFEST')
    expect(sorted(fake.removed) == sorted(fake.created), 'MAIN_PROBES_CLEAN_UP')
    expect(calls[1] == 'sources', 'MAIN_HASHES_CANDIDATE_BEFORE_CHECKER')
    expect(fake.created[fake.started[-1]][0][-1].startswith("for p in '"), 'MAIN_READABILITY_PROBE_LAST')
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
