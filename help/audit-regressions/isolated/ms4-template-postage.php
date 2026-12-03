<?php
declare(strict_types=1);

/**
 * Template postage quote selection. Real getOrderPriceGroup with in-memory template, region,
 * free-rule and configuration stubs. No App::initialize, database, HTTP or identity actors.
 */
use app\dao\system\config\SystemConfigDao;
use app\services\marketplace\order\MarketplacePostageAllocation;
use app\services\order\StoreOrderComputedServices;
use app\services\shipping\ShippingTemplatesFreeServices;
use app\services\shipping\ShippingTemplatesRegionServices;
use app\services\shipping\ShippingTemplatesServices;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m4tp_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m4tp_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new RuntimeException($code);
}

function m4tp_line(int $id, int $freight, int $tempId, string $postage = '0.00'): array
{
    return ['id'=>$id, 'marketplace_cart_ref'=>'cart-'.$id, 'product_id'=>$id, 'cart_num'=>1,
        'truePrice'=>'10.00', 'sum_price'=>'10.00', 'costPrice'=>'1.00', 'vip_truePrice'=>'0.00', 'price_type'=>'',
        'productInfo'=>['freight'=>$freight, 'temp_id'=>$tempId, 'postage'=>$postage, 'is_virtual'=>0,
            'attrInfo'=>['id'=>$id + 100, 'weight'=>'0', 'volume'=>'0']]];
}

/** @return array<string,string> cart_ref => weight */
function m4tp_weights(array $group): array
{
    $weights = [];
    foreach ($group['marketplace_postage_weights'] as $line) $weights[$line['cart_ref']] = $line['weight'];
    return $weights;
}

/** @return array<string,string> cart_ref => allocated postage */
function m4tp_allocate(array $group): array
{
    $allocated = [];
    foreach (MarketplacePostageAllocation::allocate($group['storePostage'], $group['marketplace_postage_weights']) as $line) {
        $allocated[$line['cart_ref']] = $line['postage'];
    }
    return $allocated;
}

try {
    $root = dirname(__DIR__, 3).'/crmeb/';
    require_once $root.'vendor/autoload.php';
    $app = new \think\App($root);
    require_once $root.'vendor/topthink/framework/src/helper.php';
    m4tp_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');
    $runtime = '/tmp/ms4-template-postage/';
    m4tp_expect(!file_exists($runtime) && mkdir($runtime, 0700), 'OWN_TMPFS_RUNTIME');
    $app->setRuntimePath($runtime);
    $app->env->set(['APP_DEBUG'=>false, 'CACHE_DRIVER'=>'file']);
    $app->register(\app\AppService::class);
    $app->bind(require $root.'app/provider.php');
    foreach (['app','cache','log','marketplace','database'] as $name) {
        $app->config->set(require $root.'config/'.$name.'.php', $name);
    }
    require_once $root.'app/common.php';
    m4tp_expect($app->config->get('marketplace.enabled') === false, 'CLOSED_FREIGHT_POLICY');

    // Two templates share the 10.00 first-item price; continuations are 1.00 and 5.00.
    $app->instance(SystemConfigDao::class, new class {
        public function getConfigValue(string $name): string { return $name === 'store_free_postage' ? '"1000"' : 'null'; }
    });
    $app->instance(ShippingTemplatesServices::class, new class {
        public function getShippingColumn(array $where, string $field, string $key): array
        {
            return [1=>['type'=>1,'appoint'=>0], 2=>['type'=>1,'appoint'=>0], 3=>['type'=>1,'appoint'=>0]];
        }
    });
    $app->instance(ShippingTemplatesRegionServices::class, new class {
        public function getTempRegionList(array $tempIds, array $cityIds, string $field, string $key): array
        {
            return [
                1=>['temp_id'=>1,'first'=>'1','first_price'=>'0.00','continue'=>'1','continue_price'=>'0.00'],
                2=>['temp_id'=>2,'first'=>'1','first_price'=>'10.00','continue'=>'1','continue_price'=>'1.00'],
                3=>['temp_id'=>3,'first'=>'1','first_price'=>'10.00','continue'=>'1','continue_price'=>'5.00'],
            ];
        }
    });
    $app->instance(ShippingTemplatesFreeServices::class, new class {
        public function isFreeList(array $tempIds, $cityId, int $value, string $field, string $key): array { return []; }
    });

    $service = $app->make(StoreOrderComputedServices::class);
    $addr = ['city_id'=>1, 'uid'=>1];
    $user = ['uid'=>1, 'is_money_level'=>0];
    $quote = static fn (array $cart, bool $marketplace = true): array
        => $service->getOrderPriceGroup('1000', $cart, $addr, $user, 1, 0, $marketplace);

    // A first: 10 + 5 = 15; B first: 10 + 1 = 11. The 15.00 plan's own lines must be kept.
    $two = $quote([m4tp_line(1, 3, 2), m4tp_line(2, 3, 3)]);
    m4tp_expect($two['storePostage'] === '15.00', 'TWO_TEMPLATES_MAX_PLAN_TOTAL');
    m4tp_expect(m4tp_weights($two) === ['cart-1'=>'10.000000', 'cart-2'=>'5.000000'], 'TWO_TEMPLATES_MAX_PLAN_WEIGHTS');
    m4tp_expect(m4tp_allocate($two) === ['cart-1'=>'10.00', 'cart-2'=>'5.00'], 'TWO_TEMPLATES_ALLOCATION');

    $reversed = $quote([m4tp_line(2, 3, 3), m4tp_line(1, 3, 2)]);
    m4tp_expect($reversed['storePostage'] === '15.00', 'REVERSED_ORDER_MAX_PLAN_TOTAL');
    m4tp_expect(m4tp_weights($reversed) === ['cart-2'=>'5.000000', 'cart-1'=>'10.000000'], 'REVERSED_ORDER_MAX_PLAN_WEIGHTS');

    // A fixed 2.00 line joins the order: 17.00 in total, not all of it on the fixed line.
    $mixed = $quote([m4tp_line(1, 3, 2), m4tp_line(2, 3, 3), m4tp_line(3, 2, 0, '2.00')]);
    m4tp_expect($mixed['storePostage'] === '17.00', 'MIXED_FIXED_TOTAL');
    m4tp_expect(m4tp_weights($mixed) === ['cart-1'=>'10.000000', 'cart-2'=>'5.000000', 'cart-3'=>'2.000000'], 'MIXED_FIXED_WEIGHTS');
    m4tp_expect(m4tp_allocate($mixed) === ['cart-1'=>'10.00', 'cart-2'=>'5.00', 'cart-3'=>'2.00'], 'MIXED_FIXED_ALLOCATION');

    // The ordinary path keeps its own total.
    $legacy = $quote([m4tp_line(1, 3, 2), m4tp_line(2, 3, 3)], false);
    m4tp_expect((string)$legacy['storePostage'] === '15.00' && !isset($legacy['marketplace_postage_weights']), 'LEGACY_TOTAL_UNCHANGED');

    m4tp_expect(!$app->initialized() && $app->config->get('marketplace.enabled') === false, 'FINAL_CLOSED_GATE');
    echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
        'sql_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof RuntimeException ? $error->getMessage() : null,
        'warning'=>$GLOBALS['m4tp_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
