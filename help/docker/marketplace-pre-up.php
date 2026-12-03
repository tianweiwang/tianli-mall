<?php
declare(strict_types=1);

// This file runs only in an explicitly trusted checker image, never the candidate.

/**
 * Release targets must be production with test payment off. APP_ENV is the raw process value the application
 * compares exactly; the switch is read from the process and from the mounted .env with think\Env's own rules.
 */
function marketplace_pre_up_require_production(string $configPath): \think\Env
{
    if (getenv('APP_ENV') !== 'production') throw new RuntimeException('PRODUCTION_ENVIRONMENT_REQUIRED');
    foreach (['PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED'] as $key) {
        $value = getenv($key);
        if ($value !== false && $value !== 'false') throw new RuntimeException('PRODUCTION_ENVIRONMENT_REQUIRED');
    }
    // think\Env::load() silently treats an unparseable file as empty; parse it here so that cannot pass.
    set_error_handler(static fn (): bool => true);
    try {
        $parsed = parse_ini_file($configPath, true, INI_SCANNER_RAW);
    } finally {
        restore_error_handler();
    }
    if (!is_array($parsed)) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    $env = new \think\Env();
    $env->set($parsed);
    if ($env->get('marketplace.payment.test_enabled', false) !== false) {
        throw new RuntimeException('PRODUCTION_ENVIRONMENT_REQUIRED');
    }
    return $env;
}

/** PublicCatalogQuery::OWNED_ROOTS; the regression test compares the two lists. */
const MARKETPLACE_PRE_UP_OWNED_ROOTS = ['store_product', 'system_attachment', 'system_attachment_category',
    'shipping_templates', 'store_product_rule'];

/**
 * The public catalog must answer before traffic switches: PublicCatalogQuery reads the self-operated ID and its
 * merchant row even while the marketplace switch is off, so a missing ID passes every health check and then fails
 * every product read. Same think\Env values, same ownership checks, then the real public product read.
 */
function marketplace_pre_up_require_catalog(PDO $pdo, string $prefix, \think\Env $env): void
{
    if (preg_match('/\A[A-Za-z0-9_]{0,32}\z/D', $prefix) !== 1) throw new RuntimeException('CATALOG_UNAVAILABLE');
    $enabled = $env->get('marketplace.enabled', false);
    $self = $env->get('marketplace.self_operated_mer_id', null);
    if (is_string($self) && preg_match('/\A[1-9][0-9]{0,9}\z/D', $self) === 1) $self = (int)$self;
    if (!is_bool($enabled) || !is_int($self) || $self < 1 || $self > 4294967295) {
        throw new RuntimeException('CATALOG_UNAVAILABLE');
    }
    $merchant = '`' . $prefix . 'marketplace_merchant`';
    $value = static function (string $sql, array $parameters = []) use ($pdo): mixed {
        $statement = $pdo->prepare($sql);
        $statement->execute($parameters);
        return $statement->fetchColumn();
    };
    try {
        if (!$value('SELECT mer_id FROM ' . $merchant . ' WHERE mer_id=? LIMIT 1', [$self])) {
            throw new RuntimeException('CATALOG_UNAVAILABLE');
        }
        if ($enabled) {
            foreach (MARKETPLACE_PRE_UP_OWNED_ROOTS as $table) {
                $root = '`' . $prefix . $table . '`';
                if ((string)$value('SELECT COUNT(*) FROM ' . $root . ' WHERE mer_id IS NULL OR mer_id<=0') !== '0'
                    || $value('SELECT ownership_root.mer_id FROM ' . $root . ' ownership_root WHERE ownership_root.mer_id>0'
                        . ' AND NOT EXISTS (SELECT ownership_merchant.mer_id FROM ' . $merchant . ' ownership_merchant'
                        . ' WHERE ownership_merchant.mer_id=ownership_root.mer_id) LIMIT 1') !== false) {
                    throw new RuntimeException('CATALOG_UNAVAILABLE');
                }
            }
        }
        $count = $value('SELECT COUNT(*) FROM `' . $prefix . 'store_product` catalog_root WHERE catalog_root.mer_id>0'
            . ' AND catalog_root.review_status=2 AND catalog_root.is_show=1 AND catalog_root.is_del=0'
            . ($enabled ? '' : ' AND catalog_root.mer_id=?')
            . ' AND EXISTS (SELECT catalog_merchant.mer_id FROM ' . $merchant . ' catalog_merchant'
            . ' WHERE catalog_merchant.mer_id=catalog_root.mer_id AND catalog_merchant.review_status=1'
            . ' AND catalog_merchant.security_locked=0 AND catalog_merchant.closed_at IS NULL)'
            . ' AND NOT EXISTS (SELECT ordinary_native_advance.id FROM `' . $prefix . 'store_advance` ordinary_native_advance'
            . ' WHERE ordinary_native_advance.product_id=catalog_root.id AND ordinary_native_advance.is_del=0)',
            $enabled ? [] : [$self]);
    } catch (PDOException $error) {
        throw new RuntimeException('CATALOG_UNAVAILABLE');
    }
    if (!is_string($count) && !is_int($count)) throw new RuntimeException('CATALOG_UNAVAILABLE');
}

/**
 * Process keys the checker may receive. think\Env reads the bare form through $_ENV and falls back to the PHP_
 * form, so both forms of every marketplace key the checks read must be forwardable and clearable.
 */
function marketplace_pre_up_environment_keys(): array
{
    $allowed = ['APP_ENV', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED', 'MARKETPLACE_PAYMENT_TEST_ENABLED',
        'PHP_MARKETPLACE_ENABLED', 'MARKETPLACE_ENABLED',
        'PHP_MARKETPLACE_SELF_OPERATED_MER_ID', 'MARKETPLACE_SELF_OPERATED_MER_ID'];
    foreach (['TYPE', 'DRIVER', 'HOSTNAME', 'DATABASE', 'USERNAME', 'PASSWORD', 'HOSTPORT', 'CHARSET', 'PREFIX', 'DEBUG'] as $field) {
        $allowed[] = 'DATABASE_' . $field;
        $allowed[] = 'PHP_DATABASE_' . $field;
    }
    return $allowed;
}

/**
 * Keep exactly the forwarded candidate keys: checker image defaults absent from the candidate environment are
 * removed from getenv(), $_ENV and $_SERVER. $_ENV must be populated (EGPCS) or bare keys would be ignored here.
 */
function marketplace_pre_up_scope_environment(string|false $presentJson): void
{
    if (!str_contains((string)ini_get('variables_order'), 'E')) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    $allowed = marketplace_pre_up_environment_keys();
    $present = json_decode($presentJson ?: '', true, 4, JSON_THROW_ON_ERROR);
    if (!is_array($present) || !array_is_list($present) || count(array_unique($present)) !== count($present)
        || array_diff($present, $allowed) !== []) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    foreach ($allowed as $key) {
        if (!in_array($key, $present, true)) { putenv($key); unset($_ENV[$key], $_SERVER[$key]); }
    }
}

/**
 * V1 cancellation, expiry and payment all ask MarketplaceCombinedCheckoutServices::tablesPresent(). If the business
 * account cannot tell whether the combined-checkout tables exist (table-level grants answer 1142) or finds only one
 * of them, every one of those calls fails and saved orders never release their stock. Run the application's own
 * probe with the same account before traffic switches: both tables or neither passes, anything else stops here.
 */
function marketplace_pre_up_require_combined_tables(PDO $pdo, string $prefix): void
{
    try {
        \app\services\marketplace\order\MarketplaceCombinedCheckoutServices::tablesPresent($pdo, $prefix);
    } catch (\crmeb\exceptions\AuthUnavailableException $error) {
        throw new RuntimeException('COMBINED_TABLES_UNAVAILABLE');
    }
}

if (defined('MARKETPLACE_PRE_UP_LIBRARY')) return;

set_error_handler(static function (int $severity): bool { throw new RuntimeException('SCHEMA_UNAVAILABLE'); });
$pdo = null;
$temporary = null;
try {
    if (PHP_SAPI !== 'cli' || posix_geteuid() !== 33) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    require '/var/www/vendor/autoload.php';
    marketplace_pre_up_scope_environment(getenv('MARKETPLACE_PRE_UP_ENV_KEYS'));
    $raw = stream_get_contents(STDIN, 4097);
    if (!is_string($raw) || strlen($raw) < 1 || strlen($raw) > 4096 || !feof(STDIN)) {
        throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    }
    $temporary = tempnam('/tmp', 'marketplace-manifest-');
    if (!is_string($temporary) || !chmod($temporary, 0600)
        || file_put_contents($temporary, $raw) !== strlen($raw)) throw new RuntimeException('SCHEMA_UNAVAILABLE');
    $manifest = \crmeb\services\marketplace\SchemaVersionGate::manifest($temporary);
    $configPath = '/run/application/.env';
    $config = lstat($configPath);
    if (!is_array($config) || ($config['mode'] & 0170000) !== 0100000 || !is_readable($configPath)
        || realpath('/var/www/.env') !== realpath($configPath)) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    $configHash = hash_file('sha256', $configPath);
    if (!is_string($configHash)) throw new RuntimeException('SCHEMA_UNAVAILABLE');
    // Before any database connection; the final hash comparison below covers this read too.
    $env = marketplace_pre_up_require_production($configPath);
    [$pdo, $prefix] = \crmeb\services\marketplace\SchemaVersionRuntime::standalone('/var/www');
    if (!$pdo instanceof PDO || $pdo->inTransaction()) throw new RuntimeException('SCHEMA_UNAVAILABLE');
    $pdo->exec('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');
    $pdo->exec('SET TRANSACTION READ ONLY');
    $pdo->beginTransaction();
    $schema = \crmeb\services\marketplace\SchemaVersionGate::assertCompatible($pdo, $prefix, $manifest);
    marketplace_pre_up_require_catalog($pdo, $prefix, $env);
    marketplace_pre_up_require_combined_tables($pdo, $prefix);
    $database = $pdo->query('SELECT DATABASE()')->fetchColumn();
    if (!is_string($database) || preg_match('/\A[A-Za-z0-9_]{1,64}\z/D', $database) !== 1) {
        throw new RuntimeException('SCHEMA_INCOMPATIBLE');
    }
    $pdo->rollBack();
    clearstatcache(true, $configPath);
    if (hash_file('sha256', $configPath) !== $configHash) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
    $hashes = [];
    foreach ([
        'SchemaVersionGate' => ['crmeb\\services\\marketplace\\SchemaVersionGate', '/var/www/crmeb/services/marketplace/SchemaVersionGate.php'],
        'SchemaVersionRuntime' => ['crmeb\\services\\marketplace\\SchemaVersionRuntime', '/var/www/crmeb/services/marketplace/SchemaVersionRuntime.php'],
        'RefundSchemaReadiness' => ['crmeb\\services\\marketplace\\RefundSchemaReadiness', '/var/www/crmeb/services/marketplace/RefundSchemaReadiness.php'],
        'MarketplaceCombinedCheckoutServices' => ['app\\services\\marketplace\\order\\MarketplaceCombinedCheckoutServices',
            '/var/www/app/services/marketplace/order/MarketplaceCombinedCheckoutServices.php'],
    ] as $name => [$class, $expected]) {
        $path = (new ReflectionClass($class))->getFileName();
        if ($path !== $expected) throw new RuntimeException('RELEASE_IDENTITY_INVALID');
        $hashes[$name] = hash_file('sha256', $path);
    }
    echo json_encode(['status' => 'COMPATIBLE', 'manifest' => $manifest, 'schema' => $schema,
        'database' => $database, 'prefix' => $prefix, 'config_sha256' => $configHash,
        'source_sha256' => $hashes], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR) . "\n";
} catch (Throwable $error) {
    if ($pdo instanceof PDO && $pdo->inTransaction()) { try { $pdo->rollBack(); } catch (Throwable $ignored) {} }
    $reason = $error->getMessage();
    if (!in_array($reason, ['SCHEMA_UNAVAILABLE', 'SCHEMA_INCOMPATIBLE', 'RELEASE_IDENTITY_INVALID',
        'PRODUCTION_ENVIRONMENT_REQUIRED', 'CATALOG_UNAVAILABLE', 'COMBINED_TABLES_UNAVAILABLE'], true)) {
        $reason = 'SCHEMA_UNAVAILABLE';
    }
    fwrite(STDERR, $reason . "\n");
    exit(2);
} finally {
    if (is_string($temporary) && is_file($temporary)) { try { unlink($temporary); } catch (Throwable $ignored) {} }
    restore_error_handler();
}
