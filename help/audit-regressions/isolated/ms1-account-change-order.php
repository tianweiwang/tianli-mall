<?php
declare(strict_types=1);

/**
 * Employee, role and platform merchant changes must finish every business check (actor authorization,
 * concurrent-change detection, missing role, duplicate account/name, closed merchant) before any session
 * is put into its change-protection state. A business refusal after protection would leave that state
 * behind and block the affected employees' logins.
 *
 * Real EmployeeServices, RoleServices, MerchantAdminServices, AccountChangeGuard and MerchantManagementInput;
 * DAOs, actor authorization, audit and the session store are in-memory recorders defined before autoload.
 * No App::initialize, database, Redis, HTTP or identity actors.
 */

namespace app\dao\marketplace {
    function m1ac_event(string $event): void { $GLOBALS['m1ac_events'][] = $event; }

    /** What MySQL raises when a unique index refuses a write (ER_DUP_ENTRY). */
    function m1ac_duplicate(): \PDOException
    {
        $error = new \PDOException('Duplicate entry');
        $error->errorInfo = ['23000', 1062, 'Duplicate entry'];
        return $error;
    }

    final class EmployeeDao
    {
        public array $rows = [];
        public array $taken = [];
        public array $roleIds = [];
        public array $merchantIds = [];
        /** Applied right after the first unlocked read, to simulate a concurrent writer. */
        public ?array $driftAfterRead = null;
        /** Committed by a concurrent transaction after this one's probe: invisible to accountExists, refused by uq_employee_account. */
        public ?string $raceAccount = null;

        public function findForManagement($ctx, int $id, bool $lock = false): ?array
        {
            m1ac_event($lock ? 'employee_read_lock' : 'employee_read');
            $row = $this->rows[$id] ?? null;
            if (!$lock && $this->driftAfterRead !== null) {
                $this->rows[$id] = array_replace($this->rows[$id], $this->driftAfterRead);
                $this->driftAfterRead = null;
            }
            return $row;
        }
        public function accountExists(string $account, ?int $excludeId = null): bool
        {
            m1ac_event('account_exists');
            return in_array($account, $this->taken, true);
        }
        public function claimAccount($ctx, int $id, string $account): int
        {
            m1ac_event('account_claim');
            if ($account === $this->raceAccount) throw m1ac_duplicate();
            $this->rows[$id]['account'] = $account;
            return 1;
        }
        public function updateForManagement($ctx, int $id, array $changes, int $now): int
        {
            if (($changes['account'] ?? null) === $this->raceAccount && $this->raceAccount !== null) throw m1ac_duplicate();
            m1ac_event('employee_update');
            $this->rows[$id] = array_replace($this->rows[$id], $changes, ['update_time'=>$now]);
            return 1;
        }
        public function idsForRole($ctx, int $roleId, bool $lock = false): array
        {
            m1ac_event($lock ? 'role_employees_lock' : 'role_employees');
            return $this->roleIds;
        }
        public function idsForPlatformMerchant($scope, bool $lock = false): array
        {
            m1ac_event($lock ? 'merchant_employees_lock' : 'merchant_employees');
            return $this->merchantIds;
        }
    }

    final class RoleDao
    {
        public array $rows = [];
        public array $names = [];
        /** Committed by a concurrent transaction after this one's probe: refused by uq_mer_role_name. */
        public ?string $raceName = null;
        public function findForManagement($ctx, int $id, bool $lock = false): ?array
        {
            m1ac_event($lock ? 'role_read_lock' : 'role_read');
            return $this->rows[$id] ?? null;
        }
        public function nameExists($ctx, string $name, ?int $excludeId = null): bool
        {
            m1ac_event('role_name_exists');
            return in_array($name, $this->names, true);
        }
        public function claimName($ctx, int $id, string $name): int
        {
            m1ac_event('role_name_claim');
            if ($name === $this->raceName) throw m1ac_duplicate();
            $this->rows[$id]['name'] = $name;
            return 1;
        }
        public function updateForManagement($ctx, int $id, array $changes, int $now): int
        {
            if (($changes['name'] ?? null) === $this->raceName && $this->raceName !== null) throw m1ac_duplicate();
            m1ac_event('role_update');
            $this->rows[$id] = array_replace($this->rows[$id], $changes, ['update_time'=>$now]);
            return 1;
        }
    }

    final class MerchantDao
    {
        public ?array $row = null;
        public function findForPlatform($scope, bool $lock = false): ?array
        {
            m1ac_event($lock ? 'merchant_read_lock' : 'merchant_read');
            return $this->row;
        }
        public function updateForPlatform($scope, array $changes, int $now): int
        {
            m1ac_event('merchant_update');
            $this->row = array_replace($this->row, $changes, ['update_time'=>$now]);
            return 1;
        }
    }

    final class PasswordSetupDao {}
}

namespace app\services\marketplace {
    use app\dao\marketplace\scope\PlatformScope;
    use app\services\marketplace\context\MerchantContext;
    use crmeb\exceptions\MerchantForbiddenException;
    use function app\dao\marketplace\m1ac_event;

    final class EmployeeAuthServices
    {
        public bool $denyLocked = false;
        public function authorizeAction(MerchantContext $ctx, string $permission, bool $lock = false): void
        {
            m1ac_event($lock ? 'authorize_lock' : 'authorize');
            if ($lock && $this->denyLocked) throw new MerchantForbiddenException();
        }
        public static function normalizeAccount(string $account): string
        {
            return strtolower(trim($account));
        }
    }

    final class PlatformAccessServices
    {
        public function authorizeScope(PlatformScope $scope, string $permission): void
        {
            m1ac_event('authorize_scope');
        }
    }

    final class AuditLogServices
    {
        public array $records = [];
        public function record(string $actorType, int $actorId, ?int $merId, string $action, string $resourceType,
            string $resourceId, string $result, array $detail = []): void
        {
            m1ac_event('audit');
            $this->records[] = $detail;
        }
    }
}

namespace crmeb\services\auth {
    use function app\dao\marketplace\m1ac_event;

    final class AuthSessionStore
    {
        public static function fromConfig(): self { return new self(); }
        public function beginChange(string $app, string $id): string
        {
            m1ac_event('protect:'.$id);
            return 'owner-'.$id;
        }
        public function completeChange(string $app, string $id, string $owner): void
        {
            m1ac_event('complete:'.$id);
        }
    }
}

namespace {
    use app\dao\marketplace\EmployeeDao;
    use app\dao\marketplace\MerchantDao;
    use app\dao\marketplace\PasswordSetupDao;
    use app\dao\marketplace\RoleDao;
    use app\dao\marketplace\scope\PlatformScope;
    use app\services\marketplace\AuditLogServices;
    use app\services\marketplace\context\MerchantContext;
    use app\services\marketplace\EmployeeAuthServices;
    use app\services\marketplace\EmployeeServices;
    use app\services\marketplace\MerchantAdminServices;
    use app\services\marketplace\PlatformAccessServices;
    use app\services\marketplace\RoleServices;
    use crmeb\exceptions\AuthUnavailableException;
    use think\exception\HttpException;

    ini_set('display_errors', '0');
    ini_set('log_errors', '0');
    ini_set('zend.exception_ignore_args', '1');
    umask(0077);
    set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
        $GLOBALS['m1ac_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
        throw new RuntimeException('PHP_RUNTIME_WARNING');
    });
    $assertions = 0;
    function m1ac_expect(bool $ok, string $code): void
    {
        ++$GLOBALS['assertions'];
        if (!$ok) throw new M1acAssertion($code);
    }

    final class M1acAssertion extends LogicException {}

    /** AuthException translates through app/common.php, which this test does not load. */
    function getLang($message, array $replace = []): string
    {
        return (string)$message;
    }

    final class M1acPdo extends PDO
    {
        public bool $open = false;
        public function __construct() {}
        public function inTransaction(): bool { return $this->open; }
    }

    final class M1acConnection
    {
        public function __construct(private M1acPdo $pdo) {}
        public function connect(): M1acPdo { return $this->pdo; }
        public function getPdo(): M1acPdo { return $this->pdo; }
        public function transaction(callable $callback): mixed
        {
            $GLOBALS['m1ac_events'][] = 'tx_begin';
            $this->pdo->open = true;
            try {
                $result = $callback();
            } catch (Throwable $error) {
                $this->pdo->open = false;
                $GLOBALS['m1ac_events'][] = 'rollback';
                throw $error;
            }
            $this->pdo->open = false;
            $GLOBALS['m1ac_events'][] = 'commit';
            return $result;
        }
    }

    /** @return array{0:string,1:list<string>} outcome (OK, HTTP:<status>, UNAVAILABLE) and the recorded events */
    function m1ac_run(callable $call): array
    {
        $GLOBALS['m1ac_events'] = [];
        try {
            $call();
            $outcome = 'OK';
        } catch (AuthUnavailableException) {
            $outcome = 'UNAVAILABLE';
        } catch (HttpException $error) {
            $outcome = 'HTTP:'.$error->getStatusCode();
        }
        return [$outcome, $GLOBALS['m1ac_events']];
    }

    function m1ac_protected(array $events): bool
    {
        foreach ($events as $event) {
            if (str_starts_with($event, 'protect:')) return true;
        }
        return false;
    }

    /** Every listed event occurs, in this order. */
    function m1ac_ordered(array $events, array $wanted): bool
    {
        $at = -1;
        foreach ($wanted as $event) {
            $next = array_search($event, array_slice($events, $at + 1), true);
            if ($next === false) return false;
            $at += $next + 1;
        }
        return true;
    }

    /** A refusal: rolled back, nothing written, no session put into change protection. */
    function m1ac_refused_cleanly(array $events): bool
    {
        return !m1ac_protected($events) && in_array('rollback', $events, true)
            && !in_array('commit', $events, true)
            && array_filter($events, static fn ($e) => str_ends_with($e, '_update')) === [];
    }

    try {
        $root = dirname(__DIR__, 3).'/crmeb/';
        require_once $root.'vendor/autoload.php';
        $app = new \think\App($root);
        require_once $root.'vendor/topthink/framework/src/helper.php';
        m1ac_expect(app() === $app && !$app->initialized(), 'REAL_COMPONENT_APP');
        $app->instance('db', new class(new M1acConnection(new M1acPdo())) {
            public function __construct(private M1acConnection $connection) {}
            public function connect(): M1acConnection { return $this->connection; }
        });
        $GLOBALS['m1ac_logs'] = [];
        $app->instance('log', new class {
            public function record($message, $level = 'info', array $context = [], bool $lazy = true): self
            {
                $GLOBALS['m1ac_logs'][] = (string)$message;
                return $this;
            }
        });
        m1ac_expect((new ReflectionClass(EmployeeDao::class))->getFileName() === __FILE__, 'RECORDER_DAOS_IN_USE');

        $ctx = new MerchantContext(5, 70, ['merchant.employee.manage', 'merchant.role.manage'], 'v1', 'req-1');
        $employees = new EmployeeDao();
        $roles = new RoleDao();
        $auth = new EmployeeAuthServices();
        $employeeService = new EmployeeServices($employees, $roles, new PasswordSetupDao(), $auth);
        $roleService = new RoleServices($auth, $roles, $employees);
        $employeeRow = ['id'=>71, 'mer_id'=>5, 'account'=>'clerk', 'role_id'=>3, 'name'=>'店员',
            'avatar'=>'', 'status'=>1, 'update_time'=>1];
        $roleRow = ['id'=>3, 'mer_id'=>5, 'name'=>'运营', 'permissions'=>['merchant.profile.read', 'product.read'],
            'update_time'=>1];
        $reset = static function () use ($employees, $roles, $auth, $employeeRow, $roleRow): void {
            $employees->rows = [71=>$employeeRow];
            $employees->taken = ['boss'];
            $employees->roleIds = [71, 72];
            $employees->driftAfterRead = null;
            $employees->raceAccount = null;
            $roles->rows = [3=>$roleRow];
            $roles->names = ['店长'];
            $roles->raceName = null;
            $auth->denyLocked = false;
        };

        // Employee: renaming the account to one already in use is refused before any session is protected.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['account'=>'boss']));
        m1ac_expect($outcome === 'HTTP:422', 'EMPLOYEE_DUPLICATE_ACCOUNT_422');
        m1ac_expect(m1ac_refused_cleanly($events), 'EMPLOYEE_DUPLICATE_ACCOUNT_NOT_PROTECTED');
        m1ac_expect(m1ac_ordered($events, ['tx_begin', 'authorize_lock', 'employee_read_lock', 'account_exists']),
            'EMPLOYEE_CHECKS_RUN_IN_TRANSACTION');

        // Employee: moving to a role that does not exist.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['role_id'=>99]));
        m1ac_expect($outcome === 'HTTP:404' && m1ac_refused_cleanly($events), 'EMPLOYEE_MISSING_ROLE_NOT_PROTECTED');

        // Employee: the operator lost the permission by the time the transaction runs.
        $reset();
        $auth->denyLocked = true;
        [$outcome, $events] = m1ac_run(fn () => $employeeService->setStatus($ctx, 71, ['status'=>0]));
        m1ac_expect($outcome === 'HTTP:403' && m1ac_refused_cleanly($events), 'EMPLOYEE_ACTOR_DENIED_NOT_PROTECTED');

        // Employee: another writer changed the row between the plan read and the locked read.
        $reset();
        $employees->driftAfterRead = ['name'=>'别人改过'];
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['account'=>'clerk2']));
        m1ac_expect($outcome === 'UNAVAILABLE' && m1ac_refused_cleanly($events), 'EMPLOYEE_CONCURRENT_CHANGE_NOT_PROTECTED');

        // Employee: a valid account change protects that employee, writes, commits, then completes.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['account'=>'Clerk2']));
        m1ac_expect($outcome === 'OK' && $employees->rows[71]['account'] === 'clerk2', 'EMPLOYEE_ACCOUNT_CHANGED');
        m1ac_expect(m1ac_ordered($events, ['employee_read_lock', 'account_exists', 'account_claim', 'protect:71',
            'employee_update', 'commit', 'complete:71']), 'EMPLOYEE_PROTECT_AFTER_CHECKS_BEFORE_WRITE');

        // Employee: two merchants rename to the same free account at once. Both probes see it free; the unique
        // index refuses the later claim while it is still in preparation, so no session is protected.
        $reset();
        $employees->raceAccount = 'clerk3';
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['account'=>'clerk3']));
        m1ac_expect($outcome === 'HTTP:422', 'EMPLOYEE_RACED_ACCOUNT_422');
        m1ac_expect(m1ac_refused_cleanly($events) && !in_array('complete:71', $events, true),
            'EMPLOYEE_RACED_ACCOUNT_NOT_PROTECTED');
        m1ac_expect(m1ac_ordered($events, ['employee_read_lock', 'account_exists', 'account_claim', 'rollback']),
            'EMPLOYEE_RACED_ACCOUNT_CLAIMED_IN_PREPARATION');
        m1ac_expect($employees->rows[71]['account'] === 'clerk', 'EMPLOYEE_RACED_ACCOUNT_UNCHANGED');

        // Employee: a name-only change touches no session.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $employeeService->update($ctx, 71, ['name'=>'新名字']));
        m1ac_expect($outcome === 'OK' && !m1ac_protected($events) && in_array('commit', $events, true)
            && $employees->rows[71]['name'] === '新名字', 'EMPLOYEE_NAME_ONLY_UNPROTECTED');

        // Role: a duplicate name together with a permission change is refused before its employees are protected.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $roleService->update($ctx, 3,
            ['name'=>'店长', 'permissions'=>['merchant.profile.read']]));
        m1ac_expect($outcome === 'HTTP:422' && m1ac_refused_cleanly($events), 'ROLE_DUPLICATE_NAME_NOT_PROTECTED');

        // Role: the operator lost the permission.
        $reset();
        $auth->denyLocked = true;
        [$outcome, $events] = m1ac_run(fn () => $roleService->update($ctx, 3, ['permissions'=>['merchant.profile.read']]));
        m1ac_expect($outcome === 'HTTP:403' && m1ac_refused_cleanly($events), 'ROLE_ACTOR_DENIED_NOT_PROTECTED');

        // Role: a valid permission change protects the role's employees (read under lock), then writes.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $roleService->update($ctx, 3, ['permissions'=>['merchant.profile.read']]));
        m1ac_expect($outcome === 'OK' && $roles->rows[3]['permissions'] === ['merchant.profile.read'], 'ROLE_PERMISSIONS_CHANGED');
        m1ac_expect(m1ac_ordered($events, ['role_read_lock', 'role_employees_lock', 'protect:71', 'protect:72',
            'role_update', 'commit', 'complete:71', 'complete:72']), 'ROLE_PROTECT_AFTER_CHECKS_BEFORE_WRITE');

        // Role: rename plus permission change while a concurrent writer takes the same free name. The unique
        // index refuses the claim before the role's employees are protected.
        $reset();
        $roles->raceName = '运营三组';
        [$outcome, $events] = m1ac_run(fn () => $roleService->update($ctx, 3,
            ['name'=>'运营三组', 'permissions'=>['merchant.profile.read']]));
        m1ac_expect($outcome === 'HTTP:422' && m1ac_refused_cleanly($events), 'ROLE_RACED_NAME_NOT_PROTECTED');
        m1ac_expect(m1ac_ordered($events, ['role_read_lock', 'role_name_exists', 'role_name_claim', 'rollback']),
            'ROLE_RACED_NAME_CLAIMED_IN_PREPARATION');
        m1ac_expect($roles->rows[3]['name'] === '运营', 'ROLE_RACED_NAME_UNCHANGED');

        // Role: a rename alone touches no session.
        $reset();
        [$outcome, $events] = m1ac_run(fn () => $roleService->update($ctx, 3, ['name'=>'运营二组']));
        m1ac_expect($outcome === 'OK' && !m1ac_protected($events) && $roles->rows[3]['name'] === '运营二组',
            'ROLE_RENAME_UNPROTECTED');
        m1ac_expect(m1ac_ordered($events, ['role_name_exists', 'role_name_claim', 'role_update', 'commit']),
            'ROLE_RENAME_CLAIMED_BEFORE_WRITE');

        // Platform merchant: switching flags on a closed merchant is refused before its employees are protected.
        $merchants = new MerchantDao();
        $audit = new AuditLogServices();
        $merchantService = new MerchantAdminServices($merchants, $roles, $employees, new PasswordSetupDao(),
            new PlatformAccessServices(), $audit);
        $merchantRow = ['id'=>5, 'name'=>'甲店', 'review_status'=>1, 'accept_orders'=>1, 'fulfillment_enabled'=>1,
            'security_locked'=>0, 'closed_at'=>null, 'update_time'=>1];
        $flagsScope = new PlatformScope(1, 'marketplace-merchants-flags', 5);
        $reviewScope = new PlatformScope(1, 'marketplace-merchants-review', 5);
        $reset();
        $employees->merchantIds = [70, 71];
        $merchants->row = ['closed_at'=>1700000000] + $merchantRow;
        [$outcome, $events] = m1ac_run(fn () => $merchantService->flags($flagsScope, ['security_locked'=>1]));
        m1ac_expect($outcome === 'HTTP:422' && m1ac_refused_cleanly($events), 'CLOSED_MERCHANT_FLAGS_NOT_PROTECTED');
        m1ac_expect($audit->records === [], 'CLOSED_MERCHANT_FLAGS_NOT_AUDITED_AS_SUCCESS');

        // Platform merchant: a valid review change protects every employee, writes, audits, then completes.
        $merchants->row = $merchantRow;
        [$outcome, $events] = m1ac_run(fn () => $merchantService->review($reviewScope, ['review_status'=>2]));
        m1ac_expect($outcome === 'OK' && $merchants->row['review_status'] === 2, 'MERCHANT_REVIEW_CHANGED');
        m1ac_expect(m1ac_ordered($events, ['merchant_read_lock', 'authorize_scope', 'merchant_employees_lock',
            'protect:70', 'protect:71', 'merchant_update', 'audit', 'commit', 'complete:70', 'complete:71']),
            'MERCHANT_PROTECT_AFTER_CHECKS_BEFORE_WRITE');
        m1ac_expect(($audit->records[0]['protected_employee_count'] ?? null) === 2, 'MERCHANT_AUDIT_PROTECTED_COUNT');

        m1ac_expect(!$app->initialized(), 'FINAL_NO_INITIALIZE');
        echo json_encode(['status'=>'PASS','assertions'=>$assertions,'app_initialized'=>false,
            'sql_redis_http_identity_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
    } catch (Throwable $error) {
        echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
            'file'=>basename($error->getFile()),'line'=>$error->getLine(),
            'assertion'=>$error instanceof M1acAssertion ? $error->getMessage() : null,
            'events'=>$GLOBALS['m1ac_events'] ?? null,
            'warning'=>$GLOBALS['m1ac_warning'] ?? null]], JSON_THROW_ON_ERROR|JSON_UNESCAPED_UNICODE)."\n";
        exit(1);
    }
}
