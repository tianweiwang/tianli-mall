#!/usr/bin/env python3
"""A copied portable preview directory cannot claim, inspect or stop the instance it was copied from.

Pure unit test of help/preview/preview.py and help/preview/portable/install.py: every Docker, Git and Compose
touchpoint is replaced, and files are written only inside a temp directory. Scenario: instance A is installed,
its whole directory is copied to B, and the configuration is pointed at B with A's port.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'help/preview/portable'))  # install.py imports its sibling modules
spec = importlib.util.spec_from_file_location('portable_install', ROOT / 'help/preview/portable/install.py')
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
preview = install.preview

assertions = 0
MISMATCH = 'Preview root ownership mismatch'
PROJECT = 'mall-preview-20261203000000abcdef'


def expect(ok, code):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(code)


def refused(call, *args):
    try:
        call(*args)
    except RuntimeError as error:
        return str(error)
    return None


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def replaced(**values):
    original = {name: getattr(preview, name) for name in values}
    try:
        for name, value in values.items():
            setattr(preview, name, value)
        yield
    finally:
        for name, value in original.items():
            setattr(preview, name, value)


def run_main(*argv, **values):
    """Run preview.main() with Docker/Compose replaced; return (error, compose calls)."""
    calls = []
    values.setdefault('compose', lambda state, root, *arguments, **kw: calls.append(arguments) or '')
    values.setdefault('assert_resources', lambda *args: calls.append(('assert_resources',)))
    saved = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ['preview.py', *argv]
        with replaced(**values), contextlib.redirect_stdout(output):
            preview.main()
        return None, calls
    except RuntimeError as error:
        return str(error), calls
    finally:
        sys.argv = saved


def fake_native(argv, *, environment=None):
    if argv[1:3] == ['image', 'inspect']:
        return argv[-1]
    if 'rev-parse' in argv:
        return 'f' * 40
    return ''


def docker(root, project=PROJECT, port=18216, sources=None):
    """Fake `docker` answers for one preview: network, compose listing and container inspect."""
    sources = sources or {app: (root / f'build/{app}/dist').as_posix() for app in ['admin', 'merchant', 'h5']}
    network = {'Internal': True, 'Labels': {'marketplace.preview': project}, 'IPAM': {'Config': []}}
    mounts = [{'Type': 'bind', 'Source': source, 'Destination': '/srv/' + app} for app, source in sources.items()]
    mounts.append({'Type': 'volume', 'Name': project + '_uploads', 'Destination': '/srv/uploads'})
    web = {'Config': {'Labels': {'marketplace.preview': project, 'com.docker.compose.service': 'preview-web'}},
           'NetworkSettings': {'Networks': {project + '_preview': {}, project + '_ingress': {}}},
           'HostConfig': {'Privileged': False,
                          'PortBindings': {'8080/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(port)}]}},
           'Mounts': mounts}

    def native(argv, *, environment=None):
        if argv[1:3] == ['network', 'inspect']:
            return json.dumps([network])
        if argv[1:3] == ['ps', '-aq']:
            return 'web'
        if argv[1] == 'inspect':
            return json.dumps([web])
        raise AssertionError('UNEXPECTED_DOCKER:' + ' '.join(argv[1:3]))
    return native


try:
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder).resolve()
        a, b = base / 'instance-a', base / 'instance-b'
        port = free_port()
        source = ['--source-image', 'MYSQL=sha256:' + '1' * 64, '--source-image', 'NGINX=sha256:' + '2' * 64,
                  '--source-image', 'PHP=sha256:' + '3' * 64, '--source-image', 'REDIS=sha256:' + '4' * 64]

        # The real portable prepare path records the canonical instance root.
        error, calls = run_main('prepare', '--root', str(a), '--port', str(port), '--full-runtime',
                                '--marketplace-queue-autostart', '--combined-checkout', *source, native=fake_native)
        expect(error is None, 'PREPARE_A:' + str(error))
        state = json.loads((a / 'state.json').read_text(encoding='utf-8'))
        expect(state.get('root') == a.as_posix(), 'PREPARE_RECORDS_ROOT')
        state['initialized'] = True
        (a / 'state.json').write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')
        (a / install.READY).write_text(json.dumps({'project': state['project'], 'source': 'f' * 40}) + '\n',
                                       encoding='utf-8')

        # Positive controls on the original directory.
        expect(preview.load(a)['project'] == state['project'], 'LOAD_ORIGINAL')
        expect(install.owned_state(a, port)['project'] == state['project'], 'OWNED_ORIGINAL')
        with replaced(native=docker(a, state['project'], port)):
            expect(refused(preview.assert_resources, state, a) is None, 'RESOURCES_ORIGINAL')
        error, calls = run_main('stop', '--root', str(a))
        expect(error is None and ('stop', '--timeout', '-1') in calls, 'STOP_ORIGINAL')

        # Docker Desktop reports some bind sources through its host mount; those still belong to A.
        if a.drive:
            relative = a.relative_to(a.anchor).as_posix()
            desktop = {app: f'/run/desktop/mnt/host/{a.drive[0].lower()}/{relative}/build/{app}/dist'
                       for app in ['admin', 'merchant', 'h5']}
            with replaced(native=docker(a, state['project'], port, desktop)):
                expect(refused(preview.assert_resources, state, a) is None, 'RESOURCES_DESKTOP_HOST_PATH')

        # The reported attack: copy A to B, keep the port, operate on B.
        shutil.copytree(a, b)
        expect(refused(preview.load, b) == MISMATCH, 'LOAD_COPY_REJECTED')
        expect(refused(install.owned_state, b, port) == MISMATCH, 'OWNED_COPY_REJECTED')
        for action in ['stop', 'status', 'runtime']:
            error, calls = run_main(action, '--root', str(b))
            expect(error == MISMATCH and calls == [], 'MAIN_COPY_NEVER_REACHES_COMPOSE:' + action)

        # Rewriting the copied state to claim B still fails on what Docker actually mounted (A's files).
        forged = json.loads((b / 'state.json').read_text(encoding='utf-8'))
        forged['root'] = b.as_posix()
        (b / 'state.json').write_text(json.dumps(forged, indent=2) + '\n', encoding='utf-8')
        expect(preview.load(b)['root'] == b.as_posix(), 'FORGED_STATE_LOADS')
        with replaced(native=docker(a, state['project'], port)):
            expect(refused(preview.assert_resources, forged, b) == MISMATCH, 'RESOURCES_FOREIGN_MOUNT_REJECTED')
            error, calls = run_main('stop', '--root', str(b), assert_resources=preview.assert_resources)
            expect(error == MISMATCH and ('stop', '--timeout', '-1') not in calls, 'STOP_FOREIGN_MOUNT_REFUSED')
        nested = {'admin': (a / 'build/admin/dist').as_posix(), 'merchant': (b / 'build/merchant/dist').as_posix(),
                  'h5': (b / 'build/h5/dist').as_posix()}
        with replaced(native=docker(b, state['project'], port, nested)):
            expect(refused(preview.assert_resources, forged, b) == MISMATCH, 'RESOURCES_ONE_FOREIGN_MOUNT_REJECTED')

        # Portable state written before root binding has nothing to cross-check: refuse it.
        legacy = dict(state)
        legacy.pop('root')
        (b / 'state.json').write_text(json.dumps(legacy, indent=2) + '\n', encoding='utf-8')
        expect(refused(preview.load, b) == MISMATCH, 'LEGACY_PORTABLE_REJECTED')
        for value in ['', None, 7, (a / '..' / 'instance-b' / '..' / 'other').as_posix()]:
            legacy['root'] = value
            (b / 'state.json').write_text(json.dumps(legacy, indent=2) + '\n', encoding='utf-8')
            expect(refused(preview.load, b) == MISMATCH, 'BAD_ROOT_REJECTED:' + repr(value))
        # The same path spelled differently is still the same root.
        legacy['root'] = (b / '..' / 'instance-b').as_posix()
        (b / 'state.json').write_text(json.dumps(legacy, indent=2) + '\n', encoding='utf-8')
        expect(refused(preview.load, b) is None, 'EQUIVALENT_ROOT_ACCEPTED')

        # A standard (non-portable) preview recorded before this change keeps working.
        standard = {key: value for key, value in state.items()
                    if key not in ['root', 'combined_checkout']}
        standard['scope'] = 'local_synthetic_preview_not_stage_acceptance'
        (b / 'state.json').write_text(json.dumps(standard, indent=2) + '\n', encoding='utf-8')
        expect(refused(preview.load, b) is None, 'LEGACY_STANDARD_ACCEPTED')

    print(json.dumps({'status': 'PASS', 'assertions': assertions, 'docker_run': 'NOT RUN'}))
except Exception as error:
    print(json.dumps({'status': 'FAIL', 'class': type(error).__name__, 'detail': str(error)}))
    raise SystemExit(1)
