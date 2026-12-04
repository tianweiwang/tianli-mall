<?php
declare(strict_types=1);

/**
 * Payment-gate placement for marketplace cancellation. Real MarketplacePaymentServices with an in-memory
 * database manager stub that counts connections. No App::initialize, database, HTTP, driver or identity actors.
 * The zero-attempt release itself is covered by ms4-cancel-normal (database integration).
 */
use app\services\marketplace\payment\MarketplacePaymentServices;
use crmeb\compat\think\orm\db\connector\Mysql;
use crmeb\exceptions\AuthUnavailableException;
use crmeb\services\pay\marketplace\PaymentAccount;
use crmeb\services\pay\marketplace\PaymentAdapter;
use crmeb\services\pay\marketplace\TestPaymentDriver;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m4cg_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4cg_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RuntimeException($code);
}

/** Thrown when a call gets past the payment gate and asks the connection for its PDO. */
final class M4cgReachedConnection extends LogicException {}

/** @return string outcome of one call: GATE (refused before any connection or driver use), CONNECTION, or the throwable class */
function m4cg_outcome(callable $call, object $db): string
{
    $connects = $db->connects;
    $drivers = $GLOBALS['m4cg_driver_makes'];
    try {
        $call();
    } catch (M4cgReachedConnection) {
        return 'CONNECTION';
    } catch (AuthUnavailableException) {
        return $db->connects === $connects && $GLOBALS['m4cg_driver_makes'] === $drivers ? 'GATE' : 'UNAVAILABLE_AFTER_USE';
    }
    return 'RETURNED';
}

function m4cg_gate(\think\App $app, bool $open): void
{
    putenv('APP_ENV='.($open ? 'testing' : 'production'));
    $app->config->set(['payment'=>['test_enabled'=>$open] + (array)$app->config->get('marketplace.payment')], 'marketplace');
    m4cg_expect((getenv('APP_ENV') === 'testing') === $open
        && $app->config->get('marketplace.payment.test_enabled') === $open, 'GATE_SET');
}

try {
    $root = dirname(__DIR__, 3).'/crmeb/';
    require_once $root.'vendor/autoload.php';
    $app = new \think\App($root);
    require_once $root.'vendor/topthink/framework/src/helper.php';
    m4cg_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');
    $runtime = '/tmp/ms4-cancel-payment-gate/';
    m4cg_expect(!file_exists($runtime) && mkdir($runtime, 0700), 'OWN_TMPFS_RUNTIME');
    $app->setRuntimePath($runtime);
    $app->env->set(['APP_DEBUG'=>false, 'CACHE_DRIVER'=>'file']);
    $app->bind(require $root.'app/provider.php');
    foreach (['app','cache','log','marketplace','database'] as $name) {
        $app->config->set(require $root.'config/'.$name.'.php', $name);
    }

    // DAO constructors read the table prefix; any later use of the connection is recorded and refused.
    $db = new class {
        public int $connects = 0;
        public function connect(): object
        {
            ++$this->connects;
            return new class {
                public function getConfig(string $name): mixed { return $name === 'prefix' ? 'eb_' : null; }
                public function getPdo(): never { throw new M4cgReachedConnection(); }
            };
        }
    };
    $app->instance('think\DbManager', $db);
    $app->instance('db', $db);
    $GLOBALS['m4cg_driver_makes'] = 0;
    $app->bind(PaymentAdapter::class, static function () {
        ++$GLOBALS['m4cg_driver_makes'];
        throw new M4cgReachedConnection();
    });

    $service = $app->make(MarketplacePaymentServices::class);
    m4cg_expect($service instanceof MarketplacePaymentServices && $db->connects === 4, 'SERVICE_WIRED_WITHOUT_DATABASE');
    $payment = ['attempts'=>[]];
    $cancel = static fn () => $service->closeForCancellation(1, 'cp-gate-1', $payment);
    $create = static fn () => $service->createForCustomer(1, 'cp-gate-1', 'pay-gate-1');
    $account = (new ReflectionClass(PaymentAccount::class))->newInstanceWithoutConstructor();
    $driver = (new ReflectionClass(TestPaymentDriver::class))->newInstanceWithoutConstructor();
    $pdo = new class extends PDO { public function __construct() {} };
    $connection = (new ReflectionClass(Mysql::class))->newInstanceWithoutConstructor();
    $apply = static fn () => $service->applyCombinedTestAllocation($connection, $pdo, 1, 1, 1, 'cp-gate-1', $account, time());
    $consume = static fn () => $service->consumeCombinedAllocationContext($driver, [], $account, 'pay-gate-1', 'trade-1');

    // Production: cancellation still reaches the order (and releases it when nothing was ever paid).
    m4cg_gate($app, false);
    m4cg_expect(m4cg_outcome($cancel, $db) === 'CONNECTION', 'CLOSED_GATE_CANCEL_REACHES_ORDER');
    // Every payment entry stays refused before any connection or driver use.
    m4cg_expect(m4cg_outcome($create, $db) === 'GATE', 'CLOSED_GATE_CREATE_REFUSED');
    m4cg_expect(m4cg_outcome($apply, $db) === 'GATE', 'CLOSED_GATE_COMBINED_APPLY_REFUSED');
    m4cg_expect(m4cg_outcome($consume, $db) === 'GATE', 'CLOSED_GATE_COMBINED_CONSUME_REFUSED');

    // A half-open gate (testing flag on outside the testing environment) is still closed.
    putenv('APP_ENV=production');
    $app->config->set(['payment'=>['test_enabled'=>true] + (array)$app->config->get('marketplace.payment')], 'marketplace');
    m4cg_expect(m4cg_outcome($create, $db) === 'GATE', 'HALF_OPEN_GATE_CREATE_REFUSED');
    m4cg_expect(m4cg_outcome($cancel, $db) === 'CONNECTION', 'HALF_OPEN_GATE_CANCEL_REACHES_ORDER');

    // Testing: the same entries pass the gate.
    m4cg_gate($app, true);
    m4cg_expect(m4cg_outcome($cancel, $db) === 'CONNECTION', 'OPEN_GATE_CANCEL_REACHES_ORDER');
    m4cg_expect(m4cg_outcome($create, $db) === 'CONNECTION', 'OPEN_GATE_CREATE_REACHES_ORDER');

    m4cg_expect($GLOBALS['m4cg_driver_makes'] === 0 && !$app->initialized(), 'FINAL_NO_DRIVER_NO_INITIALIZE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof RuntimeException ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4cg_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
