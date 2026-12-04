<?php
declare(strict_types=1);

/**
 * The trusted pre-up checker refuses a target whose public catalog would answer "service unavailable": the
 * self-operated merchant ID must be configured (same think\Env rules as the application), its merchant row must
 * exist, ownership roots must be clean when the marketplace switch is on, and the real catalog read must run.
 * In-memory PDO double that records the SQL; no database, App, HTTP or Redis.
 */
ini_set('display_errors', '0');
ini_set('log_errors', '0');
umask(0077);
$assertions = 0;
function rcr_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RcrAssertion($code);
}
final class RcrAssertion extends LogicException {}

final class RcrStatement
{
    public function __construct(private RcrPdo $pdo, private string $sql) {}
    public function execute(?array $parameters = null): bool { $this->pdo->run($this->sql, $parameters ?? []); return true; }
    public function fetchColumn() { return $this->pdo->result; }
}

/** Answers only the checker's catalog SQL; anything else fails the test. */
final class RcrPdo extends PDO
{
    public bool $merchant = true;
    public array $unowned = [];
    public array $orphans = [];
    public bool $catalogBroken = false;
    public array $log = [];
    public mixed $result = false;

    public function __construct() {}
    #[\ReturnTypeWillChange] public function prepare($sql, $options = []) { return new RcrStatement($this, $sql); }
    #[\ReturnTypeWillChange] public function query($sql, $mode = null, ...$args)
    {
        $statement = $this->prepare($sql);
        $statement->execute();
        return $statement;
    }

    public function run(string $sql, array $parameters): void
    {
        $this->log[] = [$sql, $parameters];
        if (preg_match('/\ASELECT mer_id FROM `eb_marketplace_merchant` WHERE mer_id=\? LIMIT 1\z/', $sql) === 1) {
            $this->result = $this->merchant ? (string)$parameters[0] : false;
        } elseif (preg_match('/\ASELECT COUNT\(\*\) FROM `eb_([a-z_]+)` WHERE mer_id IS NULL OR mer_id<=0\z/', $sql, $m) === 1) {
            $this->result = in_array($m[1], $this->unowned, true) ? '1' : '0';
        } elseif (preg_match('/\ASELECT ownership_root\.mer_id FROM `eb_([a-z_]+)` ownership_root WHERE ownership_root\.mer_id>0 AND NOT EXISTS/', $sql, $m) === 1) {
            $this->result = in_array($m[1], $this->orphans, true) ? '77' : false;
        } elseif (str_starts_with($sql, 'SELECT COUNT(*) FROM `eb_store_product` catalog_root WHERE ')) {
            if ($this->catalogBroken) throw new PDOException("SQLSTATE[42S22]: Unknown column");
            $this->result = '3';
        } else {
            throw new LogicException('UNEXPECTED_SQL');
        }
    }

    public function catalogSql(): ?array
    {
        foreach ($this->log as $entry) if (str_starts_with($entry[0], 'SELECT COUNT(*) FROM `eb_store_product` catalog_root ')) return $entry;
        return null;
    }
}

final class RcrTablesStatement extends PDOStatement
{
    public function closeCursor(): bool { return true; }
}

/** The combined-checkout tables as the business account sees each: 'present', 'absent' (1146) or 'denied' (1142). */
final class RcrTablesPdo extends PDO
{
    public array $state = [];
    public array $sql = [];
    public ?int $otherError = null;
    public int $errmode = PDO::ERRMODE_EXCEPTION;
    private ?array $lastError = null;

    public function __construct(string $checkout = 'present', string $members = 'present', string $prefix = 'eb_')
    {
        $this->state = [$prefix . 'marketplace_combined_checkout' => $checkout,
            $prefix . 'marketplace_combined_checkout_order' => $members];
    }
    public function errorInfo(): array { return $this->lastError ?? ['00000', null, null]; }
    public function query(string $query, ?int $fetchMode = null, mixed ...$fetchModeArgs): PDOStatement|false
    {
        $this->sql[] = $query;
        foreach ($this->state as $table => $state) {
            if (!str_contains($query, '`' . $table . '`')) continue;
            if ($state === 'present' && $this->otherError === null) {
                return (new ReflectionClass(RcrTablesStatement::class))->newInstanceWithoutConstructor();
            }
            [$code, $sqlState] = match (true) {
                $state === 'absent' => [1146, '42S02'],
                $state === 'denied' => [1142, '42000'],
                default => [$this->otherError, 'HY000'],
            };
            $this->lastError = [$sqlState, $code, 'stub'];
            if ($this->errmode !== PDO::ERRMODE_EXCEPTION) return false;
            $error = new PDOException('stub ' . $code);
            $error->errorInfo = $this->lastError;
            throw $error;
        }
        throw new LogicException('UNEXPECTED_SQL');
    }
    public function prepare(string $query, array $options = []): PDOStatement|false { throw new LogicException('UNEXPECTED_PREPARE'); }
}

/** @return string|null the rejection reason, or null when accepted */
function rcr_tables(RcrTablesPdo $pdo, string $prefix = 'eb_'): ?string
{
    try {
        marketplace_pre_up_require_combined_tables($pdo, $prefix);
        return null;
    } catch (RuntimeException $error) {
        return $error->getMessage();
    }
}

/** @return string|null the rejection reason, or null when accepted */
function rcr_check(RcrPdo $pdo, string $dotenv, array $process = [], string $prefix = 'eb_'): ?string
{
    $keys = ['PHP_MARKETPLACE_ENABLED', 'PHP_MARKETPLACE_SELF_OPERATED_MER_ID',
        'MARKETPLACE_ENABLED', 'MARKETPLACE_SELF_OPERATED_MER_ID'];
    foreach ($keys as $key) { putenv($key); unset($_ENV[$key]); }
    // A process started with these values: getenv() and, under EGPCS, $_ENV.
    foreach ($process as $key => $value) { putenv($key . '=' . $value); $_ENV[$key] = $value; }
    $path = tempnam(sys_get_temp_dir(), 'rcr-');
    file_put_contents($path, $dotenv);
    try {
        $parsed = parse_ini_file($path, true, INI_SCANNER_RAW);
        if (!is_array($parsed)) throw new LogicException('FIXTURE_DOTENV_UNPARSEABLE');
        $env = new \think\Env();
        $env->set($parsed);
        marketplace_pre_up_require_catalog($pdo, $prefix, $env);
        return null;
    } catch (RuntimeException $error) {
        return $error->getMessage();
    } finally {
        unlink($path);
        foreach ($keys as $key) { putenv($key); unset($_ENV[$key]); }
    }
}

try {
    $root = dirname(__DIR__, 3);
    require_once $root . '/crmeb/vendor/autoload.php';
    define('MARKETPLACE_PRE_UP_LIBRARY', true);
    require $root . '/help/docker/marketplace-pre-up.php';
    rcr_expect(function_exists('marketplace_pre_up_require_catalog'), 'LIBRARY_MODE_DEFINES_CHECK');

    $reason = 'CATALOG_UNAVAILABLE';
    $off = "[MARKETPLACE]\nSELF_OPERATED_MER_ID = 12\nENABLED = false\n";
    $on = "[MARKETPLACE]\nSELF_OPERATED_MER_ID = 12\nENABLED = true\n";

    // Positive controls: switch off filters to the configured self merchant; switch on reads every merchant.
    $pdo = new RcrPdo();
    rcr_expect(rcr_check($pdo, $off) === null, 'SWITCH_OFF_ACCEPTED');
    rcr_expect($pdo->log[0] === ['SELECT mer_id FROM `eb_marketplace_merchant` WHERE mer_id=? LIMIT 1', [12]], 'SELF_ROW_LOOKED_UP');
    $catalog = $pdo->catalogSql();
    rcr_expect($catalog !== null && $catalog[1] === [12] && str_contains($catalog[0], 'catalog_root.mer_id=?'), 'SWITCH_OFF_QUERY_FILTERS_SELF');
    rcr_expect(count($pdo->log) === 2, 'SWITCH_OFF_SKIPS_OWNERSHIP_SCAN');
    $pdo = new RcrPdo();
    rcr_expect(rcr_check($pdo, $on) === null, 'SWITCH_ON_ACCEPTED');
    $catalog = $pdo->catalogSql();
    rcr_expect($catalog !== null && $catalog[1] === [] && !str_contains($catalog[0], 'catalog_root.mer_id=?'), 'SWITCH_ON_QUERY_ALL_MERCHANTS');
    rcr_expect(count($pdo->log) === 2 + 2 * 5, 'SWITCH_ON_SCANS_FIVE_OWNERSHIP_ROOTS');
    rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nENABLED = false\n", ['PHP_MARKETPLACE_SELF_OPERATED_MER_ID' => '12']) === null,
        'PROCESS_SELF_ID_ACCEPTED');
    rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nSELF_OPERATED_MER_ID = 12\n") === null, 'ENABLED_DEFAULTS_FALSE');

    // The real catalog read covers the same filters as PublicCatalogQuery's public product path.
    foreach (['catalog_root.mer_id>0', 'catalog_root.review_status=2', 'catalog_root.is_show=1', 'catalog_root.is_del=0',
        'catalog_merchant.review_status=1', 'catalog_merchant.security_locked=0', 'catalog_merchant.closed_at IS NULL',
        '`eb_store_advance` ordinary_native_advance', 'ordinary_native_advance.is_del=0'] as $fragment) {
        rcr_expect(str_contains($catalog[0], $fragment), 'CATALOG_FILTER:' . $fragment);
    }

    // The shipped example leaves the ID empty: this is the reported failure.
    $pdo = new RcrPdo();
    rcr_expect(rcr_check($pdo, "[MARKETPLACE]\nSELF_OPERATED_MER_ID =\nENABLED = false\n") === $reason, 'EMPTY_SELF_ID_REJECTED');
    rcr_expect($pdo->log === [], 'EMPTY_SELF_ID_NO_SQL');
    rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nENABLED = false\n") === $reason, 'MISSING_SELF_ID_REJECTED');
    foreach (['0', '-1', '012', 'abc', '1.5', '4294967296', 'true'] as $value) {
        rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nSELF_OPERATED_MER_ID = $value\n") === $reason, 'BAD_SELF_ID:' . $value);
    }
    rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nSELF_OPERATED_MER_ID = 12\nENABLED = yes\n") === $reason, 'NON_BOOL_SWITCH_REJECTED');

    $pdo = new RcrPdo();
    $pdo->merchant = false;
    rcr_expect(rcr_check($pdo, $off) === $reason, 'SELF_ROW_ABSENT_REJECTED');
    rcr_expect($pdo->catalogSql() === null, 'SELF_ROW_ABSENT_STOPS_BEFORE_CATALOG');

    foreach (['store_product', 'system_attachment', 'system_attachment_category', 'shipping_templates', 'store_product_rule'] as $table) {
        $pdo = new RcrPdo();
        $pdo->unowned = [$table];
        rcr_expect(rcr_check($pdo, $on) === $reason, 'UNOWNED_ROW_REJECTED:' . $table);
        $pdo = new RcrPdo();
        $pdo->orphans = [$table];
        rcr_expect(rcr_check($pdo, $on) === $reason, 'ORPHAN_OWNER_REJECTED:' . $table);
        $pdo = new RcrPdo();
        $pdo->unowned = [$table];
        rcr_expect(rcr_check($pdo, $off) === null, 'SWITCH_OFF_KEEPS_EXISTING_BEHAVIOUR:' . $table);
    }

    $pdo = new RcrPdo();
    $pdo->catalogBroken = true;
    rcr_expect(rcr_check($pdo, $off) === $reason, 'CATALOG_QUERY_FAILURE_REJECTED');
    rcr_expect(rcr_check(new RcrPdo(), $off, [], 'eb`;') === $reason, 'UNSAFE_PREFIX_REJECTED');

    // Same precedence as the application's think\Env: mounted .env, then the bare process key ($_ENV), then PHP_.
    $pdo = new RcrPdo();
    rcr_expect(rcr_check($pdo, "[MARKETPLACE]\nENABLED = false\n", ['MARKETPLACE_SELF_OPERATED_MER_ID' => '12']) === null
        && $pdo->log[0][1] === [12], 'BARE_SELF_ID_ACCEPTED');
    $pdo = new RcrPdo();
    rcr_check($pdo, $off, ['MARKETPLACE_SELF_OPERATED_MER_ID' => '13', 'PHP_MARKETPLACE_SELF_OPERATED_MER_ID' => '14']);
    rcr_expect($pdo->log[0][1] === [12], 'DOTENV_SELF_ID_OVER_PROCESS');
    $pdo = new RcrPdo();
    rcr_check($pdo, "[MARKETPLACE]\nENABLED = false\n",
        ['MARKETPLACE_SELF_OPERATED_MER_ID' => '13', 'PHP_MARKETPLACE_SELF_OPERATED_MER_ID' => '14']);
    rcr_expect($pdo->log[0][1] === [13], 'BARE_SELF_ID_OVER_PHP_PREFIX');
    $pdo = new RcrPdo();
    rcr_expect(rcr_check($pdo, "[MARKETPLACE]\nSELF_OPERATED_MER_ID = 12\n",
        ['MARKETPLACE_ENABLED' => 'true', 'PHP_MARKETPLACE_ENABLED' => 'false']) === null
        && ($pdo->catalogSql()[1] ?? null) === [], 'BARE_SWITCH_OVER_PHP_PREFIX');
    rcr_expect(rcr_check(new RcrPdo(), "[MARKETPLACE]\nENABLED = false\n",
        ['MARKETPLACE_SELF_OPERATED_MER_ID' => 'abc', 'PHP_MARKETPLACE_SELF_OPERATED_MER_ID' => '12']) === $reason,
        'BAD_BARE_SELF_ID_REJECTED');

    // The checker accepts and clears both forms, so a bare key reaches it and a checker default cannot leak in.
    foreach (['MARKETPLACE_ENABLED', 'PHP_MARKETPLACE_ENABLED', 'MARKETPLACE_SELF_OPERATED_MER_ID',
        'PHP_MARKETPLACE_SELF_OPERATED_MER_ID', 'MARKETPLACE_PAYMENT_TEST_ENABLED', 'PHP_MARKETPLACE_PAYMENT_TEST_ENABLED'] as $key) {
        rcr_expect(in_array($key, marketplace_pre_up_environment_keys(), true), 'CHECKER_ACCEPTS_KEY:' . $key);
    }
    putenv('MARKETPLACE_ENABLED=true');
    $_ENV['MARKETPLACE_ENABLED'] = 'true';
    putenv('MARKETPLACE_SELF_OPERATED_MER_ID=12');
    $_ENV['MARKETPLACE_SELF_OPERATED_MER_ID'] = '12';
    marketplace_pre_up_scope_environment(json_encode(['APP_ENV', 'MARKETPLACE_SELF_OPERATED_MER_ID']));
    rcr_expect(getenv('MARKETPLACE_SELF_OPERATED_MER_ID') === '12' && ($_ENV['MARKETPLACE_SELF_OPERATED_MER_ID'] ?? null) === '12',
        'SCOPE_KEEPS_FORWARDED_BARE_KEY');
    rcr_expect(getenv('MARKETPLACE_ENABLED') === false && !array_key_exists('MARKETPLACE_ENABLED', $_ENV),
        'SCOPE_CLEARS_ABSENT_BARE_DEFAULT');
    putenv('MARKETPLACE_SELF_OPERATED_MER_ID');
    unset($_ENV['MARKETPLACE_SELF_OPERATED_MER_ID']);
    $scopeReason = static function (string $json): ?string {
        try { marketplace_pre_up_scope_environment($json); return null; } catch (RuntimeException $error) { return $error->getMessage(); }
    };
    rcr_expect($scopeReason(json_encode(['APP_ENV', 'PATH'])) === 'RELEASE_IDENTITY_INVALID', 'SCOPE_REJECTS_UNKNOWN_KEY');
    rcr_expect($scopeReason(json_encode(['APP_ENV', 'APP_ENV'])) === 'RELEASE_IDENTITY_INVALID', 'SCOPE_REJECTS_DUPLICATE');
    // Without E in variables_order think\Env would never see the bare keys; the checker refuses to run.
    $probe = proc_open([PHP_BINARY, '-n', '-d', 'variables_order=GPCS', '-r',
        'define("MARKETPLACE_PRE_UP_LIBRARY", true); require $argv[1];'
        . ' try { marketplace_pre_up_scope_environment("[]"); echo "ACCEPTED"; } catch (RuntimeException $e) { echo $e->getMessage(); }',
        $root . '/help/docker/marketplace-pre-up.php'], [1 => ['pipe', 'w'], 2 => ['pipe', 'w']], $pipes);
    rcr_expect(is_resource($probe), 'PROBE_STARTED');
    $probeOutput = stream_get_contents($pipes[1]);
    fclose($pipes[1]); fclose($pipes[2]); proc_close($probe);
    rcr_expect($probeOutput === 'RELEASE_IDENTITY_INVALID', 'SCOPE_REQUIRES_ENV_SUPERGLOBAL');

    // The ownership roots are PublicCatalogQuery's own list, not a copy that can drift.
    $roots = (new ReflectionClassConstant(\app\services\marketplace\publiccatalog\PublicCatalogQuery::class, 'OWNED_ROOTS'))->getValue();
    rcr_expect($roots === MARKETPLACE_PRE_UP_OWNED_ROOTS, 'OWNED_ROOTS_MATCH_APPLICATION');

    // V1 cancellation, expiry and payment ask MarketplaceCombinedCheckoutServices::tablesPresent() on every call.
    // The business account must get a clear answer before traffic switches: both tables readable, or both
    // reported absent (1146). Table-level grants that hide them (1142), half a set or any other error would
    // leave saved V1 orders unable to release stock, so the release stops.
    rcr_expect(function_exists('marketplace_pre_up_require_combined_tables'), 'LIBRARY_MODE_DEFINES_TABLE_CHECK');
    $tables = 'COMBINED_TABLES_UNAVAILABLE';
    $pdo = new RcrTablesPdo('present', 'present');
    rcr_expect(rcr_tables($pdo) === null, 'TABLES_PRESENT_ACCEPTED');
    rcr_expect($pdo->sql === ['SELECT 1 FROM `eb_marketplace_combined_checkout` LIMIT 0',
        'SELECT 1 FROM `eb_marketplace_combined_checkout_order` LIMIT 0'], 'TABLES_PROBED_BY_NAME');
    rcr_expect(rcr_tables(new RcrTablesPdo('absent', 'absent')) === null, 'TABLES_ABSENT_ACCEPTED');
    foreach ([['denied', 'denied'], ['present', 'absent'], ['absent', 'present'], ['present', 'denied'],
        ['denied', 'present'], ['absent', 'denied'], ['denied', 'absent']] as [$checkout, $members]) {
        rcr_expect(rcr_tables(new RcrTablesPdo($checkout, $members)) === $tables, "TABLES_REJECTED:$checkout+$members");
    }
    $pdo = new RcrTablesPdo('denied', 'denied');
    $pdo->errmode = PDO::ERRMODE_SILENT;
    rcr_expect(rcr_tables($pdo) === $tables, 'TABLES_DENIED_SILENT_MODE_REJECTED');
    $pdo = new RcrTablesPdo('absent', 'absent');
    $pdo->errmode = PDO::ERRMODE_SILENT;
    rcr_expect(rcr_tables($pdo) === null, 'TABLES_ABSENT_SILENT_MODE_ACCEPTED');
    $pdo = new RcrTablesPdo('present', 'present');
    $pdo->otherError = 2006;
    rcr_expect(rcr_tables($pdo) === $tables, 'TABLES_OTHER_ERROR_REJECTED');
    rcr_expect(rcr_tables(new RcrTablesPdo(), 'eb`;') === $tables, 'TABLES_UNSAFE_PREFIX_REJECTED');
    // A prefix long enough that neither name can exist is ordinary V1 only; it never blocks the release.
    $long = str_repeat('p', 40);
    $pdo = new RcrTablesPdo('present', 'present', $long);
    rcr_expect(rcr_tables($pdo, $long) === null && $pdo->sql === [], 'TABLES_UNNAMEABLE_ACCEPTED_WITHOUT_SQL');

    // The check runs inside the read-only schema transaction, before the database name readback.
    $source = file_get_contents($root . '/help/docker/marketplace-pre-up.php');
    $gate = strpos($source, 'SchemaVersionGate::assertCompatible($pdo, $prefix, $manifest)');
    $call = strpos($source, 'marketplace_pre_up_require_catalog($pdo, $prefix, $env);');
    $rollback = strpos($source, '$pdo->rollBack();', (int)$call);
    rcr_expect($gate !== false && $call !== false && $gate < $call && $rollback !== false, 'MAIN_RUNS_CHECK_IN_TRANSACTION');
    rcr_expect(str_contains($source, "'CATALOG_UNAVAILABLE'"), 'MAIN_REPORTS_REASON');
    $tableCall = strpos($source, 'marketplace_pre_up_require_combined_tables($pdo, $prefix);');
    $tableRollback = strpos($source, '$pdo->rollBack();', (int)$tableCall);
    rcr_expect($tableCall !== false && $gate < $tableCall && $tableRollback !== false, 'MAIN_RUNS_TABLE_CHECK_IN_TRANSACTION');
    rcr_expect(str_contains($source, "'COMBINED_TABLES_UNAVAILABLE'"), 'MAIN_REPORTS_TABLE_REASON');
    // The application's own probe, not a copy that can drift; its source is part of the checker receipt.
    rcr_expect(str_contains($source, 'MarketplaceCombinedCheckoutServices::tablesPresent($pdo, $prefix)'), 'TABLE_CHECK_USES_APPLICATION_PROBE');
    rcr_expect(str_contains($source, "'/var/www/app/services/marketplace/order/MarketplaceCombinedCheckoutServices.php'"),
        'RECEIPT_HASHES_APPLICATION_PROBE');
    rcr_expect(str_contains($source, "marketplace_pre_up_scope_environment(getenv('MARKETPLACE_PRE_UP_ENV_KEYS'));"),
        'MAIN_SCOPES_ENVIRONMENT');

    echo json_encode(['status' => 'PASS', 'assertions' => $assertions, 'mysql_catalog_query' => 'NOT RUN',
        'checker_image_run' => 'NOT RUN'], JSON_THROW_ON_ERROR) . "\n";
} catch (Throwable $error) {
    echo json_encode(['status' => 'FAIL', 'diagnostic' => ['class' => get_class($error),
        'file' => basename($error->getFile()), 'line' => $error->getLine(),
        'assertion' => $error instanceof RcrAssertion ? $error->getMessage() : null,
        'message' => $error instanceof RcrAssertion ? null : $error->getMessage()]], JSON_THROW_ON_ERROR) . "\n";
    exit(1);
}
