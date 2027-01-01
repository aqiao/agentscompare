# AgentsCompare 架构设计

| 项目 | 内容 |
|---|---|
| 文档状态 | Draft，供评审 |
| 版本 | v0.4 |
| 日期 | 2027-01-01 |
| 对应需求 | `control/requirements/requirements.md` v0.3 |
| 相关文档 | `control/metrics/metrics.md`、`control/research/orca-evaluation.md` |
| 架构范围 | 本地 MVP，兼顾后续团队化和自动路由 |

## 修订记录

| 版本 | 主要变更 |
|---|---|
| v0.1 | 初稿 |
| v0.2 | Kiro Adapter 改为基于 `kiro-cli` headless；评测器 P0 即使用 L2 隔离；沙箱移出平台工作区；新增干净 Agent 配置、顺序比较和路径审计；新增隐藏测试管理；新增 Usage、CostRecord、PriceBook、AccountSnapshot 实体和 Metering 组件；Run 状态机去掉 `verifying`；Adapter 结果拆成三个独立维度；报告改为静态 HTML/JSON；新增与 Orca 的关系和 ADR-010 至 ADR-013 |
| v0.3 | 明确不基于 Orca 实现（ADR-010）；新增 ComparisonRound 和 HumanIntervention 实体、分轮淘汰流程和预算检查；新增 ADR-014 至 ADR-016 |
| v0.4 | A-11 探查结论：Kimi 2.11.1 非交互参数和写文件权限、会话定位、Run 级用量主数据源及降级规则；修正受控 profile 与跨会话状态隔离措施 |

## 1. 架构目标

架构需要同时解决四个问题：

1. **可执行**：能通过统一方式驱动 Kiro、Kimi Code 及后续 Agent。
2. **不冲突**：多个 Agent 协同或评测时，不共享可写工作区。
3. **可比较**：同一 Task 的候选结果在相同基线和规则下独立验证。
4. **可追溯**：任何质量、成本和时延结论都能回到原始 Run、配置、diff 和证据。

第一阶段优先保证评测可信，不优先追求 Agent 数量、自动化程度或分布式规模。

## 2. 架构原则

### 2.1 控制面、执行面、评测面分离

- 控制面管理 Requirement、Task、Run 和策略；
- 执行面只负责在指定沙箱中运行 Agent；
- 评测面在独立环境中验证候选结果；
- 三者通过持久化状态和不可变产物交接。

### 2.2 Git 是交付载体，不是运行时数据库

Git 保存基线、分支、候选提交和合并关系。高频状态、事件、锁和日志保存在运行时存储中，避免每次状态变化都产生 Git 提交。

### 2.3 单写入者

同一个协同 Task 任一时刻只能有一个写入者。其他 Agent 通过候选 commit、patch、审查意见和测试结果协作。

### 2.4 逻辑隔离与安全隔离分开表述

不同目录和 worktree 只能提供逻辑隔离。相同 OS 用户下的 Agent 仍可能访问其他路径。

第一阶段按“非对抗”前提设计执行侧：Agent 不会刻意窃取答案，泄露主要来自目录遍历、向上查找指令文件和 Agent 自身的全局状态。执行侧使用 L1 隔离加防泄露措施（7.4 节、8.6 节）。评测侧持有隐藏测试并执行不可信的候选代码，第一阶段即使用 L2（独立容器或独立 OS 用户）。

### 2.5 质量门禁先于成本比较

不能通过构建、测试和安全要求的候选，不参与“最优性价比”胜出比较。

### 2.6 原始证据优先

保存原始输出和标准事件。平台摘要、模型审查和统计报告都是派生物，不能替代原始证据。

### 2.7 先模块化单体，后分布式

MVP 部署为一个本地控制进程和若干受控子进程。逻辑上保持模块边界，不提前引入微服务、远程消息队列和多节点调度。

## 3. 系统上下文

```text
                         ┌──────────────────────┐
                         │ 开发者 / 评测工程师   │
                         └───────────┬──────────┘
                                     │ CLI / 静态报告
                                     ▼
┌────────────────────────────────────────────────────────────────┐
│                       AgentsCompare 控制面                      │
│                                                                │
│  Project   Requirement/Task   Scheduler   Policy   Report      │
│  Service        Service        /Lease      Service  Service    │
└───────────────┬───────────────────────┬────────────────────────┘
                │                       │
                ▼                       ▼
┌───────────────────────────┐  ┌────────────────────────────────┐
│          执行面            │  │             评测面             │
│                           │  │                                │
│  Sandbox Manager          │  │  Clean Baseline + Candidate    │
│  Git Delivery Manager     │  │  Public / Hidden Test Runner   │
│  Kimi Adapter             │  │  Independent Review Adapter    │
│  Kiro Adapter             │  │  Result Aggregator             │
└─────────────┬─────────────┘  └───────────────┬────────────────┘
              │                                │
              ▼                                ▼
┌───────────────────────────┐  ┌────────────────────────────────┐
│ 被评测项目的独立 Git 仓库  │  │ 独立验证沙箱 / 测试环境         │
└───────────────────────────┘  └────────────────────────────────┘

运行时状态：SQLite + .runtime 文件产物
执行沙箱：平台工作区之外的缓存目录
评测器：独立容器或独立 OS 用户，持有隐藏测试
后续扩展：自动路由、团队服务、IM 通知与审批（优先复用 Orca 等工具）
```

## 4. 逻辑组件

| 组件 | 主要职责 | MVP 形态 |
|---|---|---|
| Project Service | 登记项目、识别 Git 根、读取默认分支和基线 | 本地模块 |
| Requirement/Task Service | 保存需求、Task DAG、版本和状态 | 本地模块 |
| Planner Service | 辅助拆任务、检查依赖和验收条件 | 先人工，后 Agent 辅助 |
| Run Service | 创建 Run、冻结配置、推进状态机 | 本地模块 |
| Scheduler / Lease Manager | 依赖检查、并发控制、租约和心跳；比较轮次的顺序执行、分轮淘汰、预算检查和时间窗口 | 本地单进程 |
| Sandbox Manager | 创建、隔离、回收沙箱和运行环境 | 本地子进程 |
| Git Delivery Manager | 分支、候选快照、patch、合并和集成队列 | 本地模块 |
| Agent Adapter SPI | 屏蔽 Kiro、Kimi 和后续 Agent 差异 | 进程内接口 |
| Event Collector | 保存原始输出、转换标准事件、记录用量 | 本地模块 |
| Evaluation Service | 干净环境验证、测试、审查和结果聚合 | 独立子进程 |
| Metering Service | 采集 Run 级用量、按价目表换算三个金额、订阅分摊、账户级对账 | 本地模块 |
| Hidden Test Store | 保存隐藏测试、参考解和校准结果，只对评测器可读 | 评测器专用用户或容器卷 |
| Metrics / Report Service | 按 `metrics.md` 计算指标、执行判定规则、生成静态 HTML/JSON 报告 | 本地模块 |
| Policy Service | 权限、预算、网络、路径和审批策略 | 本地模块 |
| Storage | 状态、事件、配置和不可变产物 | SQLite + 文件系统 |
| Router | 根据历史证据推荐配置 | P2，MVP 不实现 |
| IM Gateway | 通知、审批、报告和后续讨论 | P2，MVP 不实现 |

## 5. 部署与目录架构

### 5.1 当前目录

```text
~/Learning/ai-workspace/                 # 平台工作区，也是外层 Git 仓库 aqiao/agentscompare
├── .gitignore
├── pyproject.toml                       # 平台代码：Python 3.12+，uv 管理
├── src/agentscompare/                   # 平台源码
├── tests/                               # 平台测试和录制样本
├── scripts/                             # 样例项目生成、计划覆盖检查等脚本
├── control/                             # 受版本管理的文档和配置
│   ├── plans/                           # 分阶段开发计划和验收证据
│   ├── requirements/requirements.md
│   ├── architecture/architecture.md
│   ├── metrics/metrics.md               # 指标体系
│   ├── research/                        # 调研记录
│   ├── pricing/price-book-<日期>.yaml   # 版本化价目表
│   ├── agent-profiles/                  # 横向比较用的干净 Agent 配置
│   ├── policies/                        # 后续权限、预算和路由策略
│   └── prompts/                         # 后续版本化提示词模板
├── projects/
│   ├── .gitkeep
│   └── <project>/                       # 被评测项目的独立 Git 仓库
└── .runtime/                            # 本机运行状态，不纳入版本管理
    ├── state.db                         # SQLite 状态库
    ├── runs/<run-id>/
    │   ├── request.json
    │   ├── config.json
    │   ├── raw-events.jsonl
    │   ├── events.jsonl
    │   ├── usage.jsonl                  # Run 级原生用量
    │   ├── stdout.log
    │   ├── stderr.log
    │   ├── patch.diff
    │   ├── path-audit.json              # 越界路径审计结果
    │   └── result.json
    ├── evaluations/<evaluation-id>/
    │   ├── request.json
    │   ├── checks.jsonl
    │   ├── result.json
    │   └── logs/
    ├── reports/<report-id>/             # 静态 HTML 和 JSON 报告
    └── locks/                           # 本地租约和进程协调信息

~/Library/Caches/agentscompare/sandboxes/<随机 id>/  # 执行沙箱，位于平台工作区之外
<评测器私有目录>/                                    # 隐藏测试、参考解、校准结果；评测器专用用户持有，权限 700
```

隐藏测试的私有目录不放在 `ai-workspace` 内，也不放在实现 Agent 所用 OS 用户可读的位置。`.runtime/runs/` 中的候选产物在横向比较的下一个候选启动前，改为实现 Agent 不可读（8.6 节）。

### 5.2 仓库边界

- 外层仓库负责平台代码（`src/`、`tests/`、`scripts/`）、`control/`、`.gitignore` 和工作区说明。
- 平台开发进度在 GitHub Project `agentscompare` 中跟踪，规则见 `control/plans/phase-a.md` 第 4 节。
- `projects/<project>` 是独立 Git 仓库，其内容不应被外层仓库跟踪。
- `.runtime/` 不纳入任何 Git 仓库。
- 隐藏测试、参考答案和评测器私有配置不应放在实现 Agent 可访问的项目工作区中。
- 执行沙箱不嵌套在 `ai-workspace` 内。很多 Agent 会从当前目录向上查找 `AGENTS.md`、`.kiro/steering` 等文件，嵌套会让平台自身的指令和文档进入参评 Agent 的上下文。

### 5.3 运行时进程

MVP 推荐：

```text
agentscompare 控制进程
├── kimi -p / kimi acp 子进程
├── kiro-cli chat --no-interactive / kiro-cli acp 子进程
├── Git 子进程
├── Metering 定时对账（调用账户级用量接口）
└── Evaluation 容器或评测器专用用户下的测试进程
```

只有出现长时间任务、并发调度或远程 Worker 需求时，才拆出常驻 daemon。

## 6. 数据架构

### 6.1 存储分工

| 数据 | 存储位置 | 理由 |
|---|---|---|
| 需求、架构和策略文档 | `control/` + Git | 可评审、可版本化 |
| 被评测代码和候选提交 | `projects/<project>` 的 Git 仓库 | 保留工程交付语义 |
| Task、Run、Evaluation 当前状态 | SQLite | 事务、查询和状态恢复 |
| 原始日志和大体积产物 | `.runtime/` 文件系统 | 避免数据库膨胀 |
| 标准事件 | JSONL，必要时建立 SQLite 索引 | 可追加、可导出 |
| 用量和成本记录 | SQLite，原始用量同时保存为 `usage.jsonl` | 需要按维度汇总和对账 |
| 价目表 | `control/pricing/` + Git | 版本化、可评审 |
| 隐藏测试和参考解 | 评测器私有目录 | 实现 Agent 不可读 |
| 密钥和登录凭据 | Agent 自身安全存储或系统钥匙串 | 不写入任务规格和 Git |

### 6.2 核心实体

表结构见 `src/agentscompare/store/sql/`，通过版本化迁移创建。约定如下：

- Requirement 和 Task 按 `(id, version)` 保存历史版本，Task 通过 `requirement_version` 指向具体的 Requirement 版本。
- 金额字段使用十进制字符串（TEXT），避免浮点误差；NULL 表示不可得（unavailable），不表示 0。
- 被 Run 引用的证据表（Event、Artifact、Usage、CostRecord）不设级联删除。

#### Project

```text
id, name, repo_path, default_branch, base_commit, created_at
```

`repo_path` 是相对于工作区的路径，`base_commit` 是项目登记时仓库 HEAD 的 SHA。

#### Requirement

```text
id, project_id, version, title, spec_path, spec_hash,
acceptance_spec, status, created_at
```

#### Task

```text
id, version, requirement_id, requirement_version, title, goal, non_goals,
base_commit, depends_on, acceptance_spec, verification_spec,
interface_contract, task_class, size_class, comparison_grade,
budget_spec, status, created_at
```

`comparison_grade` 为真时，Task 必须有 `interface_contract` 和已校准的隐藏测试套件。

#### Run

```text
id, task_id, task_version, task_spec_hash, project_id, base_commit,
dependency_lock_hashes, agent_type, agent_version, adapter_version,
requested_model, resolved_model, mode,
prompt_template_hash, policy_hash, effective_config_hash, price_book_version,
config_sha256, agent_session_id, lifecycle_stage, comparison_group_id, run_order,
isolation_level, sandbox_path, branch_name,
parent_run_id, status, exit_reason,
delivery, native_status,
started_at, ended_at, created_at
```

`agent_session_id` 是 Agent 原生会话 ID，用于关联会话记录和供应商遥测。`comparison_group_id` 和 `run_order` 记录横向比较的轮次和执行次序。

P2 引入被动采集后，日常开发的会话以观察记录单独保存（`evidence_type = observational`），不写成 Run，不进入横向比较判定。

#### Event

```text
run_id, sequence, timestamp, event_type, payload,
raw_artifact_ref
```

`(run_id, sequence)` 必须唯一，保证事件可排序和幂等写入。

#### Artifact

```text
id, run_id, kind, path, sha256, size_bytes, created_at
```

`kind` 包括 `raw_log`、`patch`、`candidate_commit`、`test_report`、`review`、`prompt` 等。

#### Evaluation

```text
id, run_id, evaluator_version, environment_hash,
isolation_level, hidden_suite_version, hidden_suite_hash,
status, started_at, ended_at, summary
```

#### HiddenTestSuite

```text
id, task_id, version, hash, author_type,
calibration_status, calibrated_at, exposed, exposed_at
```

`calibration_status` 只有为 `passed` 时才能用于判定。`exposed` 为真的套件不再作为隐藏测试使用。

#### Usage

```text
id, run_id, sequence, channel, source,
unit, quantity, token_type, model,
raw_ref, parser_version, recorded_at
```

`channel` 取值 `stream`、`otel`、`session_file`、`balance_delta`、`estimated`；`unit` 取值 `token`、`credit`、`quota_pct` 等；`token_type` 取值 `input`、`output`、`cache_read` 等。账户级数据不写入 Usage。

#### CostRecord

```text
id, run_id, cost_object_type, cost_object_id,
lifecycle_stage, charge_type, provider, resource,
consumed_quantity, consumed_unit,
billed_cost, effective_cost, list_cost, currency,
price_book_version, billing_period, created_at
```

字段对齐 FOCUS 规范，定义见 `control/metrics/metrics.md` 第 4 节。订阅购买、闲置额度和非任务使用也作为 CostRecord 写入，`run_id` 为空。

#### PriceBook

```text
version, effective_from, items_ref, fx_rates, created_at
```

#### AccountSnapshot

```text
id, provider, account_ref, captured_at,
raw_ref, parsed_pools, billing_period
```

用于对账，不归属到 Run。

#### EvaluationCheck

```text
evaluation_id, check_id, check_type, required,
status, duration_ms, evidence_ref, message
```

#### Review

```text
id, run_id, reviewer_type, reviewer_config,
findings, created_at
```

#### HumanIntervention

```text
id, run_id, task_id, evaluation_id, kind, reason,
requested_at, responded_at, wait_ms,
effort_bucket, effort_minutes, effort_source, created_at
```

`kind` 包括 `review`、`failure_triage`、`approval`、`question` 等。`wait_ms` 由系统根据请求和响应事件计算；`effort_source` 取值 `self_reported`、`measured`、`estimated`，缺失时 `effort_minutes` 为空。

#### ComparisonRound

```text
id, task_set_id, trigger, configs, repeat_target,
strategy, elimination_rule, budget_limit, budget_used,
current_stage, status, created_at, ended_at
```

`strategy` 取值 `full`（所有配置跑满重复次数）或 `staged`（分轮淘汰）。`elimination_rule` 和 `budget_limit` 在轮次开始前写入，之后不可修改。Run 通过 `comparison_group_id` 关联到 ComparisonRound。

#### Integration

```text
id, requirement_id, base_commit, result_commit,
status, evaluation_id, created_at
```

### 6.3 状态机

Task 状态：

```text
draft → ready → running → verifying → review → done
                    ├→ failed
                    ├→ blocked
                    └→ cancelled
```

Run 状态：

```text
created → preparing → running → collecting
                                      ├→ succeeded
                                      ├→ failed
                                      ├→ timed_out
                                      └→ cancelled
```

Run 在产物回收后结束，验证完全由 Evaluation 承担。`Run.succeeded` 只表示 Agent 执行和产物回收完成，不表示质量通过。

Run 的结果分三个独立维度记录，借鉴 orcastrator 的返回格式：

| 维度 | 字段 | 取值 | 由谁给出 |
|---|---|---|---|
| 投递 | `delivery` | `not_sent`、`confirmed`、`unknown` | Adapter：Agent 是否收到任务 |
| 原生状态 | `native_status` | `completed`、`failed`、`interrupted`、`unknown` | Adapter：Agent 进程或协议状态 |
| 语义结果 | Evaluation 状态 | `pending`、`passed`、`failed`、`error` | 只由 Evaluation 给出 |

Adapter 不得根据 Agent 输出的文字推断任务是否完成正确。

Evaluation 状态：

```text
pending → running → passed
                 ├→ failed
                 └→ error
```

Task 只有同时满足以下条件才能进入 `done`：

- 必需质量门禁通过；
- 必要审查完成；
- 候选已合并；
- 必需的需求级集成验证通过，或明确标记为不适用。

## 7. Git 与工作区设计

### 7.1 Git Task 映射

“Git Task”是平台概念，不是 Git 原生对象：

```text
版本化 Task 规格
+ 一个或多个候选 Run 分支
+ 候选 commit / patch
+ 独立 Evaluation
+ 一个最终合并记录
```

推荐分支名：

```text
agent/<requirement-id>/<task-id>/<run-id>
```

最终候选合并提交或 PR 描述中写入：

```text
Task-ID: <task-id>
Run-ID: <run-id>
Evaluation-ID: <evaluation-id>
```

完整模型和提示词配置保存在 Run 记录中，不把长配置塞进提交信息。

### 7.2 基线管理

- 创建 Run 时冻结 `base_commit`，不能只记录分支名。
- 横向比较必须使用相同 `base_commit`。
- 有依赖的 Task 在依赖合并后，从新的主线基线创建 Run。
- 需求级报告同时保留各 Task 的原始基线和最终集成基线。

### 7.3 单写入者与 Git 控制

编排器负责：

- 创建和删除沙箱；
- 创建分支；
- 对允许范围内的变更生成候选快照；
- 计算 patch 和文件清单；
- 创建候选提交；
- 执行合并和集成队列。

Agent 默认只修改自己的沙箱，不负责 push、主分支合并和全局 Git 配置。

### 7.4 三种执行模式

| 模式 | 沙箱 | 适用场景 | 隔离说明 |
|---|---|---|---|
| 独立 Task 并行 | 同一项目的不同 worktree | 正常开发 | 逻辑隔离，适合可信协同 |
| 同 Task 串行协同 | 实现沙箱 + 独立只读审查环境 | 实现和审查 | 通过 commit/diff 交接 |
| 同 Task 横向比较 | 工作区外的独立 clone，干净 Agent 配置，顺序执行 | Kiro/Kimi 评测 | 不共享候选分支、对象引用和轨迹 |

独立 clone 只包含指定基线需要的内容，避免共享仓库暴露其他候选分支。相同 OS 用户下它仍不是安全边界，因此 Run 必须记录 `isolation_level`，并在 8.6 节的防泄露措施之外，依靠路径审计发现越界访问。

### 7.5 非 Git 资源隔离

每个 Run 还应分配：

- 独立临时目录；
- 动态测试端口；
- 独立数据库 schema 或测试实例；
- 独立测试报告和缓存命名空间；
- 明确的 CPU、内存、磁盘和执行时间预算。

固定端口或全局资源的测试应由调度器串行执行。

### 7.6 集成队列

```text
候选分支
  → 检查目标主线是否变化
  → rebase 或 merge 最新主线
  → 重跑 Task 必需测试
  → 合并
  → 需求级集成测试
  → 更新 Task / Requirement 状态
```

同一项目同一时刻只处理一个合并项，避免“分别通过、同时合并后失败”。

## 8. Agent Adapter SPI

### 8.1 接口

```text
capabilities() -> AgentCapabilities
prepare(run_spec, sandbox, policy, profile) -> PreparedRun
start(prepared_run) -> AgentProcess
stream_events(process) -> RawEventStream
cancel(process, reason) -> CancelResult
collect(prepared_run) -> CandidateResult
collect_usage(prepared_run) -> UsageRecords
account_snapshot() -> AccountSnapshot | Unsupported
```

`CandidateResult` 包含 `delivery`、`native_status`、`agent_session_id`、patch 引用和时间信息（墙钟、启动耗时），不包含质量判断。`collect_usage` 在进程结束后读取结构化事件、遥测或会话记录，返回带通道和单位的原生用量。`account_snapshot` 只供对账使用。

实现可以提供同步 `run()` 便捷方法，但内部仍应保留取消、超时和原始事件流。

### 8.2 能力声明

```text
supports_headless
supports_stream_events
supports_model_selection
supports_plan_mode
supports_session_resume
supports_usage_report
usage_units            # token、credit、quota_pct
usage_channels         # stream、otel、session_file
supports_cost_report
supports_account_snapshot
supports_read_only_mode
supports_permission_policy
supports_clean_profile
```

能力不支持时返回明确状态，由控制面决定降级、阻止或标记数据缺失。

### 8.3 Kimi Adapter

优先使用 Kimi Code 已支持的：

- 非交互 prompt；
- `stream-json` 输出；
- 模型参数；
- ACP 会话；
- 会话导出和恢复能力。

适配器负责保存 Kimi 原始输出，再转换为标准事件。本机探查版本为 `kimi 2.11.1`（A-11，2027-01-01）。非交互写文件使用 `-p` 默认的 auto 权限模式，常规写文件不需要额外权限参数；`-p` 与 `--yolo`、`--auto`、`--plan` 冲突，不能组合。自动批准不构成安全隔离，权限边界由受控 agent 工具集、配置 deny 规则和平台沙箱共同提供。

探查确认的非交互命令为：

```text
kimi -m <固定模型> -p <prompt> --output-format stream-json \
     --agent-file <受控agent文件> --skills-dir <受控技能目录>
```

会话 ID 从 stdout 末尾 `session.resume_hint` 的 `session_id` 字段获取。默认会话目录为 `<HOME>/.kimi-code/sessions/<workspaceId>/<sessionId>/`；目录名和 `state.json` 的 `id` 均与该会话 ID 一致，主 Agent 记录位于 `agents/main/wire.jsonl`。设置 `KIMI_CODE_HOME` 时，用该数据根替换 `<HOME>/.kimi-code`。

用量（Kimi 2.11.1）：

| 用途 | 来源 | 内容 |
|---|---|---|
| Run 级主数据源 | `session_file`：主 Agent `agents/main/wire.jsonl` 中的 `usage.record`；有子 Agent 时汇总所有相关 `agents/*/wire.jsonl` | 每次模型请求一条记录，含模型名及 `inputOther`、`output`、`inputCacheRead`、`inputCacheCreation` |
| Run 级文件内备用 | 同一 `wire.jsonl` 的 `context.append_loop_event` 内 `event.usage` | 与对应 `usage.record` 数值相同，只用于一致性检查和恢复，不与主数据源重复相加 |
| Run 级事件流 | `stream`：`stream-json` stdout | 本次成功写文件场景没有 `usage`；只作为事件、会话 ID 和完成状态来源，不能作为 token 备用来源 |
| 对账 | Kimi Code `GET /coding/v1/usages`（第三方文档记载，需核实）；开放平台 `GET /v1/users/me/balance`（仅按量 API key） | 额度窗口百分比；余额 |

标准字段映射为 `inputOther` → `input_tokens`（不含缓存分项）、`output` → `output_tokens`、`inputCacheRead` → `cache_read_tokens`、`inputCacheCreation` → `cache_creation_tokens`。需要总输入量时，按每条记录汇总 `inputOther + inputCacheRead + inputCacheCreation`。原始记录中缺失的缓存字段应保留缺失事实；汇总时若按 0 处理，必须明确这是汇总规则。会话格式按 Kimi 版本固定解析器并保存原始文件。

会话文件缺失或无法解析时，A-15 将该 Run 的 token 用量记为 `unavailable` 并记录原因，不从回复文本估算。专用账号、严格顺序执行时可另存 `balance_delta` 用于账户级对账，但它不替代 `session_file`，也不是已验证的独立 Run token 来源。Kimi Code 与 Kimi 会员共用额度，对账时日常网页使用会混入，评测建议使用专用账号。

### 8.4 Kiro Adapter

本机 `kiro-cli 3.10.3` 支持 headless 执行，Kiro 与 Kimi 一样自动接入：

```text
kiro-cli chat --v3 --no-interactive --output-format stream-json \
  --model <model> [--effort <level>] \
  --agent <受控 profile> --trust-tools=<工具列表> [--sandbox] <prompt>
kiro-cli acp
```

模式（default 或 spec）写在受控 profile 里，不用 `--mode` 传入。

约束：

- 每条命令显式写 `--v3` 或 `--v2`，避免默认 harness 随参数变化。
- 不使用 `--trust-all-tools`。用 `--trust-tools` 列出工具，或在 profile 的 `permissions` 中写允许规则。
- 指定 `--agent` 时 `--mode` 会被忽略，模式写进受控 profile。
- 横向比较禁止 `--model auto`（FR-AGENT-009）。
- `--sandbox` 是 Kiro 自带的命令沙箱，只记录、不作为平台隔离依据，因为各 Agent 的自带沙箱不对称。
- stream-json 以 `runError` 或中断记录结尾时，Run 的 `native_status` 分别记为 `failed` 或 `interrupted`。

用量：

| 用途 | 来源 | 内容 |
|---|---|---|
| Run 级（企业版） | OpenTelemetry 实时事件 `kiro.chat.message` | `kiro.credits.used`、`kiro.credits.overage`、`kiro.model.name`、`kiro.conversation.id`、`kiro.response.duration_ms`；投递尽力而为，需按 `kiro.message.id` 去重 |
| Run 级（通用） | `~/.kiro/sessions/<workspace-hash>/sess_*/messages.jsonl` 中的 `creditSplit` | `main`、`delegated`、`auxiliary` credits；非官方格式，解析器按 Kiro 版本管理 |
| 对账 | ACP `_kiro/account/getUsage` | 套餐、credit 池已用量和上限、重置日期；未在公开扩展列表中，可能变化 |

Kiro 只提供 credits，不提供 token 数。

Kiro IDE 半自动模式降为 P1，作为独立配置 `kiro-ide-manual`：平台准备沙箱和任务包，用户在 Kiro IDE 中执行，平台回收 diff。该配置的时延和人工介入不参与横向排名。不以 UI 自动化作为默认方案。

### 8.5 配置快照

每次 Run 冻结：

```text
Task 规格哈希
基线 SHA
Agent 二进制或应用版本
适配器版本
模型请求值和实际解析值
模式与权限策略
提示词模板及哈希
有效 Agent 配置哈希（profile、技能、MCP、steering、记忆和索引开关）
依赖锁文件和环境信息
预算、超时和重试策略
价目表版本
```

### 8.6 干净配置与防泄露

横向比较时，执行侧在 L1 隔离下采取以下措施：

1. **受控 profile。** 每个 Agent 使用 `control/agent-profiles/` 中的配置：Kiro 用 `--agent`；Kimi 每次 Run 使用新的 `KIMI_CODE_HOME` 隔离用户配置、技能、插件和 MCP，并显式传 `--agent-file` 和 `--skills-dir`。`--skills-dir` 替换自动发现的用户级和项目级技能目录；通用 `~/.agents` 仍位于真实 OS home，因此不能省略该参数。`--agent-file` 只选择主 Agent 及其 prompt/工具集，不是用户插件或 MCP 的全局清理开关；项目内 `.kimi-code/mcp.json` 通过干净基线审查和信任策略控制。已安装用户资源时的完全屏蔽仍需 A-12 用标记技能、插件和 MCP 做正向验证。
2. **隔离跨会话状态。** Kimi 2.11.1 探查未发现关闭所有会话持久化、长期记忆或代码索引的统一开关。每次 Run 使用全新 `KIMI_CODE_HOME`，启动新会话且不用 `-c`/`-S`，避免读取旧会话和用户级跨项目状态；权威会话记录仍会保存，产物回收后删除临时数据根。`KIMI_CODE_PERSISTENCE_MINIDB_READMODEL=0` 只关闭派生的 SQLite session read model，不关闭权威会话记录。Kiro V3 headless 默认开启 knowledge 和 code intelligence，需在设置中关闭其持久化。
3. **沙箱路径。** 放在平台工作区外，路径含随机部分；同一路径不复用，避免 Agent 按工作区路径关联到旧会话。
4. **顺序执行。** 同一比较组内的 Run 依次执行，重复试验时交替次序，`run_order` 写入 Run。前一个 Run 结束后，其沙箱移入评测器私有区域或改为实现 Agent 不可读，再启动下一个。
5. **路径审计。** Run 结束后扫描工具调用事件中的路径和命令，访问沙箱外路径的写入 `path-audit.json`，报告显示违规数。
6. **有效配置哈希。** 对上述配置求哈希写入 Run，配置不同的 Run 不进入同一比较组。

有对抗性需求或团队级评测时，再启用执行侧 L2（FR-RUN-008）。

## 9. 核心执行流程

### 9.1 单 Task 执行

```text
1. 校验 Task 状态、版本、依赖和预算
2. 固定 base_commit，创建 Run 和配置快照
3. 获取项目并发租约
4. 创建沙箱和独立运行环境
5. Adapter 准备并启动 Agent
6. 持续保存原始输出和标准事件
7. 超时、取消或正常结束后回收候选变更
8. 生成 patch、文件清单和候选提交
9. 采集 Run 级用量，生成 CostRecord，执行路径审计
10. 在评测器隔离环境的干净基线上应用候选 patch，执行公共测试、隐藏测试和安全检查
11. 聚合 Evaluation，必要时发起独立审查
12. 生成报告，等待人工接受或合并
13. 按保留策略清理沙箱，保留必要证据
```

即使 Agent 失败，也执行第 7、8 步，保留现场和部分成本数据。

### 9.2 横向比较

```text
                 固定 Task + base_commit + budget
                              │
                ┌─────────────┴─────────────┐
                ▼                           ▼
       Kiro Run / 独立沙箱           Kimi Run / 独立沙箱
                │                           │
          Candidate A                   Candidate B
                └─────────────┬─────────────┘
                              ▼
                   同一 Evaluation Service
                              │
                    质量、成本、时延对照报告
```

两次执行不能共享候选分支、未提交文件、测试输出或聊天历史。图中的两个 Run 按 8.6 节顺序执行，不同时运行。

正式比较以 ComparisonRound 为单位，在对比任务集上执行。分轮淘汰（`strategy = staged`）的流程：

```text
创建 ComparisonRound（任务集、配置、重复次数、淘汰规则、预算上限）
  → 第一轮：每个配置 × 每个 Task 执行 1 次，逐个 Evaluation
  → 按淘汰规则（metrics.md 10.2 节）标记淘汰配置
  → 第二轮：剩余配置补跑到重复次数
  → 按判定规则（metrics.md 10.1 节）生成报告
任意时刻：budget_used ≥ budget_limit → 不再启动新 Run，用已有数据出报告
```

调度器在启动每个 Run 前检查预算，并可按配置的时间窗口执行，优先使用订阅闲置额度。对比任务来自真实需求时，胜出候选进入 9.3 节的审查和合并流程。

### 9.3 串行协同

```text
实现 Run
  → Candidate Commit
  → 独立 Reviewer 读取 Task + diff
  → 结构化 Findings
  → 修复 Run（parent_run_id 指向原 Run）
  → 新 Candidate
  → 独立 Evaluation
  → 人工接受 / 合并
```

Reviewer 不直接修改候选分支。若审查 Agent 实际产生文件变化，这些变化不能进入候选交付。

## 10. 评测架构

### 10.1 验证流水线

整条流水线在评测器隔离环境中执行：默认是本机 Docker（colima）容器，评测器不需要任何 Agent 的登录状态；项目依赖 macOS 专有工具链时，改用评测器专用 OS 用户。

```text
Candidate Patch
  → patch 格式与大小检查
  → 干净基线应用检查
  → 用基线版本覆盖原有测试和验收测试文件
  → 受保护路径和密钥扫描
  → 构建 / lint / 类型检查
  → 原有测试
  → Task 验收测试
  → 外部隐藏测试
  → 安全与策略检查
  → 可选独立 Agent 审查
  → 人工审查
  → Evaluation 汇总
```

### 10.2 测试可信性

- 候选 patch 应用到干净基线，避免复用实现 Agent 的脏工作区。
- 隐藏测试在验证阶段注入，验证结束后不写回候选分支。
- 候选对测试文件的修改需要被记录，并按策略决定是否允许。
- 测试进程可能执行候选代码，因此不可信候选也必须在沙箱中验证。
- 记录测试环境哈希，包括 OS、运行时、依赖锁文件和关键工具版本。

### 10.3 隐藏测试管理

| 环节 | 规则 |
|---|---|
| 适用范围 | 只用于对比级 Task（`comparison_grade`），建议先固定 10 到 20 个可复用 Task；其他 Task 使用可见验收测试和受保护路径检查 |
| 前提 | Task 写明接口契约，隐藏测试只依赖契约 |
| 编写 | Task 作者编写，或由与所有参评配置都不同的 Agent 生成后人工审核；参评 Agent 不得参与 |
| 校准 | 在基线上失败、在参考解上通过、连续 3 次结果一致，`calibration_status` 才能为 `passed` |
| 存放 | 评测器私有目录或独立仓库，不在 `ai-workspace` 内；Evaluation 只记录套件版本和哈希 |
| 注入 | 验证时复制进评测环境，结束后不写回候选分支 |
| 反馈 | 向修复 Run 只反馈通过与失败数量和失败类别，不反馈源码和断言信息 |
| 轮换 | 套件细节一旦暴露给任何 Agent，标记 `exposed`，移入公开测试集，补充新套件并重新校准 |

### 10.4 检查状态

| 状态 | 含义 |
|---|---|
| `passed` | 检查通过 |
| `failed` | 候选行为不满足检查 |
| `error` | 评测基础设施或环境异常 |
| `timeout` | 超出时间预算 |
| `skipped` | 按明确规则未执行 |
| `flaky` | 重复结果不一致，需单独处理 |

`error` 和 `timeout` 不能直接算作候选质量失败，也不能静默算作通过。

### 10.5 质量与成本聚合

指标定义、公式和判定规则以 `control/metrics/metrics.md` 为准。Metrics / Report Service 负责：

- 质量指标：一次通过率、pass^k、隐藏测试通过率、审查问题密度、合并后返工率；
- 成本指标：每个被接受 Task 的期望成本（含失败 Run、重试、评测、基础设施），按标价金额或摊销后金额计算；
- 数据质量：成本数据完整率、对账覆盖率；
- 时延：执行时长和端到端时长的 P50/P95；
- 人工：介入次数和分钟数，是否换算成金额由报告参数决定。

成本数据完整率低于阈值时，成本结论显示 `unavailable` 和缺失原因。

### 10.6 报告原则

- 先显示质量门禁，再显示成本和时延；
- 不使用单一综合分掩盖失败测试；
- 同时展示原始次数和比例；
- 展示重复试验的分布，不只展示平均值；
- 按 Task 配对、按任务分层，给出置信区间；按 `metrics.md` 第 10 节的判定规则得出结论，否则输出 `inconclusive`；
- 每个结论可下钻到 Run、EvaluationCheck 和原始日志；
- 页眉显示指标版本、价目表版本、生成器版本和隔离等级。

报告形态：

- 单个自包含的静态 HTML 文件，diff 内嵌渲染，不依赖本地服务；
- 同内容的 JSON 文件，供脚本和后续工具读取；
- 渲染前完成脱敏；
- 报告中附 Agent 原生会话 ID，需要查看完整轨迹时用 Agent 自带工具打开，平台不自建轨迹查看器。

## 11. 事件与可观测性

### 11.1 标准事件 envelope

```json
{
  "run_id": "run_01...",
  "sequence": 42,
  "timestamp": "2026-12-16T16:00:00Z",
  "event_type": "tool.completed",
  "payload": {
    "tool": "shell",
    "status": "succeeded",
    "duration_ms": 830
  },
  "raw_artifact_ref": "runs/run_01.../raw-events.jsonl"
}
```

建议事件类型：

```text
run.created
run.preparing
run.started
agent.message
agent.tool_started
agent.tool_completed
agent.usage_reported
run.cancel_requested
run.timed_out
candidate.collected
evaluation.started
evaluation.check_completed
evaluation.completed
review.completed
run.finished
```

### 11.2 原始数据与派生数据

原始数据：

- stdout/stderr；
- Agent 原始 JSON 事件；
- 最终 patch；
- 测试原始输出；
- 审查原始结果。

派生数据：

- 标准事件；
- Token 和费用汇总；
- 质量状态；
- 对比报告；
- 路由特征和推荐结论。

派生逻辑必须记录版本，允许修复解析器后重新生成汇总。

### 11.3 用量与费用

```text
usage_source  = reported | estimated | unavailable
usage_channel = stream | otel | session_file | balance_delta | estimated
usage_unit    = token | credit | quota_pct | ...
cost_source   = reported | estimated | unavailable
```

同时保存原始字段、单位、币种和估算方法。不同模型的 Token 不直接相加或横向等价。

Metering Service 的处理流程：

```text
Run 结束
  → Adapter.collect_usage()  写入 Usage（原生单位）
  → 按价目表换算            写入 CostRecord（三个金额）
计费周期结束
  → Adapter.account_snapshot()  写入 AccountSnapshot
  → 写入订阅购买、闲置额度、非任务使用的 CostRecord
  → 校验对账等式，计算对账覆盖率
```

账户级数据只用于对账，不写入 Usage，也不归属到 Run。“Run 前后余额相减”只在专用账号、Run 顺序执行时作为第二数据源（`balance_delta`）。

## 12. 安全架构

### 12.1 信任边界

不可信输入包括：

- 被评测仓库中的代码、文档和提示词；
- Agent 生成的命令和文件；
- 第三方依赖与测试；
- 外部网页和工具返回内容。

这些内容不能直接改变控制面的策略、审批状态或合并决策。

### 12.2 默认权限

MVP 默认：

- 不自动 push；
- 不自动合并主分支；
- 不访问生产环境；
- 不读取与任务无关的密钥；
- 不允许修改全局 Git 配置；
- 不允许写入其他 Run 的目录；
- 高风险命令按策略审批或拒绝。

### 12.3 隔离等级

| 等级 | 实现 | 用途 |
|---|---|---|
| L0 | 独立目录，无强制访问控制 | 本地调试，不用于公平比较 |
| L1 | 独立 worktree/clone + 路径和命令策略 | 日常协同；配合 8.6 节措施用于非对抗前提下的横向比较 |
| L2 | 独立 OS 用户或容器，仅挂载指定沙箱 | 评测器和隐藏测试；对抗性横向评测的执行侧 |
| L3 | 一次性环境、网络白名单、严格资源配额 | 高风险或团队级不可信任务 |

报告必须展示实际使用的隔离等级，不能把 L1 描述成安全沙箱。

MVP 的选择：

| 对象 | 等级 | 说明 |
|---|---|---|
| 实现 Agent（日常协同） | L1 | 独立 worktree 加路径和命令策略 |
| 实现 Agent（横向比较） | L1 加 8.6 节措施 | 结论注明“非对抗前提下的公平性” |
| 评测器 | L2 | 独立容器或独立 OS 用户，持有隐藏测试 |

### 12.4 密钥与隐私

- 优先复用 Agent 官方登录状态，不托管明文密码。
- 日志展示和导出前执行密钥、Token、Cookie 等脱敏。
- 原始日志默认仅本机可读。
- 上传报告或接入 IM 前需要单独授权。
- 数据保留和删除策略按项目配置。
- 平台调用的第三方工具如默认发送遥测，在评测环境中关闭（例如 `DO_NOT_TRACK=1`）。Kiro 企业版遥测由组织管理员控制，平台只读取，不改变其配置。

## 13. 可靠性与恢复

### 13.1 租约与心跳

调度器为运行中的 Run 创建租约。控制进程重启后：

1. 读取未完成 Run；
2. 检查记录的进程是否仍存在；
3. 检查沙箱和最后事件时间；
4. 恢复监控、标记异常或请求人工处理；
5. 不盲目启动第二个写入者。

### 13.2 超时与取消

- 先请求 Agent 正常停止；
- 宽限期后终止进程组；
- 回收候选 diff 和日志；
- 将 Run 标记为 `timed_out` 或 `cancelled`；
- 不因为取消而删除必要证据。

### 13.3 幂等与一致性

- 状态变更使用 SQLite 事务；
- 事件使用 `(run_id, sequence)` 去重；
- 候选产物先写临时文件，再原子重命名；
- 合并操作记录目标基线和结果提交；
- 清理任务只处理超过保留期且无活跃租约的沙箱。

### 13.4 磁盘与保留

沙箱体积大且可重建，候选 patch、配置、事件和评测结果体积较小且价值高。二者采用不同保留策略：沙箱可快速清理，证据按策略长期保存。

## 14. 对外接口草案

以下是逻辑 CLI，命令名可在实现阶段调整：

```text
agentscompare project add <repo-path>
agentscompare requirement create <spec-file>
agentscompare task validate <task-id>
agentscompare task approve <task-id>

agentscompare run start \
  --task <task-id> \
  --agent kimi \
  --model <model> \
  --mode <mode>

agentscompare run watch <run-id>
agentscompare run cancel <run-id>
agentscompare run collect <run-id>

agentscompare compare start \
  --task-set <task-set-id> \
  --config <config-a> --config <config-b> \
  --repeat 3 --strategy staged --budget <金额>
agentscompare compare status <round-id>

agentscompare review accept|reject <run-id> --reason <text>   # 提示选择投入时间区间
agentscompare triage <run-id> --category <失败类别>           # 提示选择投入时间区间
agentscompare human start|stop --task <task-id>                # P1，显式计时

agentscompare eval run --run <run-id>
agentscompare hidden-test calibrate --task <task-id>

agentscompare usage collect --run <run-id>
agentscompare usage reconcile --period <yyyy-mm>
agentscompare pricebook validate <price-book-file>

agentscompare report build --task <task-id> --format html,json
agentscompare integrate --requirement <requirement-id>
```

所有写操作返回稳定 ID，并支持机器可读的 JSON 输出。

## 15. 后续扩展

### 15.1 自动路由

自动路由是 Evaluation 和 Report 之上的策略层，不改变执行与评测模型。

输入特征：

- Task 类型、风险和上下文规模；
- 项目技术栈；
- 历史质量、成本和时延；
- 当前预算和时延约束；
- Agent 能力与隔离要求。

输出：

- 推荐配置；
- 证据范围和样本量；
- 质量、成本和时延区间；
- 置信度或 `inconclusive`；
- 人工确认要求。

第一版路由应使用可解释规则，不直接上强化学习。

### 15.2 跨 Agent 编排

优先支持的编排原语：

- `implement`；
- `review`；
- `fix`；
- `verify`；
- `integrate`。

编排器传递结构化产物，不复制完整聊天历史。自由讨论不是默认质量机制。

### 15.3 IM 集成

优先顺序：

1. 任务完成、失败和预算通知；
2. 评测报告与证据链接；
3. 人工审批和取消；
4. 多 Agent 讨论。

优先使用企业微信、飞书、钉钉、Teams、Slack 的官方接口，避免个人微信等非官方自动化。

### 15.4 与 Orca 等多 Agent 工作台的关系

Orca（Stably AI，MIT）这类工具负责开发者日常同时使用多个 Agent，AgentsCompare 负责评测、指标和证据链。调研见 `control/research/orca-evaluation.md`。

- MVP 横向评测不经过 Orca，直接调用各 Agent 的 headless 接口。原因：Orca 无法按启动固定 Kiro、Kimi 的模型；编排 worker 会被注入额外提示词并自报完成；同仓库 worktree 不满足横向比较隔离；编排接口仍是实验功能。
- AgentsCompare 不自建图形工作台。需求 1 的日常接入和需求 6 的 IM 入口，优先复用 Orca 这类工具。
- P2 可选集成：被动读取 Agent 磁盘会话记录积累真实数据；通过 `orca worktree set` 把评测结论回写到工作区卡片；评估 Orca Bot 作为 IM 入口。

### 15.5 团队化

当单机能力稳定后，可将本地 SQLite 和文件存储替换为团队服务：

- 控制面服务和 Worker 分离；
- PostgreSQL 保存状态；
- 对象存储保存大体积产物；
- 队列只负责任务分发，不改变 Run/Evaluation 模型；
- 项目级权限、审计和保留策略。

## 16. 关键架构决策

| ADR | 决策 | 原因 |
|---|---|---|
| ADR-001 | 控制文档、被评测项目和运行状态分目录 | 避免污染、泄露和清理风险 |
| ADR-002 | Task 是平台对象，通过分支、提交和评测映射到 Git | Git 没有原生 Task 语义 |
| ADR-003 | 协同 Task 单写入者，横向比较使用独立基线沙箱 | 防止写冲突和候选泄露 |
| ADR-004 | Run 成功与质量通过是两个状态 | Agent 正常退出不代表任务完成正确 |
| ADR-005 | 评测器独立于实现 Agent | 降低自我确认和测试篡改风险 |
| ADR-006 | Kimi 和 Kiro 都通过 headless CLI 自动接入；Kiro IDE 半自动降为 P1 独立配置 | 已确认 `kiro-cli 3.10.3` 支持非交互执行、stream-json 和模型固定；半自动模式的时延和介入数据不可比（v0.2 修订，原决策为 Kiro 先半自动） |
| ADR-007 | 质量门禁先于成本比较 | 避免便宜但错误的候选胜出 |
| ADR-008 | MVP 使用模块化单体、SQLite 和文件系统 | 降低实现与运维复杂度 |
| ADR-009 | 自动路由和 IM 后置 | 先积累可信数据，再增加策略和入口 |
| ADR-010 | 不基于 Orca 实现：不 fork，也不用作执行层；AgentsCompare 作为独立工具，日常工作台和 IM 入口优先复用 Orca 等工具 | Orca 无法按 Run 固定 Kiro、Kimi 的模型，会改变提示词，隔离不足，编排接口仍是实验功能；fork 一个每天发版的大型 Electron 应用维护成本高，且核心能力仍需自建 |
| ADR-011 | 评测器 P0 即使用 L2；执行侧横向比较使用 L1 加防泄露措施 | 隐藏测试和不可信代码执行必须有 OS 级边界；Agent 依赖本机登录状态，容器化执行侧成本高，且第一阶段按非对抗前提设计 |
| ADR-012 | 用量按 Run 采集，成本记录带三个金额并对齐 FOCUS，按计费周期对账 | 订阅、按量、credits、额度百分比无法直接相加；账户级数据不能归属到 Run；对齐行业规范便于导入账单并被财务认可 |
| ADR-013 | 隐藏测试只用于对比级 Task | 每个 Task 都写隐藏测试会成为瓶颈；可见测试从基线覆盖加受保护路径检查已能防止篡改测试 |
| ADR-014 | 横向比较只在对比任务集上按轮次进行，支持分轮淘汰和预算上限 | 每个配置都要跑，成本为配置数 × Task 数 × 重复次数；把比较限定在固定任务集并淘汰明显更差的配置，使成本可预期 |
| ADR-015 | 人工投入时间以自报区间为主，等待时间自动测量 | 投入时间无法可靠自动测量；按编辑器活动推算不稳定且涉及隐私；区间自报负担小、粒度够用 |
| ADR-016 | SQLite 作为状态存储，DuckDB 只作为可选的只读分析工具 | 控制面以多进程小事务为主，SQLite WAL 适合；DuckDB 同时只允许一个读写进程，适合聚合分析，可只读挂载 SQLite 并直接查询 JSONL |

## 17. 需求到架构的映射

| 需求组 | 主要组件 | 验证方式 |
|---|---|---|
| FR-PROJ | Project Service、Git Delivery Manager | 多项目登记、基线固定、仓库边界检查 |
| FR-AGENT | Agent Adapter SPI、Kimi/Kiro Adapter | 能力降级、版本记录、异常退出 |
| FR-TASK | Requirement/Task Service、Planner Service | DAG 校验、状态流转、人工批准 |
| FR-RUN | Run Service、Scheduler、Sandbox Manager | 单写入者、超时取消、重启恢复 |
| FR-COLLAB | Git Delivery Manager、Review Adapter | 串行审查、修复链路和合并队列 |
| FR-OBS | Event Collector、Artifact Store | 原始日志完整、事件有序、用量来源明确 |
| FR-EVAL | Evaluation Service、Test Runner | 干净基线验证、隐藏测试和质量门禁 |
| FR-RPT | Metrics / Report Service | 可下钻、缺失数据可见、无虚假排名 |
| FR-SEC | Policy Service、隔离沙箱 | 越权写入、密钥泄露和自动推送测试 |
| FR-COST | Metering Service、PriceBook、CostRecord | 三个金额正确、订阅分摊加总等于套餐费、对账等式成立 |

## 18. 实施顺序

### 阶段 A：数据模型和单 Agent 闭环

细化计划见 `control/plans/phase-a.md`。

- 建立 SQLite 状态模型和文件产物布局，包括 Usage、CostRecord、PriceBook；
- 实现 Task 校验、Run 状态机和事件存储；
- 实现 Kimi 自动适配器和受控 profile；
- 打通候选 patch 回收和 Run 级用量采集；
- 实测 Kimi stream-json 是否带用量，确定主数据源。

### 阶段 B：独立评测与成本核算

- 评测器容器或专用 OS 用户；
- 干净基线验证、测试文件从基线覆盖；
- 公共测试、隐藏测试注入和校准；
- EvaluationCheck；
- 价目表、三个金额、订阅分摊和对账；
- HumanIntervention 记录：等待时间自动测量，审查和失败处理命令提示自报投入时间；
- 静态 HTML/JSON 报告；
- 超时、取消和清理。

### 阶段 C：Kiro 与横向比较

- Kiro headless 适配器、受控 profile 和 credits 解析；
- 实测 Kiro stream-json 是否带 credits、session ID 是否与遥测一致；
- 工作区外的独立比较沙箱、顺序执行和路径审计；
- 重复试验、配对比较和判定规则；
- 对比任务集、ComparisonRound、分轮淘汰和预算上限；
- 不确定结论提示。

### 阶段 D：协同与集成

- 独立审查和修复链路；
- 独立 Task 并行；
- 串行合并队列；
- 需求级集成评测。

### 阶段 E：策略和外部入口

- 可解释推荐；
- 人工确认后的自动路由；
- IM 通知、审批和报告。

## 19. 架构评审重点

v0.1 评审中已决议的问题：

| 问题 | 决议 |
|---|---|
| 第一阶段是否需要 OS/容器隔离 | 评测器需要（ADR-011）；执行侧横向比较使用 L1 加 8.6 节措施 |
| Kiro 半自动数据是否可比 | 不可比；改为 `kiro-cli` headless 自动接入（ADR-006） |
| 隐藏测试如何管理 | 见 10.3 节和 ADR-013 |
| CLI 加静态报告是否足够 | 足够，见 10.6 节 |

仍需评审的问题：

1. 候选代码执行时的网络、密钥和系统权限边界是否足够。
2. Task 粒度是否既能独立验收，又不会造成过多集成开销。
3. Kiro credits 依赖非官方会话文件格式时，Run 级成本数据的稳定性是否可接受。
4. 顺序执行横向比较会拉长评测时间，并可能受模型服务在不同时间段的波动影响，交替次序是否足以抵消。
5. `metrics.md` 第 14 节的参数默认值。

## 20. 架构结论

AgentsCompare 的核心不是 Agent 进程管理器，而是一条可信的软件交付证据链：

```text
固定需求和基线
  → 隔离执行
  → 候选 Git 产物
  → 独立质量验证
  → 成本与时延归集
  → 可追溯报告
  → 后续推荐或编排
```

这个架构允许第一阶段用很小的实现覆盖 Kimi、Kiro、真实项目和 Git Task，同时不阻碍后续增加更强隔离、更多 Agent、自动路由和团队能力。
