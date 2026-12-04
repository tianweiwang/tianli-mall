<?php
declare(strict_types=1);

/**
 * The trusted pre-up checker re-checks the release target before touching the database: process APP_ENV must be
 * production and the test-payment switch must be off in both the process environment and the mounted .env, read
 * with the same think\Env rules the application uses. Temp .env files only; no database, App, HTTP or Redis.
 */
ini_set('display_errors', '0');
ini_set('log_errors', '0');
umask(0077);
$assertions = 0;
function rpe_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RpeAssertion($code);
}
final class RpeAssertion extends LogicException {}

const RPE_KEYS = ['APP_ENV', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED'];

/** @return string|null the rejection reason, or null when accepted */
function rpe_check(array $process, ?string $dotenv): ?string
{
    foreach (RPE_KEYS as $key) { putenv($key); unset($_ENV[$key], $_SERVER[$key]); }
    foreach ($process as $key => $value) { putenv($key . '=' . $value); }
    $path = tempnam(sys_get_temp_dir(), 'rpe-');
    file_put_contents($path, $dotenv ?? '');
    try {
        marketplace_pre_up_require_production($path);
        return null;
    } catch (RuntimeException $error) {
        return $error->getMessage();
    } finally {
        unlink($path);
        foreach (RPE_KEYS as $key) { putenv($key); }
    }
}

try {
    $root = dirname(__DIR__, 3);
    require_once $root . '/crmeb/vendor/autoload.php';
    define('MARKETPLACE_PRE_UP_LIBRARY', true);
    require $root . '/help/docker/marketplace-pre-up.php';
    rpe_expect(function_exists('marketplace_pre_up_require_production'), 'LIBRARY_MODE_DEFINES_CHECK');
    rpe_expect(set_error_handler(null) === null, 'LIBRARY_MODE_RUNS_NOTHING');

    $reason = 'PRODUCTION_ENVIRONMENT_REQUIRED';
    $production = ['APP_ENV' => 'production'];
    // Positive controls: an .env without the switch, and the release preview's generated form.
    rpe_expect(rpe_check($production, "[DATABASE]\nHOSTNAME = \"mysql\"\n") === null, 'PRODUCTION_ACCEPTED');
    rpe_expect(rpe_check($production, "APP_ENV = \"production\"\n\n[MARKETPLACE]\nPAYMENT_TEST_ENABLED = \"false\"\n") === null,
        'RELEASE_PREVIEW_FORM_ACCEPTED');
    rpe_expect(rpe_check($production + ['PHP_MARKETPLACE_PAYMENT_TEST_ENABLED' => 'false'], '') === null,
        'PROCESS_FALSE_ACCEPTED');

    rpe_expect(rpe_check(['APP_ENV' => 'testing'], '') === $reason, 'TESTING_REJECTED');
    rpe_expect(rpe_check([], '') === $reason, 'MISSING_APP_ENV_REJECTED');
    rpe_expect(rpe_check(['APP_ENV' => 'Production'], '') === $reason, 'APP_ENV_EXACT');
    foreach (['true', 'on', '1', 'yes', ''] as $value) {
        rpe_expect(rpe_check($production, "[MARKETPLACE]\nPAYMENT_TEST_ENABLED = \"$value\"\n") === $reason,
            'DOTENV_SECTION_REJECTED:' . $value);
    }
    rpe_expect(rpe_check($production, "[marketplace]\npayment_test_enabled = true\n") === $reason, 'DOTENV_CASE_FOLDED');
    rpe_expect(rpe_check($production, "MARKETPLACE_PAYMENT_TEST_ENABLED = on\n") === $reason, 'DOTENV_FLAT_KEY_REJECTED');
    foreach (['PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED'] as $key) {
        rpe_expect(rpe_check($production + [$key => 'true'], '') === $reason, 'PROCESS_SWITCH_REJECTED:' . $key);
    }
    rpe_expect(rpe_check($production, "[MARKETPLACE\n") === 'RELEASE_IDENTITY_INVALID', 'UNPARSEABLE_DOTENV_REJECTED');

    echo json_encode(['status' => 'PASS', 'assertions' => $assertions, 'checker_image_run' => 'NOT RUN'],
        JSON_THROW_ON_ERROR) . "\n";
} catch (Throwable $error) {
    echo json_encode(['status' => 'FAIL', 'diagnostic' => ['class' => get_class($error),
        'file' => basename($error->getFile()), 'line' => $error->getLine(),
        'assertion' => $error instanceof RpeAssertion ? $error->getMessage() : null,
        'message' => $error instanceof RpeAssertion ? null : $error->getMessage()]], JSON_THROW_ON_ERROR) . "\n";
    exit(1);
}
