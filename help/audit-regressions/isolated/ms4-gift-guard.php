<?php
declare(strict_types=1);

/**
 * Legacy gift detail/receive only accept saved legacy gift orders. A V1 marketplace order (never a gift) or a
 * legacy non-gift order must be refused before the gift key is disclosed or the recipient is rewritten.
 * Real StoreOrderServices with an in-memory DAO stub; no App::initialize, database, HTTP or identity actors.
 */
use app\services\order\StoreOrderServices;
use crmeb\exceptions\ApiException;
use crmeb\exceptions\AuthUnavailableException;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m4gg_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4gg_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new M4ggAssertion($code);
}

final class M4ggAssertion extends LogicException {}
/** Thrown when giftDetail gets past its guards and starts building the gift view. */
final class M4ggReachedView extends LogicException {}

/** ApiException translates through app/common.php, which this test does not load. */
function getLang($message, array $replace = []): string
{
    return (string)$message;
}

final class M4ggRow implements ArrayAccess
{
    public function __construct(private array $data) {}
    public function toArray(): array { return $this->data; }
    public function getData(): array { return $this->data; }
    public function offsetExists(mixed $offset): bool { return array_key_exists($offset, $this->data); }
    public function offsetGet(mixed $offset): mixed { return $this->data[$offset]; }
    public function offsetSet(mixed $offset, mixed $value): void { throw new LogicException('READ_ONLY_ROW'); }
    public function offsetUnset(mixed $offset): void { throw new LogicException('READ_ONLY_ROW'); }
}

final class M4ggDao
{
    public ?array $row = null;
    public array $updates = [];
    public function getOne(array $where): ?M4ggRow
    {
        return $this->row !== null && (int)$this->row['id'] === (int)$where['id'] ? new M4ggRow($this->row) : null;
    }
    public function get($id): ?M4ggRow
    {
        return $this->row !== null && (int)$this->row['id'] === (int)$id ? new M4ggRow($this->row) : null;
    }
    public function update($id, array $data): bool
    {
        $this->updates[] = [$id, $data];
        return true;
    }
}

function m4gg_order(array $override = []): array
{
    return $override + ['id'=>51, 'order_id'=>'cp-gift-51', 'uid'=>7, 'is_del'=>0, 'paid'=>1, 'status'=>0,
        'refund_status'=>0, 'is_gift'=>1, 'gift_uid'=>0, 'gift_mark'=>'', 'marketplace_trade_version'=>0];
}

function m4gg_key(array $order): string
{
    return md5($order['id'].'_'.$order['order_id'].'_'.$order['uid']);
}

/** @return string REFUSED:<message>, UNAVAILABLE, VIEW, or RECEIVED/NOT_RECEIVED */
function m4gg_detail(StoreOrderServices $service, M4ggDao $dao, array $order): string
{
    $dao->row = $order;
    try {
        $service->giftDetail($order['id']);
    } catch (M4ggReachedView) {
        return 'VIEW';
    } catch (AuthUnavailableException) {
        return 'UNAVAILABLE';
    } catch (ApiException $error) {
        return 'REFUSED:'.$error->getMessage();
    }
    return 'RETURNED';
}

function m4gg_receive(StoreOrderServices $service, M4ggDao $dao, array $order): string
{
    $dao->row = $order;
    $dao->updates = [];
    try {
        $result = $service->receiveGift(9, $order['id'], m4gg_key($order), 1, 'n', 'p', 0, 0);
    } catch (AuthUnavailableException) {
        return $dao->updates === [] ? 'UNAVAILABLE' : 'UNAVAILABLE_AFTER_WRITE';
    } catch (ApiException $error) {
        return $dao->updates === [] ? 'REFUSED:'.$error->getMessage() : 'REFUSED_AFTER_WRITE';
    }
    if ($result !== true) return 'NOT_RECEIVED';
    return count($dao->updates) === 1 && $dao->updates[0][1]['gift_uid'] === 9 ? 'RECEIVED' : 'BAD_WRITE';
}

try {
    $root = dirname(__DIR__, 3).'/crmeb/';
    require_once $root.'vendor/autoload.php';
    $app = new \think\App($root);
    require_once $root.'vendor/topthink/framework/src/helper.php';
    m4gg_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');

    // Real guard code; only the view builder after the guards is replaced by a marker.
    $service = (new ReflectionClass(new class extends StoreOrderServices {
        public function __construct() {}
        public function tidyOrder($order, bool $detail = false, $isPic = false): never { throw new M4ggReachedView(); }
    }))->newInstanceWithoutConstructor();
    $dao = new M4ggDao();
    (new ReflectionProperty(StoreOrderServices::class, 'dao'))->setValue($service, $dao);

    // A saved legacy gift order keeps working.
    $gift = m4gg_order();
    m4gg_expect(m4gg_detail($service, $dao, $gift) === 'VIEW', 'LEGACY_GIFT_DETAIL_REACHES_VIEW');
    m4gg_expect(m4gg_receive($service, $dao, $gift) === 'RECEIVED', 'LEGACY_GIFT_RECEIVED');
    m4gg_expect(m4gg_detail($service, $dao, m4gg_order(['marketplace_trade_version'=>null])) === 'VIEW', 'NULL_VERSION_IS_LEGACY');

    // A V1 marketplace order is never a gift: refused before the key is disclosed or the recipient changes.
    $v1 = m4gg_order(['is_gift'=>0, 'marketplace_trade_version'=>1]);
    m4gg_expect(m4gg_detail($service, $dao, $v1) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_DETAIL_REFUSED');
    m4gg_expect(m4gg_receive($service, $dao, $v1) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_RECEIVE_REFUSED');
    $v1Gift = m4gg_order(['marketplace_trade_version'=>1]);
    m4gg_expect(m4gg_detail($service, $dao, $v1Gift) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_GIFT_FLAG_DETAIL_REFUSED');
    m4gg_expect(m4gg_receive($service, $dao, $v1Gift) === 'REFUSED:当前操作尚未适配多商户订单', 'V1_GIFT_FLAG_RECEIVE_REFUSED');

    // A legacy order that was not bought as a gift cannot be claimed as one.
    $plain = m4gg_order(['is_gift'=>0]);
    m4gg_expect(m4gg_detail($service, $dao, $plain) === 'REFUSED:礼物不存在', 'LEGACY_PLAIN_DETAIL_REFUSED');
    m4gg_expect(m4gg_receive($service, $dao, $plain) === 'REFUSED:礼物不存在', 'LEGACY_PLAIN_RECEIVE_REFUSED');

    // A row without the trade version column fails closed instead of being treated as legacy.
    $unknown = m4gg_order();
    unset($unknown['marketplace_trade_version']);
    m4gg_expect(m4gg_detail($service, $dao, $unknown) === 'UNAVAILABLE', 'MISSING_VERSION_DETAIL_UNAVAILABLE');
    m4gg_expect(m4gg_receive($service, $dao, $unknown) === 'UNAVAILABLE', 'MISSING_VERSION_RECEIVE_UNAVAILABLE');

    m4gg_expect(!$app->initialized(), 'FINAL_NO_INITIALIZE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof M4ggAssertion ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4gg_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
