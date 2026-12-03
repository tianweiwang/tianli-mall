#!/usr/bin/env python3
"""The release entry refuses any target whose final process environment is not production.

Pure unit test of help/docker/deploy-marketplace.py: no Docker, network, database or files outside a temp
directory. The release path must stop before the checker container (and therefore before any database
connection) when APP_ENV is not production or a test-payment switch is set in the process environment.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile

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


def run_main(service_environment, image_environment=()):
    """Drive main() with every Docker touchpoint replaced; record whether the checker would start."""
    calls = []
    fake_php = {'Id': 'sha256:' + 'a' * 64, **image(*image_environment)}
    fake_nginx = {'Id': 'sha256:' + 'b' * 64}
    checker = 'sha256:' + 'c' * 64
    compose = {'name': 'release', 'services': {'phpfpm': {'image': 'php'}, 'nginx': {'image': 'nginx'}}}
    replaced = {
        'inspect_image': lambda docker, reference: {'Id': checker} if reference == checker
        else (fake_php if reference == 'php' else fake_nginx),
        'read_compose': lambda args: compose,
        'target_inputs': lambda args, value: ('type=volume', ['n' * 64], dict(service_environment)),
        'manifest_from_image': lambda docker, image_id: calls.append('manifest') or b'{}',
        'check_target': lambda args, manifest, inputs, environment: calls.append(('check', environment)) or {
            'status': 'COMPATIBLE'},
    }
    original = {name: getattr(deploy, name) for name in replaced}
    with tempfile.TemporaryDirectory() as folder:
        compose_file = Path(folder) / 'compose.yml'
        env_file = Path(folder) / '.env.runtime'
        compose_file.write_text('services: {}\n', encoding='utf-8')
        env_file.write_text('', encoding='utf-8')
        argv = sys.argv
        output = io.StringIO()
        try:
            for name, value in replaced.items():
                setattr(deploy, name, value)
            sys.argv = ['deploy-marketplace.py', '--compose-file', str(compose_file), '--env-file', str(env_file),
                        '--checker-image', checker, '--docker', 'docker-not-invoked']
            with contextlib.redirect_stdout(output):
                code = deploy.main()
        finally:
            sys.argv = argv
            for name, value in original.items():
                setattr(deploy, name, value)
    return code, json.loads(output.getvalue()), calls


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
    catalog = deploy.effective_environment(
        image('PHP_MARKETPLACE_SELF_OPERATED_MER_ID=7', 'PHP_MARKETPLACE_ENABLED=true'),
        {'PHP_MARKETPLACE_ENABLED': None, 'MARKETPLACE_SELF_OPERATED_MER_ID': '9'})
    expect(catalog == {'PHP_MARKETPLACE_SELF_OPERATED_MER_ID': '7'}, 'CATALOG_KEYS_FORWARDED')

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

    # End to end through main(): rejection happens before the checker (and its database connection) starts.
    code, receipt, calls = run_main({'APP_ENV': 'testing'})
    expect(code == 2 and receipt == {'status': 'REJECTED', 'reason': reason, 'changes_may_have_occurred': False},
           'MAIN_REJECTS_TESTING')
    expect(not any(isinstance(call, tuple) for call in calls), 'MAIN_TESTING_NEVER_CHECKS_TARGET')
    code, receipt, calls = run_main({'APP_ENV': 'production'}, ('PHP_MARKETPLACE_PAYMENT_TEST_ENABLED=true',))
    expect(code == 2 and receipt.get('reason') == reason, 'MAIN_REJECTS_IMAGE_SWITCH')
    expect(not any(isinstance(call, tuple) for call in calls), 'MAIN_SWITCH_NEVER_CHECKS_TARGET')
    code, receipt, calls = run_main({'APP_ENV': 'production'})
    expect(code == 0 and receipt.get('status') == 'CHECKED', 'MAIN_PRODUCTION_CHECKED')
    expect(('check', {'APP_ENV': 'production'}) in calls, 'MAIN_PRODUCTION_REACHES_CHECKER')

    print(json.dumps({'status': 'PASS', 'assertions': assertions, 'checker_image_run': 'NOT RUN'}))
except Exception as error:
    print(json.dumps({'status': 'FAIL', 'class': type(error).__name__, 'detail': str(error)}))
    raise SystemExit(1)
