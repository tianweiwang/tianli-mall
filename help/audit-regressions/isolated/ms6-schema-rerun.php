<?php
declare(strict_types=1);

/**
 * MS6 metadata apply must recover from an interrupted first run and must never report success while the
 * database is still refused by the startup gate. Real migration and SchemaVersionGate over an in-memory
 * PDO double that answers the gate's information_schema reads; no database, App, HTTP or Redis.
 */
use Audit\Migration\MarketplaceMs6SchemaMigration as Migration;
use crmeb\exceptions\MarketplaceSchemaException as Failure;
use crmeb\services\marketplace\SchemaVersionGate as Gate;

ini_set('display_errors', '0');
ini_set('log_errors', '0');
ini_set('zend.exception_ignore_args', '1');
umask(0077);
set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    $GLOBALS['m6sr_warning'] = ['severity'=>$severity,'file'=>basename($file),'line'=>$line];
    throw new RuntimeException('PHP_RUNTIME_WARNING');
});
$assertions = 0;
function m6sr_expect(bool $ok, string $code): void
{
    ++$GLOBALS['assertions'];
    if (!$ok) throw new M6srAssertion($code);
}
final class M6srAssertion extends LogicException {}

final class M6srStatement
{
    private array $bound = [];
    public function __construct(private M6srPdo $pdo, private string $sql) {}
    public function bindValue($key, $value, $type = null): bool { $this->bound[$key - 1] = $value; return true; }
    public function execute(?array $parameters = null): bool
    {
        $this->pdo->run($this->sql, $parameters ?? array_values($this->bound));
        return true;
    }
    public function fetchAll($mode = null): array { return $this->pdo->result; }
    public function fetchColumn() { return $this->pdo->result === [] ? false : array_values($this->pdo->result[0])[0]; }
    public function rowCount(): int { return $this->pdo->affected; }
}

/** Only the SQL this migration and the gate issue; anything else fails the test. */
final class M6srPdo extends PDO
{
    public bool $table = false;
    public string $comment = Gate::MARKER;
    public array $stored = [];
    public array $writes = [];
    public array $result = [];
    public int $affected = 0;
    private bool $transaction = false;
    private array $pending = [];

    public function __construct() {}
    #[\ReturnTypeWillChange] public function getAttribute($attribute) { return $attribute === PDO::ATTR_DRIVER_NAME ? 'mysql' : null; }
    #[\ReturnTypeWillChange] public function query($sql, $mode = null, ...$args)
    {
        $statement = $this->prepare($sql);
        $statement->execute();
        return $statement;
    }
    #[\ReturnTypeWillChange] public function prepare($sql, $options = []) { return new M6srStatement($this, $sql); }
    #[\ReturnTypeWillChange] public function inTransaction() { return $this->transaction; }
    #[\ReturnTypeWillChange] public function beginTransaction() { $this->transaction = true; $this->pending = $this->stored; return true; }
    #[\ReturnTypeWillChange] public function commit() { $this->transaction = false; return true; }
    #[\ReturnTypeWillChange] public function rollBack() { $this->transaction = false; $this->stored = $this->pending; return true; }
    #[\ReturnTypeWillChange] public function exec($sql)
    {
        if ($sql !== Gate::ddl('eb_') || $this->table) throw new LogicException('UNEXPECTED_DDL');
        $this->writes[] = 'ddl';
        $this->table = true;
        return 0;
    }

    public function run(string $sql, array $parameters): void
    {
        $this->affected = 0;
        $this->result = match (true) {
            $sql === 'SELECT DATABASE()' => [['d'=>'audit']],
            str_starts_with($sql, 'SELECT GET_LOCK('), str_starts_with($sql, 'SELECT RELEASE_LOCK(') => [['l'=>'1']],
            str_contains($sql, 'FROM information_schema.TABLES') => $this->table
                ? [['TABLE_TYPE'=>'BASE TABLE','ENGINE'=>'InnoDB','TABLE_COLLATION'=>'utf8mb4_bin','TABLE_COMMENT'=>$this->comment,'AUTO_INCREMENT'=>null]] : [],
            str_contains($sql, 'FROM information_schema.COLUMNS') => [
                self::column('id', 'tinyint unsigned'), self::column('schema_version', 'int unsigned'),
                self::column('min_app_version', 'varchar(32)', 'ascii', 'ascii_bin'), self::column('updated_at', 'int unsigned')],
            str_contains($sql, 'FROM information_schema.STATISTICS') => [['INDEX_NAME'=>'PRIMARY','NON_UNIQUE'=>0,'SEQ_IN_INDEX'=>1,
                'COLUMN_NAME'=>'id','SUB_PART'=>null,'INDEX_TYPE'=>'BTREE','IS_VISIBLE'=>'YES','EXPRESSION'=>null]],
            str_contains($sql, "CONSTRAINT_TYPE='FOREIGN KEY'") => [],
            str_contains($sql, 'JOIN information_schema.CHECK_CONSTRAINTS') => [
                ['CONSTRAINT_NAME'=>'eb_mm_schema_id','ENFORCED'=>'YES','CHECK_CLAUSE'=>'(`id` = 1)'],
                ['CONSTRAINT_NAME'=>'eb_mm_schema_positive','ENFORCED'=>'YES','CHECK_CLAUSE'=>'(`schema_version` >= 1)']],
            str_starts_with($sql, 'SELECT id,schema_version,min_app_version,updated_at FROM `eb_marketplace_schema`') => $this->stored,
            str_starts_with($sql, 'INSERT INTO `eb_marketplace_schema`') => $this->insert($parameters),
            default => throw new LogicException('UNEXPECTED_SQL'),
        };
    }

    private function insert(array $parameters): array
    {
        if (!$this->table || $this->stored !== []) throw new LogicException('DUPLICATE_SCHEMA_ROW');
        $this->writes[] = 'insert';
        $this->stored = [['id'=>(string)$parameters[0],'schema_version'=>(string)$parameters[1],
            'min_app_version'=>$parameters[2],'updated_at'=>(string)$parameters[3]]];
        $this->affected = 1;
        return [];
    }

    private static function column(string $name, string $type, ?string $charset = null, ?string $collation = null): array
    {
        return ['COLUMN_NAME'=>$name,'COLUMN_TYPE'=>$type,'IS_NULLABLE'=>'NO','COLUMN_DEFAULT'=>null,
            'CHARACTER_SET_NAME'=>$charset,'COLLATION_NAME'=>$collation,'EXTRA'=>'','GENERATION_EXPRESSION'=>''];
    }
}

function m6sr_manifest(): array
{
    return ['product'=>Gate::PRODUCT,'app_version'=>'0.1.0','schema_min'=>1,'schema_max'=>1];
}

/** $ready stands in for the refund prerequisite that the startup gate checks after the metadata row. */
function m6sr_apply(M6srPdo $pdo, bool $ready, ?int &$compatibleCalls = null): array
{
    $compatibleCalls = 0;
    $compatible = static function (PDO $db, string $prefix, array $manifest) use ($ready, &$compatibleCalls): array {
        ++$compatibleCalls;
        $row = Gate::inspect($db, $prefix);
        if ($row === null || !$ready) throw new Failure(Failure::INCOMPATIBLE);
        return $row;
    };
    $migration = new Migration($pdo, 'eb_', m6sr_manifest(), $compatible);
    try {
        $result = $migration->apply();
    } catch (Failure $error) {
        return ['state'=>'rejected','code'=>$error->getMessage(),'write_attempted'=>$migration->writeAttempted];
    }
    return $result + ['write_attempted'=>$migration->writeAttempted];
}

try {
    $root = dirname(__DIR__, 3);
    require_once $root.'/help/migrations/marketplace-ms6-schema.php';

    // Positive control: absent table is created, then the full check runs.
    $pdo = new M6srPdo();
    $created = m6sr_apply($pdo, true, $calls);
    m6sr_expect($created['state'] === 'created' && $created['changed'] === true && $pdo->writes === ['ddl','insert'], 'ABSENT_CREATED');
    m6sr_expect($calls === 1, 'CREATED_RUNS_FULL_CHECK');
    $pdo->writes = [];
    $again = m6sr_apply($pdo, true, $calls);
    m6sr_expect($again['state'] === 'unchanged' && $again['changed'] === false && $pdo->writes === [], 'READY_RERUN_UNCHANGED');
    m6sr_expect($again['schema'] === $created['schema'], 'UNCHANGED_KEEPS_ROW');

    // Interrupted between CREATE TABLE and INSERT: an exact empty table is completed under the lock.
    $pdo = new M6srPdo();
    $pdo->table = true;
    $recovered = m6sr_apply($pdo, true, $calls);
    m6sr_expect($recovered['state'] === 'recovered', 'EMPTY_EXACT_TABLE_RECOVERED');
    m6sr_expect($recovered['changed'] === true && $pdo->writes === ['insert'], 'RECOVERY_ONLY_INSERTS');
    m6sr_expect($calls === 1 && $recovered['schema'] === Gate::inspect($pdo, 'eb_'), 'RECOVERY_RUNS_FULL_CHECK');
    $pdo->writes = [];
    m6sr_expect(m6sr_apply($pdo, true)['state'] === 'unchanged' && $pdo->writes === [], 'RECOVERED_RERUN_UNCHANGED');

    // An empty table whose structure differs is still refused without any write.
    $pdo = new M6srPdo();
    $pdo->table = true;
    $pdo->comment = 'someone-else';
    $foreign = m6sr_apply($pdo, true);
    m6sr_expect($foreign['state'] === 'rejected' && $foreign['code'] === Failure::INCOMPATIBLE, 'FOREIGN_EMPTY_TABLE_REFUSED');
    m6sr_expect($pdo->writes === [] && $foreign['write_attempted'] === false, 'FOREIGN_EMPTY_TABLE_UNTOUCHED');

    // Row committed but the startup gate still refuses (refund prerequisite missing): never "unchanged".
    $pdo = new M6srPdo();
    $first = m6sr_apply($pdo, false);
    m6sr_expect($first['state'] === 'rejected', 'FIRST_RUN_REPORTS_NOT_READY');
    $pdo->writes = [];
    $second = m6sr_apply($pdo, false, $calls);
    m6sr_expect($second['state'] === 'rejected' && $second['code'] === Failure::INCOMPATIBLE, 'RERUN_NOT_READY_REJECTED');
    m6sr_expect($calls === 1 && $pdo->writes === [] && $second['write_attempted'] === false, 'RERUN_NOT_READY_NO_WRITE');
    m6sr_expect(m6sr_apply($pdo, true)['state'] === 'unchanged', 'RERUN_AFTER_PREREQUISITE_UNCHANGED');

    // The read-only check keeps refusing an empty table; only apply recovers it.
    $pdo = new M6srPdo();
    $pdo->table = true;
    try { Gate::inspect($pdo, 'eb_'); $empty = 'ACCEPTED'; }
    catch (Failure $error) { $empty = $error->getMessage(); }
    m6sr_expect($empty === Failure::INCOMPATIBLE && $pdo->writes === [], 'STARTUP_GATE_REFUSES_EMPTY_TABLE');

    echo json_encode(['status'=>'PASS','assertions'=>$assertions,
        'mysql_ddl_lock_acceptance'=>'NOT RUN'], JSON_THROW_ON_ERROR)."\n";
} catch (Throwable $error) {
    echo json_encode(['status'=>'FAIL','diagnostic'=>['class'=>get_class($error),
        'file'=>basename($error->getFile()),'line'=>$error->getLine(),
        'assertion'=>$error instanceof M6srAssertion ? $error->getMessage() : null,
        'message'=>$error instanceof M6srAssertion ? null : $error->getMessage(),
        'warning'=>$GLOBALS['m6sr_warning'] ?? null]], JSON_THROW_ON_ERROR)."\n";
    exit(1);
}
