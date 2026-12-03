<?php
declare(strict_types=1);

/**
 * Legacy friend-pay detail only reads legacy orders. V1 marketplace orders live in the same store_order table but
 * never use friend pay, so the detail must refuse them before buyer, items and amount are read. Real
 * StoreOrderServices with an in-memory DAO stub; no App::initialize, database, HTTP or identity actors.
 */
use app\services\order\StoreOrderServices;
use crmeb\exceptions\ApiException;
use crmeb\exceptions\AuthUnavailableException;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m4fd_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4fd_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new M4fdAssertion($code);
}

final class M4fdAssertion extends LogicException {}
/** Thrown when getFriendDetail gets past its guards and starts reading the order view. */
final class M4fdReachedView extends LogicException {}

/** ApiException translates through app/common.php, which this test does not load. */
function getLang($message, array $replace = []): string
{
    return (string)$message;
}

final class M4fdRow
{
    public function __construct(private array $data) {}
    public function toArray(): array { return $this->data; }
}

final class M4fdDao
{
    public ?array $row = null;
    public function getOne(array $where): ?M4fdRow
    {
        return $this->row !== null && (int)$this->row['id'] === (int)$where['id'] ? new M4fdRow($this->row) : null;
    }
}

function m4fd_order(array $override = []): array
{
    return $override + ['id'=>61, 'order_id'=>'cp-friend-61', 'uid'=>7, 'pay_uid'=>0, 'is_del'=>0, 'paid'=>0,
        'marketplace_trade_version'=>0];
}

/** @return string REFUSED:<message>, UNAVAILABLE or VIEW */
function m4fd_detail(StoreOrderServices $service, M4fdDao $dao, array $order, int $viewer): string
{
    $dao->row = $order;
    try {
        $service->getFriendDetail($order['id'], $viewer);
    } catch (M4fdReachedView) {
        return 'VIEW';
    } catch (AuthUnavailableException) {
        return 'UNAVAILABLE';
    } catch (ApiException $error) {
        return 'REFUSED:'.$error->getMessage();
    }
    return 'RETURNED';
}

try {
    $root = dirname(__DIR__, 3).'/crmeb/';
    require_once $root.'vendor/autoload.php';
    $app = new \think\App($root);
    require_once $root.'vendor/topthink/framework/src/helper.php';
    m4fd_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');

    // Real guard code; only the view builder after the guards is replaced by a marker.
    $service = (new ReflectionClass(new class extends StoreOrderServices {
        public function __construct() {}
        public function tidyOrder($order, bool $detail = false, $isPic = false): never { throw new M4fdReachedView(); }
    }))->newInstanceWithoutConstructor();
    $dao = new M4fdDao();
    (new ReflectionProperty(StoreOrderServices::class, 'dao'))->setValue($service, $dao);

    // Legacy friend-pay detail keeps working for the owner and the friend (legacy behaviour unchanged).
    $legacy = m4fd_order();
    m4fd_expect(m4fd_detail($service, $dao, $legacy, 7) === 'VIEW', 'LEGACY_OWNER_REACHES_VIEW');
    m4fd_expect(m4fd_detail($service, $dao, $legacy, 9) === 'VIEW', 'LEGACY_FRIEND_REACHES_VIEW');
    m4fd_expect(m4fd_detail($service, $dao, m4fd_order(['marketplace_trade_version'=>null]), 9) === 'VIEW',
        'NULL_VERSION_IS_LEGACY');

    // A never-shared V1 marketplace order is refused for any viewer, before the view is built.
    $v1 = m4fd_order(['marketplace_trade_version'=>1, 'paid'=>1]);
    m4fd_expect(m4fd_detail($service, $dao, $v1, 9) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_STRANGER_REFUSED');
    m4fd_expect(m4fd_detail($service, $dao, $v1, 7) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_OWNER_REFUSED');
    m4fd_expect(m4fd_detail($service, $dao, m4fd_order(['marketplace_trade_version'=>'1']), 9)
        === 'REFUSED:当前操作尚未适配多商户订单', 'V1_STRING_VERSION_REFUSED');

    // A row without the trade version column fails closed instead of being treated as legacy.
    $unknown = m4fd_order();
    unset($unknown['marketplace_trade_version']);
    m4fd_expect(m4fd_detail($service, $dao, $unknown, 9) === 'UNAVAILABLE', 'MISSING_VERSION_UNAVAILABLE');

    // A missing order is still reported as missing.
    $dao->row = null;
    try {
        $service->getFriendDetail(404, 9);
        m4fd_expect(false, 'MISSING_ORDER_REFUSED');
    } catch (ApiException $error) {
        m4fd_expect($error->getMessage() === '订单不存在', 'MISSING_ORDER_REFUSED');
    }

    m4fd_expect(!$app->initialized(), 'FINAL_NO_INITIALIZE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof M4fdAssertion ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4fd_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
