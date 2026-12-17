-- 阶段 A 的表结构，对应 control/architecture/architecture.md 6.2 节中阶段 A 范围内的实体。
-- 约定：
--   * 时间为 UTC 的 ISO 8601 字符串。
--   * 金额为十进制字符串（TEXT），NULL 表示不可得（unavailable），不表示 0。
--   * JSON 字段由应用层写入前校验，这里再用 json_valid 兜底。
--   * 被 Run 引用的证据表不设级联删除，删除 Run 前必须先显式处理证据。

CREATE TABLE project (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repo_path TEXT NOT NULL UNIQUE,
    default_branch TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE requirement (
    id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    project_id TEXT NOT NULL REFERENCES project (id),
    title TEXT NOT NULL,
    spec_path TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    acceptance_spec TEXT NOT NULL CHECK (json_valid(acceptance_spec)),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (id, version)
);

CREATE INDEX requirement_project ON requirement (project_id);

CREATE TABLE task (
    id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    requirement_id TEXT NOT NULL,
    requirement_version INTEGER NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    non_goals TEXT NOT NULL CHECK (json_valid(non_goals)),
    base_commit TEXT NOT NULL,
    depends_on TEXT NOT NULL CHECK (json_valid(depends_on)),
    acceptance_spec TEXT NOT NULL CHECK (json_valid(acceptance_spec)),
    verification_spec TEXT NOT NULL CHECK (json_valid(verification_spec)),
    interface_contract TEXT CHECK (interface_contract IS NULL OR json_valid(interface_contract)),
    task_class TEXT NOT NULL,
    size_class TEXT NOT NULL,
    comparison_grade INTEGER NOT NULL DEFAULT 0 CHECK (comparison_grade IN (0, 1)),
    budget_spec TEXT NOT NULL CHECK (json_valid(budget_spec)),
    status TEXT NOT NULL CHECK (status IN (
        'draft', 'ready', 'running', 'verifying', 'review',
        'done', 'failed', 'blocked', 'cancelled'
    )),
    created_at TEXT NOT NULL,
    PRIMARY KEY (id, version),
    -- 对比级 Task 必须写明接口契约（FR-TASK-002）。
    CHECK (comparison_grade = 0 OR interface_contract IS NOT NULL),
    FOREIGN KEY (requirement_id, requirement_version) REFERENCES requirement (id, version)
);

CREATE INDEX task_requirement ON task (requirement_id, requirement_version);

CREATE TABLE price_book (
    version TEXT PRIMARY KEY,
    effective_from TEXT NOT NULL,
    items_ref TEXT NOT NULL,
    fx_rates TEXT NOT NULL CHECK (json_valid(fx_rates)),
    created_at TEXT NOT NULL
);

CREATE TABLE run (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    project_id TEXT NOT NULL REFERENCES project (id),
    base_commit TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    agent_version TEXT,
    adapter_version TEXT,
    requested_model TEXT,
    resolved_model TEXT,
    mode TEXT,
    prompt_template_hash TEXT,
    policy_hash TEXT,
    effective_config_hash TEXT,
    agent_session_id TEXT,
    lifecycle_stage TEXT NOT NULL CHECK (lifecycle_stage IN (
        'planning', 'implementation', 'review_fix', 'evaluation', 'integration', 'runtime'
    )),
    comparison_group_id TEXT,
    run_order INTEGER,
    isolation_level TEXT NOT NULL CHECK (isolation_level IN ('L0', 'L1', 'L2', 'L3')),
    sandbox_path TEXT,
    branch_name TEXT,
    parent_run_id TEXT REFERENCES run (id),
    status TEXT NOT NULL CHECK (status IN (
        'created', 'preparing', 'running', 'collecting',
        'succeeded', 'failed', 'timed_out', 'cancelled'
    )),
    exit_reason TEXT,
    delivery TEXT CHECK (delivery IS NULL OR delivery IN ('not_sent', 'confirmed', 'unknown')),
    native_status TEXT CHECK (native_status IS NULL OR native_status IN (
        'completed', 'failed', 'interrupted', 'unknown'
    )),
    started_at TEXT,
    ended_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id, task_version) REFERENCES task (id, version)
);

CREATE INDEX run_task ON run (task_id, task_version);
CREATE INDEX run_project ON run (project_id);

CREATE TABLE event (
    run_id TEXT NOT NULL REFERENCES run (id),
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    raw_artifact_ref TEXT,
    PRIMARY KEY (run_id, sequence)
);

CREATE TABLE artifact (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES run (id),
    kind TEXT NOT NULL,
    -- 相对于运行时目录的路径
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL
);

CREATE INDEX artifact_run ON artifact (run_id);

CREATE TABLE usage (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES run (id),
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    channel TEXT NOT NULL CHECK (channel IN (
        'stream', 'otel', 'session_file', 'balance_delta', 'estimated'
    )),
    source TEXT NOT NULL CHECK (source IN ('reported', 'estimated', 'unavailable')),
    unit TEXT NOT NULL,
    quantity REAL,
    token_type TEXT,
    model TEXT,
    raw_ref TEXT,
    parser_version TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX usage_run ON usage (run_id);

CREATE TABLE cost_record (
    id TEXT PRIMARY KEY,
    -- 订阅购买、闲置额度、非任务使用没有 run_id
    run_id TEXT REFERENCES run (id),
    cost_object_type TEXT NOT NULL CHECK (cost_object_type IN (
        'project', 'requirement', 'task', 'run', 'application', 'non_task', 'idle'
    )),
    cost_object_id TEXT,
    lifecycle_stage TEXT NOT NULL CHECK (lifecycle_stage IN (
        'planning', 'implementation', 'review_fix', 'evaluation', 'integration', 'runtime'
    )),
    charge_type TEXT NOT NULL CHECK (charge_type IN (
        'subscription', 'usage', 'overage', 'infrastructure', 'human'
    )),
    provider TEXT NOT NULL,
    resource TEXT NOT NULL,
    consumed_quantity REAL,
    consumed_unit TEXT,
    billed_cost TEXT,
    effective_cost TEXT,
    list_cost TEXT,
    currency TEXT,
    price_book_version TEXT REFERENCES price_book (version),
    billing_period TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX cost_record_run ON cost_record (run_id);
CREATE INDEX cost_record_period ON cost_record (billing_period);
