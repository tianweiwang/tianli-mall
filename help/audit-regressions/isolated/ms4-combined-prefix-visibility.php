<?php
declare(strict_types=1);

/**
 * Whether the combined-checkout tables exist decides if a V1 root may be cancelled or paid on its own.
 * 1. The optional combined-checkout tables never cap the prefix: each table is judged on its own name.
 *    A name over MySQL's 64 characters cannot exist, so a 25-, 30- or 40-character prefix must not block
 *    ordinary V1 cancellation, expiry and payment; a header table without its member table is still broken.
 * 2. "Absent" is only what MySQL tells an entitled account (1146). An account that cannot see the tables
 *    (1142, or no rows in information_schema) does not know the root is standalone, so single-shop
 *    cancellation and payment fail closed instead of splitting a saved checkout.
 * Real services with an in-memory PDO/connection stub; no App::initialize, database, HTTP.
 */
use app\services\marketplace\order\MarketplaceCombinedCheckoutCancellation;
use app\services\marketplace\order\MarketplaceCombinedCheckoutServices;
use app\services\marketplace\payment\MarketplacePaymentServices;
use crmeb\compat\think\orm\db\connector\Mysql;
use crmeb\exceptions\ApiException;
use crmeb\exceptions\AuthUnavailableException;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m4pv_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4pv_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RuntimeException($code);
}

const M4PV_CHECKOUT = 'marketplace_combined_checkout';
const M4PV_MEMBERS = 'marketplace_combined_checkout_order';
const M4PV_GROUP = 'cc0123456789abcdef01234567';

final class M4pvStatement extends PDOStatement
{
    public array $rows = [];
    public function execute(?array $params = null): bool { return true; }
    public function fetch(int $mode = PDO::FETCH_DEFAULT, int $cursorOrientation = PDO::FETCH_ORI_NEXT, int $cursorOffset = 0): mixed
    {
        return array_shift($this->rows) ?? false;
    }
    public function fetchColumn(int $column = 0): mixed
    {
        $row = array_shift($this->rows);
        return $row === null ? false : array_values($row)[$column];
    }
    public function fetchAll(int $mode = PDO::FETCH_DEFAULT, mixed ...$args): array
    {
        [$rows, $this->rows] = [$this->rows, []];
        return $rows;
    }
    public function closeCursor(): bool { return true; }
    public function rowCount(): int { return 0; }
}

/**
 * MySQL as one account sees it. Each table is 'present', 'absent' (1146) or 'denied' (1142: no privilege, so
 * MySQL will not say whether it exists, and information_schema lists only tables the account may use).
 */
final class M4pvPdo extends PDO
{
    public array $sql = [];
    public array $state = [];
    public int $errmode = PDO::ERRMODE_EXCEPTION;
    public ?int $otherError = null;
    private ?array $lastError = null;
    public function __construct() {}
    public function getAttribute(int $attribute): mixed
    {
        return match ($attribute) {
            PDO::ATTR_DRIVER_NAME => 'mysql',
            PDO::ATTR_ERRMODE => $this->errmode,
            PDO::ATTR_EMULATE_PREPARES => false,
            default => null,
        };
    }
    public function inTransaction(): bool { return false; }
    public function errorInfo(): array { return $this->lastError ?? ['00000', null, null]; }
    public function reset(string $prefix, string $checkout, string $members, int $errmode = PDO::ERRMODE_EXCEPTION): void
    {
        [$this->sql, $this->errmode, $this->otherError, $this->lastError] = [[], $errmode, null, null];
        $this->state = [$prefix . M4PV_CHECKOUT => $checkout, $prefix . M4PV_MEMBERS => $members];
    }
    private function table(string $query): ?string
    {
        foreach ($this->state as $table => $state) {
            if (str_contains($query, '`' . $table . '`')) return $table;
        }
        return null;
    }
    private function fail(int $code, string $sqlState): false
    {
        $this->lastError = [$sqlState, $code, 'stub'];
        if ($this->errmode !== PDO::ERRMODE_EXCEPTION) return false;
        $error = new PDOException('stub ' . $code);
        $error->errorInfo = $this->lastError;
        throw $error;
    }
    private function answer(string $query): PDOStatement|false
    {
        $this->sql[] = $query;
        $statement = (new ReflectionClass(M4pvStatement::class))->newInstanceWithoutConstructor();
        if (str_contains($query, 'information_schema')) {
            $statement->rows = [['n' => (string)count(array_keys($this->state, 'present', true))]];
            return $statement;
        }
        // A multi-table statement fails on the first table the account cannot read.
        foreach ($this->state as $table => $state) {
            if (!str_contains($query, '`' . $table . '`') || $state === 'present') continue;
            return $state === 'absent' ? $this->fail(1146, '42S02') : $this->fail(1142, '42000');
        }
        if ($this->otherError !== null && $this->table($query) !== null) return $this->fail($this->otherError, 'HY000');
        if (str_contains($query, 'SELECT `root_order_id` FROM')) {
            $statement->rows = [['root_order_id' => '41']];
        } elseif (str_contains($query, 'SELECT g.uid,g.order_no,m.mer_id')) {
            $statement->rows = [['uid' => '7', 'order_no' => M4PV_GROUP, 'mer_id' => '3']];
        }
        return $statement;
    }
    public function prepare(string $query, array $options = []): PDOStatement|false
    {
        return $this->answer($query);
    }
    public function query(string $query, ?int $fetchMode = null, mixed ...$fetchModeArgs): PDOStatement|false
    {
        return $this->answer($query);
    }
    public function readMembership(): bool
    {
        foreach ($this->sql as $sql) {
            if (str_contains($sql, 'root_order_id')) return true;
        }
        return false;
    }
}

/** ApiException translates through app/common.php, which needs the language tables; keep the message as is. */
function getLang($msg, array $replace = [])
{
    return $msg;
}

/** @return string the exception class (short) or RETURNED */
function m4pv_call(callable $call, mixed &$result = null): string
{
    try {
        $result = $call();
    } catch (ApiException) {
        return 'ApiException';
    } catch (AuthUnavailableException) {
        return 'AuthUnavailableException';
    }
    return 'RETURNED';
}

try {
    $root = dirname(__DIR__, 3).'/crmeb/';
    require_once $root.'vendor/autoload.php';
    $app = new \think\App($root);
    require_once $root.'vendor/topthink/framework/src/helper.php';
    m4pv_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');
    $runtime = '/tmp/ms4-combined-prefix-visibility/';
    m4pv_expect(!file_exists($runtime) && mkdir($runtime, 0700), 'OWN_TMPFS_RUNTIME');
    $app->setRuntimePath($runtime);
    $app->env->set(['APP_DEBUG'=>false, 'CACHE_DRIVER'=>'file']);
    $app->bind(require $root.'app/provider.php');
    foreach (['app','cache','log','marketplace','database'] as $name) {
        $app->config->set(require $root.'config/'.$name.'.php', $name);
    }

    $pdo = new M4pvPdo();
    $connection = (new ReflectionClass(Mysql::class))->newInstanceWithoutConstructor();
    foreach (['linkID'=>$pdo, 'transTimes'=>0] as $property => $value) {
        (new ReflectionProperty(\think\db\Connection::class, $property))->setValue($connection, $value);
    }
    $usePrefix = static function (string $prefix) use ($connection): void {
        (new ReflectionProperty(\think\db\Connection::class, 'config'))->setValue($connection, ['prefix'=>$prefix]);
    };
    $db = new class($connection) {
        public function connect(): object { return $this->connection; }
        public function __construct(private object $connection) {}
    };
    $app->instance('think\DbManager', $db);
    $app->instance('db', $db);

    $payments = $app->make(MarketplacePaymentServices::class);
    $cancellation = (new ReflectionClass(MarketplaceCombinedCheckoutCancellation::class))->newInstanceWithoutConstructor();
    $candidate = ['order_id'=>41, 'uid'=>7, 'mer_id'=>3, 'order_no'=>'cp-prefix-41'];
    $present = static fn (string $prefix) => MarketplaceCombinedCheckoutServices::tablesPresent($pdo, $prefix);

    // 1. Every prefix whose combined tables can be named works the same as the default one.
    $longest = 64 - strlen(M4PV_MEMBERS);
    foreach (['eb_', str_repeat('p', 24) . '_', str_repeat('q', $longest - 1) . '_'] as $prefix) {
        $label = 'PREFIX_' . strlen($prefix);
        $usePrefix($prefix);
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $present($prefix), $result) === 'RETURNED' && $result === false,
            $label . '_ABSENT_TABLES_ARE_NO_CHECKOUT');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $cancellation->containsOrder($pdo, $candidate), $result) === 'RETURNED'
            && $result === false, $label . '_V1_CANCEL_NOT_BLOCKED');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $cancellation->cancelExpiredMember($pdo, $candidate), $result) === 'RETURNED'
            && $result === null, $label . '_V1_EXPIRY_NOT_BLOCKED');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $payments->isCombinedCheckoutOrder($pdo, 41), $result) === 'RETURNED'
            && $result === false && !$pdo->readMembership(), $label . '_V1_PAYMENT_STANDALONE');
        $pdo->reset($prefix, 'present', 'present');
        m4pv_expect($present($prefix) === true
            && $cancellation->containsOrder($pdo, $candidate) === true
            && $payments->isCombinedCheckoutOrder($pdo, 41) === true, $label . '_MEMBERSHIP_STILL_READ');
    }
    // Longer prefixes: a table name over 64 characters cannot exist, so it is absent without a query. The
    // ordinary order tables still fit (MarketplaceOrderDao checks each of its own), so V1 must keep working.
    foreach ([str_repeat('r', $longest) . '_', str_repeat('s', 39) . '_'] as $prefix) {
        $label = 'LONG_PREFIX_' . strlen($prefix);
        $memberQueried = static function () use ($pdo, $prefix): bool {
            foreach ($pdo->sql as $sql) {
                if (str_contains($sql, $prefix . M4PV_MEMBERS)) return true;
            }
            return false;
        };
        $usePrefix($prefix);
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $present($prefix), $result) === 'RETURNED' && $result === false
            && !$memberQueried(), $label . '_ABSENT_TABLES_ARE_NO_CHECKOUT');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $cancellation->containsOrder($pdo, $candidate), $result) === 'RETURNED'
            && $result === false && !$pdo->readMembership(), $label . '_V1_CANCEL_NOT_BLOCKED');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $cancellation->cancelExpiredMember($pdo, $candidate), $result) === 'RETURNED'
            && $result === null, $label . '_V1_EXPIRY_NOT_BLOCKED');
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $payments->isCombinedCheckoutOrder($pdo, 41), $result) === 'RETURNED'
            && $result === false && !$pdo->readMembership(), $label . '_V1_PAYMENT_STANDALONE');
    }
    // A 40-character prefix cannot name either table: nothing to ask MySQL.
    $prefix = str_repeat('s', 39) . '_';
    $usePrefix($prefix);
    $pdo->reset($prefix, 'absent', 'absent');
    m4pv_expect(m4pv_call(static fn () => $present($prefix), $result) === 'RETURNED' && $result === false
        && $pdo->sql === [], 'LONG_PREFIX_40_NO_QUERY');
    // A 30-character prefix still names the header table: a header without members is half a schema.
    $prefix = str_repeat('r', $longest) . '_';
    $usePrefix($prefix);
    foreach (['present', 'denied'] as $checkout) {
        $label = 'LONG_PREFIX_30_' . strtoupper($checkout) . '_HEADER';
        $pdo->reset($prefix, $checkout, 'absent');
        m4pv_expect(m4pv_call(static fn () => $present($prefix)) === 'AuthUnavailableException', $label . '_FAILS_CLOSED');
        $pdo->reset($prefix, $checkout, 'absent');
        m4pv_expect(m4pv_call(static fn () => $cancellation->containsOrder($pdo, $candidate)) === 'AuthUnavailableException'
            && !$pdo->readMembership(), $label . '_SINGLE_SHOP_CANCEL_REFUSED');
        $pdo->reset($prefix, $checkout, 'absent');
        m4pv_expect(m4pv_call(static fn () => $payments->isCombinedCheckoutOrder($pdo, 41)) === 'AuthUnavailableException',
            $label . '_SINGLE_SHOP_PAYMENT_REFUSED');
    }
    // Characters that cannot appear in a quoted name are refused before any query.
    foreach (['eb-', "eb_\n", 'eb`', 'eb_.x'] as $prefix) {
        $usePrefix($prefix);
        $pdo->reset($prefix, 'absent', 'absent');
        m4pv_expect(m4pv_call(static fn () => $present($prefix)) === 'AuthUnavailableException'
            && m4pv_call(static fn () => $cancellation->containsOrder($pdo, $candidate)) === 'AuthUnavailableException'
            && $pdo->sql === [], 'UNUSABLE_PREFIX_REFUSED:' . json_encode($prefix));
    }

    // 2. Invisible is not absent: without privilege the account cannot know the root is standalone.
    $usePrefix('eb_');
    $mixed = [['denied', 'denied'], ['present', 'denied'], ['denied', 'present'], ['absent', 'denied'],
              ['denied', 'absent'], ['present', 'absent'], ['absent', 'present']];
    foreach ($mixed as [$checkout, $members]) {
        $label = strtoupper($checkout . '_' . $members);
        $pdo->reset('eb_', $checkout, $members);
        m4pv_expect(m4pv_call(static fn () => $present('eb_')) === 'AuthUnavailableException', $label . '_UNKNOWN_FAILS_CLOSED');
        $pdo->reset('eb_', $checkout, $members);
        m4pv_expect(m4pv_call(static fn () => $cancellation->containsOrder($pdo, $candidate)) === 'AuthUnavailableException'
            && !$pdo->readMembership(), $label . '_SINGLE_SHOP_CANCEL_REFUSED');
        $pdo->reset('eb_', $checkout, $members);
        m4pv_expect(m4pv_call(static fn () => $cancellation->cancelExpiredMember($pdo, $candidate)) === 'AuthUnavailableException',
            $label . '_EXPIRY_NOT_TREATED_AS_STANDALONE');
        $pdo->reset('eb_', $checkout, $members);
        m4pv_expect(m4pv_call(static fn () => $payments->isCombinedCheckoutOrder($pdo, 41)) === 'AuthUnavailableException',
            $label . '_SINGLE_SHOP_PAYMENT_REFUSED');
    }

    // Any other database error is not an answer either.
    foreach ([2006, 1205, 1045] as $code) {
        $pdo->reset('eb_', 'present', 'present');
        $pdo->otherError = $code;
        m4pv_expect(m4pv_call(static fn () => $present('eb_')) === 'AuthUnavailableException', 'OTHER_ERROR_FAILS_CLOSED:' . $code);
    }

    // The same answers when the connection reports errors by return value instead of exceptions.
    $pdo->reset('eb_', 'absent', 'absent', PDO::ERRMODE_SILENT);
    m4pv_expect($present('eb_') === false, 'SILENT_ABSENT');
    $pdo->reset('eb_', 'present', 'present', PDO::ERRMODE_SILENT);
    m4pv_expect($present('eb_') === true, 'SILENT_PRESENT');
    $pdo->reset('eb_', 'denied', 'denied', PDO::ERRMODE_SILENT);
    m4pv_expect(m4pv_call(static fn () => $present('eb_')) === 'AuthUnavailableException', 'SILENT_DENIED_FAILS_CLOSED');
    $pdo->reset('eb_', 'absent', 'denied', PDO::ERRMODE_SILENT);
    m4pv_expect(m4pv_call(static fn () => $present('eb_')) === 'AuthUnavailableException', 'SILENT_MIXED_FAILS_CLOSED');

    // Guard: no combined-checkout prefix check may fall back to a fixed short length.
    $offenders = [];
    $files = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($root.'app', FilesystemIterator::SKIP_DOTS));
    foreach ($files as $file) {
        if ($file->getExtension() !== 'php') continue;
        $source = file_get_contents($file->getPathname());
        if (str_contains($source, 'marketplace_combined_checkout') && preg_match('/\{0,\d+\}\\\\z\/D\',\s*\$prefix/', $source)) {
            $offenders[] = substr($file->getPathname(), strlen($root.'app/'));
        }
    }
    m4pv_expect($offenders === [], 'PREFIX_LENGTH_FROM_TABLE_NAME: use MarketplaceCombinedCheckoutServices::validPrefix() in '
        . implode(',', $offenders));

    m4pv_expect(!$app->initialized(), 'FINAL_NO_INITIALIZE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof RuntimeException ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4pv_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
