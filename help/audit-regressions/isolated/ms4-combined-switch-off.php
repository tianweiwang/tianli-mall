<?php
declare(strict_types=1);

/**
 * Saved combined-checkout membership outlives the creation switch. With the switch off, a member root must
 * still be refused as a standalone payment/cancellation, expiry must still cancel the whole checkout, and the
 * customer must still be able to read and cancel it. A database without the preview tables is never queried
 * for membership. Real services with an in-memory PDO/connection stub; no App::initialize, database, HTTP.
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
    $GLOBALS['m4cs_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4cs_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RuntimeException($code);
}

final class M4csStatement extends PDOStatement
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
    public function rowCount(): int { return 0; }
    public function closeCursor(): bool { return true; }
}

/** Answers only the combined-checkout reads; records every prepared statement. */
final class M4csPdo extends PDO
{
    public array $sql = [];
    public array $probes = [];
    public int $tables = 2;
    public bool $member = true;
    public function __construct() {}
    public function getAttribute(int $attribute): mixed
    {
        return match ($attribute) {
            PDO::ATTR_DRIVER_NAME => 'mysql',
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_EMULATE_PREPARES => false,
            default => null,
        };
    }
    public function inTransaction(): bool { return false; }
    public function prepare(string $query, array $options = []): PDOStatement|false
    {
        $this->sql[] = $query;
        $statement = (new ReflectionClass(M4csStatement::class))->newInstanceWithoutConstructor();
        if (str_contains($query, 'SELECT `root_order_id` FROM `eb_marketplace_combined_checkout_order`')) {
            $statement->rows = $this->member ? [['root_order_id' => '41']] : [];
        } elseif (str_contains($query, 'SELECT g.uid,g.order_no,m.mer_id')) {
            $statement->rows = $this->member ? [['uid' => '7', 'order_no' => M4CS_GROUP, 'mer_id' => '3']] : [];
        }
        return $statement;
    }
    /**
     * Table probes: 2 = both tables readable, 0 = both missing (1146), 1 = only the first readable.
     * Recorded apart from $sql so a probe never counts as a membership read.
     */
    public function query(string $query, ?int $fetchMode = null, mixed ...$fetchModeArgs): PDOStatement|false
    {
        $this->probes[] = $query;
        $readable = match ($query) {
            'SELECT 1 FROM `eb_marketplace_combined_checkout` LIMIT 0' => $this->tables >= 1,
            'SELECT 1 FROM `eb_marketplace_combined_checkout_order` LIMIT 0' => $this->tables === 2,
            default => throw new RuntimeException('UNEXPECTED_QUERY'),
        };
        if ($readable) return (new ReflectionClass(M4csStatement::class))->newInstanceWithoutConstructor();
        $error = new PDOException('SQLSTATE[42S02]: Base table or view not found: 1146');
        $error->errorInfo = ['42S02', 1146, 'Table does not exist'];
        throw $error;
    }
    public function reset(int $tables, bool $member): void
    {
        [$this->sql, $this->probes, $this->tables, $this->member] = [[], [], $tables, $member];
    }
    /** Saved checkout rows read by number (detail/cancel) or by customer (listing). */
    public function readGroup(): bool
    {
        foreach ($this->sql as $sql) {
            if (str_contains($sql, 'FROM `eb_marketplace_combined_checkout`')) return true;
        }
        return false;
    }
    public function readMembership(): bool
    {
        foreach ($this->sql as $sql) {
            if (str_contains($sql, 'eb_marketplace_combined_checkout_order')) return true;
        }
        return false;
    }
}

const M4CS_GROUP = 'cc0123456789abcdef01234567';

/** ApiException translates through app/common.php, which needs the language tables; keep the message as is. */
function getLang($msg, array $replace = [])
{
    return $msg;
}

function m4cs_switch(\think\App $app, bool $on): void
{
    putenv('APP_ENV=testing');
    $config = (array)$app->config->get('marketplace');
    $config['combined_checkout'] = ['enabled' => $on];
    $config['payment'] = ['test_enabled' => true] + (array)($config['payment'] ?? []);
    $app->config->set($config, 'marketplace');
    m4cs_expect($app->config->get('marketplace.combined_checkout.enabled') === $on, 'SWITCH_SET');
}

/** @return string the exception class (short) or RETURNED */
function m4cs_call(callable $call, mixed &$result = null): string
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
    m4cs_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');
    $runtime = '/tmp/ms4-combined-switch-off/';
    m4cs_expect(!file_exists($runtime) && mkdir($runtime, 0700), 'OWN_TMPFS_RUNTIME');
    $app->setRuntimePath($runtime);
    $app->env->set(['APP_DEBUG'=>false, 'CACHE_DRIVER'=>'file']);
    $app->bind(require $root.'app/provider.php');
    foreach (['app','cache','log','marketplace','database'] as $name) {
        $app->config->set(require $root.'config/'.$name.'.php', $name);
    }

    $pdo = new M4csPdo();
    $connection = (new ReflectionClass(Mysql::class))->newInstanceWithoutConstructor();
    foreach (['linkID'=>$pdo, 'config'=>['prefix'=>'eb_'], 'transTimes'=>0] as $property => $value) {
        $reflection = new ReflectionProperty(\think\db\Connection::class, $property);
        $reflection->setValue($connection, $value);
    }
    $db = new class($connection) {
        public function __construct(private object $connection) {}
        public function connect(): object { return $this->connection; }
    };
    $app->instance('think\DbManager', $db);
    $app->instance('db', $db);

    $payments = $app->make(MarketplacePaymentServices::class);
    $cancellation = (new ReflectionClass(MarketplaceCombinedCheckoutCancellation::class))->newInstanceWithoutConstructor();
    $checkout = (new ReflectionClass(MarketplaceCombinedCheckoutServices::class))->newInstanceWithoutConstructor();
    $candidate = ['order_id'=>41, 'uid'=>7, 'mer_id'=>3, 'order_no'=>'cp-switch-41'];

    foreach ([true, false] as $on) {
        $label = $on ? 'ON' : 'OFF';
        m4cs_switch($app, $on);

        // Single-store payment admission and options both read the saved membership.
        $pdo->reset(2, true);
        m4cs_expect($payments->isCombinedCheckoutOrder($pdo, 41) === true, 'SWITCH_'.$label.'_MEMBER_IS_COMBINED');
        $pdo->reset(2, false);
        m4cs_expect($payments->isCombinedCheckoutOrder($pdo, 41) === false, 'SWITCH_'.$label.'_NON_MEMBER_STANDALONE');

        // Single-store cancellation is refused for a member; expiry goes through the whole checkout.
        $pdo->reset(2, true);
        m4cs_expect($cancellation->containsOrder($pdo, $candidate) === true, 'SWITCH_'.$label.'_CANCEL_SEES_MEMBER');
        $pdo->reset(2, true);
        m4cs_expect(m4cs_call(static fn () => $cancellation->cancelExpiredMember($pdo, $candidate)) === 'ApiException'
            && $pdo->readGroup(), 'SWITCH_'.$label.'_EXPIRY_CANCELS_WHOLE_CHECKOUT');

        // The customer can still read and cancel the saved checkout.
        $pdo->reset(2, true);
        m4cs_expect(m4cs_call(static fn () => $cancellation->cancelForCustomer(7, M4CS_GROUP)) === 'ApiException'
            && $pdo->readGroup(), 'SWITCH_'.$label.'_CUSTOMER_CANCEL_READS_CHECKOUT');
        $pdo->reset(2, true);
        m4cs_expect(m4cs_call(static fn () => $checkout->detail(7, M4CS_GROUP)) === 'ApiException'
            && $pdo->readGroup(), 'SWITCH_'.$label.'_DETAIL_READS_CHECKOUT');
        $pdo->reset(2, true);
        m4cs_expect(m4cs_call(static fn () => $checkout->listing(7), $listing) === 'RETURNED'
            && $listing === ['list'=>[]] && $pdo->readGroup(), 'SWITCH_'.$label.'_LISTING_READS_CHECKOUTS');
    }

    // Creation stays behind the switch.
    m4cs_switch($app, false);
    m4cs_expect(MarketplaceCombinedCheckoutServices::available() === false, 'SWITCH_OFF_NO_NEW_CHECKOUT');

    // Without the preview tables nothing reads them, and every saved-checkout entry reports none.
    $pdo->reset(0, true);
    m4cs_expect($payments->isCombinedCheckoutOrder($pdo, 41) === false
        && $cancellation->containsOrder($pdo, $candidate) === false
        && $cancellation->cancelExpiredMember($pdo, $candidate) === null
        && m4cs_call(static fn () => $cancellation->cancelForCustomer(7, M4CS_GROUP)) === 'ApiException'
        && m4cs_call(static fn () => $checkout->detail(7, M4CS_GROUP)) === 'ApiException'
        && $checkout->listing(7) === ['list'=>[]]
        && !$pdo->readMembership() && !$pdo->readGroup(), 'NO_TABLES_NO_COMBINED_READS');

    // Half of the schema is a broken database, not "no combined checkout".
    $pdo->reset(1, true);
    m4cs_expect(m4cs_call(static fn () => $payments->isCombinedCheckoutOrder($pdo, 41)) === 'AuthUnavailableException'
        && m4cs_call(static fn () => $cancellation->containsOrder($pdo, $candidate)) === 'AuthUnavailableException'
        && !$pdo->readMembership(), 'HALF_SCHEMA_FAILS_CLOSED');

    // Guard: only checkout creation and combined payment may read the switch.
    $allowed = [
        'services/marketplace/order/MarketplaceCombinedCheckoutServices.php' => 1,
        'services/marketplace/payment/MarketplacePaymentServices.php' => 1,
    ];
    $found = [];
    $files = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($root.'app', FilesystemIterator::SKIP_DOTS));
    foreach ($files as $file) {
        if ($file->getExtension() !== 'php') continue;
        $source = file_get_contents($file->getPathname());
        $count = substr_count($source, 'combined_checkout.enabled')
            + substr_count($source, 'MarketplaceCombinedCheckoutCancellation::enabled');
        if ($count > 0) $found[substr($file->getPathname(), strlen($root.'app/'))] = $count;
    }
    ksort($found);
    m4cs_expect($found === $allowed, 'SWITCH_READ_ONLY_FOR_CREATION_AND_COMBINED_PAY: saved membership must not depend on the '
        .'switch; use MarketplaceCombinedCheckoutServices::tablesPresent() instead');

    m4cs_expect(!$app->initialized(), 'FINAL_NO_INITIALIZE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof RuntimeException ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4cs_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
