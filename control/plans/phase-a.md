# AgentsCompare 阶段 A 开发计划

| 项目 | 内容 |
|---|---|
| 文档状态 | Draft，供评审 |
| 版本 | v0.1 |
| 日期 | 2026-12-16 |
| 范围 | `control/architecture/architecture.md` 第 18 节阶段 A：数据模型和单 Agent 闭环 |
| 对应里程碑 | `control/requirements/requirements.md` 第 11 节 M1 |

## 1. 阶段目标

用 Kimi 自动完成一个 Task，平台能固定基线、在工作区外的独立沙箱中执行、回收候选 patch、保存原始和标准事件、采集 Run 级用量并生成成本记录，全过程可从 SQLite 和文件产物追溯。

阶段 A 不运行测试、不做质量判定，这些属于阶段 B 的评测器。

## 2. 范围

### 2.1 包含

- 工程骨架、SQLite 存储和迁移、文件产物存储；
- 项目登记、Requirement 和 Task 规格与校验、Run 状态机、事件存储；
- 沙箱管理、Agent Adapter 接口、进程控制；
- Kimi 用量探查、Kimi 受控 profile、Kimi Adapter；
- 候选回收、用量采集、价目表、成本记录（标价金额）、脱敏；
- 端到端闭环和重启恢复。

### 2.2 不包含

| 内容 | 所属阶段 |
|---|---|
| 评测器隔离、测试执行、隐藏测试、质量门禁 | B |
| 订阅分摊的摊销后金额、账户级对账、HumanIntervention | B |
| 静态 HTML/JSON 报告 | B |
| Kiro Adapter、横向比较、ComparisonRound、分轮淘汰、路径审计 | C |
| 审查、修复、集成队列 | D |

## 3. 前置决策

开工前需要确认：

| ID | 决策 | 建议 | 状态 |
|---|---|---|---|
| D-01 | 平台实现语言和工具链 | Python 3.12+（本机为 3.14.3），uv 管理依赖，pytest 测试，ruff 检查，标准库 `sqlite3`，CLI 用 Typer。理由：统计计算（自助法重抽样）和后续 DuckDB 分析在 Python 生态最方便；Agent 都是外部 CLI，语言不影响接入 | 已确认 |
| D-02 | 平台代码位置 | 放在外层仓库根目录：`pyproject.toml`、`src/agentscompare/`、`tests/`、`scripts/`。`projects/` 只放被评测项目 | 已确认 |
| D-03 | Requirement 和 Task 规格文件格式 | YAML，每个 Requirement 一个文件，Task 内嵌或同目录 | 已确认 |
| D-04 | Kimi 非交互模式下的写文件权限参数 | 不传 `--yolo` 或 `--auto`；使用 `kimi -m <固定模型> -p <prompt> --output-format stream-json --agent-file <受控agent文件> --skills-dir <受控技能目录>`。`-p` 默认 auto 并自动批准常规文件操作，权限边界由受控 agent 工具集、配置 deny 规则和平台沙箱共同提供 | 已确认（A-11） |
| P-01 | 现有文档先提交到 `main` | 所有细化项分支从包含这些文档的 `main` 创建 | 已完成（`829edca`） |
| P-02 | 关联 GitHub Project `agentscompare` | 每个细化项一个 Issue，加入该 Project（4.4 节） | 已完成：Issue #1 至 #18，Milestone `Phase A` |

## 4. 跟踪方式

### 4.1 分支只作为工作单元，不作为跟踪记录

每个细化项对应一个独立分支是合适的，但只用分支跟踪“是否被覆盖”不够：

- 分支合并后通常会删除，之后无法再从分支看出覆盖情况；
- 分支存在不代表需求已实现，也不代表验收通过；
- 一个细化项可能要多次修复，一个分支也可能顺带改到别的细化项；
- 分支表达不了“哪条需求由哪个细化项覆盖”。

因此采用四层跟踪：

| 层 | 记录什么 | 位置 |
|---|---|---|
| 计划 | 细化项定义、覆盖的需求、验收检查 | 本文件第 5、7 节 |
| 进度 | 每个细化项的状态和负责人 | GitHub Project `agentscompare`，每个细化项一个 Issue（4.4 节）；状态以 Project 为准，本文件不重复维护 |
| 代码 | 每个验收检查至少对应一个自动化测试或一份检查记录 | 测试用 `@pytest.mark.plan("A-08-AC1")` 标注；无法自动化的检查记录在 `control/plans/evidence/` |
| Git | 细化项的实现过程和合并证据 | 每个细化项一个分支和一个 PR，合并提交带 `Plan-Item` trailer |

AgentsCompare 自己的 Task 就是映射到 Git 分支的，这里用同样的方法管理平台本身的开发。

### 4.2 Git 约定

- 分支名：`plan/<细化项 ID>-<简称>`，例如 `plan/A-08-sandbox`。
- 分支从最新的 `main` 创建；依赖的细化项必须先合并。确需并行时，可以从依赖分支创建，依赖合并后 rebase 到 `main`。
- 每个提交信息末尾写 `Plan-Item: A-08`。
- 每个分支开一个 PR，标题为 `[A-08] 沙箱管理`，正文包含：

  ```text
  Closes #<Issue 编号>

  Plan-Item: A-08
  Acceptance: A-08-AC1, A-08-AC2, A-08-AC3, A-08-AC4
  ```

- PR 用“Create a merge commit”方式合并（等同 `--no-ff`）。仓库设置中把合并提交信息设为“PR 标题和正文”，使 `Plan-Item` 和 `Acceptance` 进入 `main` 的合并提交。
- 合并后 Issue 自动关闭，Project 中状态变为 Done。分支可以删除，覆盖记录保留在本文件、Issue 和合并提交里。
- 单个细化项超过 3 天工作量时拆分，避免长期分支。

### 4.3 覆盖检查脚本

A-00 提供 `scripts/plan_coverage.py`，检查：

1. 第 5 节每个验收检查 ID 至少有一个带对应标记的测试，或在 `control/plans/evidence/` 有记录；
2. 带标记的测试全部通过；
3. 已关闭的细化项 Issue，在 `main` 上能找到带对应 `Plan-Item` trailer 的合并提交；反过来，带 `Plan-Item` 的合并提交对应的 Issue 已关闭；
4. 第 7 节中阶段 A 范围内的每条需求至少被一个细化项覆盖。

第 3 项通过 `gh` 读取 Issue 状态；没有网络时跳过并提示。阶段 A 结束时，这个脚本无错误输出是退出条件之一。

### 4.4 GitHub Issue 与 Project

- 仓库：`aqiao/agentscompare`；Project：`agentscompare`（https://github.com/users/aqiao/projects/2）。
- 每个细化项一个 Issue，标题为 `[A-08] 沙箱管理`。正文包含内容、覆盖的需求、依赖，以及验收检查的勾选列表（每项一个 `- [ ] A-08-AC1 ...`），便于在 Project 中看到进度。
- 阶段用仓库 Milestone 表示：阶段 A 的 Issue 都属于 Milestone `Phase A`。
- Project 字段：使用已有的 Status（Todo、In progress、Done）和 Size（取 S、M、L）；新增文本字段 Plan-Item。PR 已开但未合并的状态通过 Project 的 Linked pull requests 字段查看，不单独设 In Review。
- 标签：A-11 加 `spike`。
- 依赖写在 Issue 正文中（“依赖：#编号”），同时尽量设置 GitHub 原生的 blocked by 关系。
- Issue 由 `scripts/sync_plan_issues.py` 从本文件第 5 节生成和更新，避免手工抄写出错。重新同步时保留 Issue 中已勾选的验收检查。修改验收检查请改本文件后重新同步，不要直接编辑 Issue 正文。

## 5. 细化项

规模：S 不超过半天，M 为 1 到 2 天，L 为 3 天。

### A-00 工程骨架

- **内容**：按 D-01、D-02 建立 Python 包和 `agentscompare` 命令；统一的 `--json` 输出格式（成功和失败都输出一个 JSON 对象，失败时退出码非 0）；路径解析模块（工作区根、`.runtime/`、工作区外的沙箱根目录，均可通过环境变量覆盖）；pytest、ruff 配置；`scripts/plan_coverage.py` 初版。
- **覆盖**：NFR-PORT-001、NFR-DATA-001
- **依赖**：P-01、D-01、D-02
- **规模**：M
- **分支**：`plan/A-00-skeleton`
- **验收**：
  - A-00-AC1：`uv run agentscompare --version --json` 输出版本号 JSON。
  - A-00-AC2：路径模块返回的沙箱根目录不在工作区目录树内；指向工作区内时报错。
  - A-00-AC3：`uv run pytest` 和 `uv run ruff check` 通过。
  - A-00-AC4：`scripts/plan_coverage.py` 能解析本文件并列出全部验收检查 ID。

### A-01 SQLite 存储与迁移

- **内容**：建立阶段 A 所需的表：Project、Requirement、Task、Run、Event、Artifact、Usage、CostRecord、PriceBook。版本化迁移脚本，`schema_version` 表；开启 WAL 和外键；统一的事务封装；`(run_id, sequence)` 唯一约束。其他实体的表在所属阶段再加。
- **覆盖**：架构 6.1、6.2 节；NFR-RELI-001（部分）
- **依赖**：A-00
- **规模**：M
- **分支**：`plan/A-01-sqlite`
- **验收**：
  - A-01-AC1：空库执行迁移后表结构与架构 6.2 节字段一致（测试对字段清单做断言）。
  - A-01-AC2：重复执行迁移幂等，`schema_version` 不变。
  - A-01-AC3：一个进程写事务进行中，另一个进程可以读到上一个已提交的状态。
  - A-01-AC4：同一 `(run_id, sequence)` 插入第二次不报错也不产生重复行。

### A-02 文件产物存储

- **内容**：`.runtime/runs/<run-id>/` 目录布局；先写临时文件再原子重命名；写入后计算 sha256 并登记 Artifact；产物文件权限 600，目录 700。
- **覆盖**：架构 5.1、13.3 节；FR-OBS-001（部分）
- **依赖**：A-01
- **规模**：S
- **分支**：`plan/A-02-artifacts`
- **验收**：
  - A-02-AC1：写入过程中被中断，不留下内容不完整的目标文件。
  - A-02-AC2：Artifact 记录的 sha256 和大小与文件一致。
  - A-02-AC3：产物文件权限为 600。

### A-03 项目登记

- **内容**：`agentscompare project add <path>`：校验路径在 `projects/` 下且是独立 Git 仓库，记录项目 ID、默认分支、当前基线 SHA；`.gitignore` 增加 `projects/*/` 和 `!projects/.gitkeep`，使被评测项目不进入外层仓库。
- **覆盖**：FR-PROJ-001、FR-PROJ-003
- **依赖**：A-01
- **规模**：S
- **分支**：`plan/A-03-project`
- **验收**：
  - A-03-AC1：非 Git 目录、`projects/` 以外的目录登记失败，错误信息说明原因。
  - A-03-AC2：登记成功后记录的基线 SHA 等于该仓库 `HEAD`。
  - A-03-AC3：登记后外层仓库 `git status` 不显示被评测项目的文件。

### A-04 样例被评测项目

- **内容**：在 `tests/fixtures/sample-project/` 放一个小型 Python 项目源码和测试；`scripts/make_sample_project.py` 把它生成为 `projects/sample-duration/` 下的独立 Git 仓库。配套一个 Requirement，拆成 3 个带依赖的 Task，例如：实现 `parse_duration`、增加错误处理、增加 CLI 入口。Task 规格包含任务类型、规模和接口契约。
- **覆盖**：MVP 验收第 1、2 条的测试数据
- **依赖**：A-00
- **规模**：S
- **分支**：`plan/A-04-sample-project`
- **验收**：
  - A-04-AC1：脚本可重复执行，每次生成的仓库 `HEAD` 内容一致。
  - A-04-AC2：样例 Requirement 和 3 个 Task 通过 A-05 的校验（A-05 合并后补测）。

### A-05 Requirement 与 Task 规格和校验

- **内容**：按 D-03 定义规格格式和 JSON Schema；必填字段按 FR-TASK-001、FR-TASK-002（含 `task_class`、`size_class`，`comparison_grade` 为真时必须有 `interface_contract`）；依赖校验（缺失、成环）；规格哈希和版本，规格变化生成新版本；Task 状态机；`requirement create`、`task validate`、`task approve` 命令，`draft → ready` 只能由 `task approve` 触发。
- **覆盖**：FR-TASK-001、FR-TASK-002、FR-TASK-003、FR-TASK-004、FR-TASK-005
- **依赖**：A-01
- **规模**：M
- **分支**：`plan/A-05-task-spec`
- **验收**：
  - A-05-AC1：缺少必填字段、依赖成环、依赖不存在时校验失败，并指出具体字段或环路。
  - A-05-AC2：未经 `task approve` 的 Task 不能进入 `ready`，也不能创建 Run。
  - A-05-AC3：修改规格内容后 Task 版本加 1，旧版本仍可查询。
  - A-05-AC4：依赖未完成的 Task 不能调度。

### A-06 Run 服务与状态机

- **内容**：创建 Run 前校验基线提交存在；创建 Run 时冻结配置快照（Task 版本、基线 SHA、被评测项目依赖锁文件的哈希、Agent 和适配器版本、模型请求值、模式、提示词模板哈希、策略哈希、有效配置哈希、价目表版本），写入 `config.json` 和 Run 表；Run 状态机 `created → preparing → running → collecting → succeeded | failed | timed_out | cancelled`；非法流转被拒绝；重试创建新 Run 并记录 `parent_run_id`；`delivery`、`native_status` 字段。
- **覆盖**：FR-PROJ-002、FR-RUN-001、FR-RUN-007、FR-AGENT-004、NFR-REPRO-001
- **依赖**：A-02、A-05
- **规模**：M
- **分支**：`plan/A-06-run`
- **验收**：
  - A-06-AC1：Run 的配置快照创建后不可修改，修改尝试报错。
  - A-06-AC2：每个非法状态流转都被拒绝（测试枚举全部状态对）。
  - A-06-AC3：重试生成新 Run ID，`parent_run_id` 指向原 Run，原 Run 记录不变。

### A-07 事件存储

- **内容**：原始输出逐行写入 `raw-events.jsonl`；转换后的标准事件写入 `events.jsonl` 并在 SQLite 建索引；标准事件 envelope 按架构 11.1 节；转换器记录版本；支持从原始事件重新生成标准事件。
- **覆盖**：FR-OBS-001、FR-OBS-002、架构 11.2 节
- **依赖**：A-01、A-02
- **规模**：M
- **分支**：`plan/A-07-events`
- **验收**：
  - A-07-AC1：标准事件按 `sequence` 有序，重复写入幂等。
  - A-07-AC2：删除 `events.jsonl` 后从 `raw-events.jsonl` 重新生成，结果与原文件一致。
  - A-07-AC3：原始输出中无法解析的行原样保留在原始文件中，并生成一条解析失败事件。

### A-08 沙箱管理

- **内容**：在工作区外的沙箱根目录下创建 `<随机 id>/` 沙箱；从被评测项目创建只包含基线提交历史的独立 clone，不含其他分支和标签；每个 Run 独立的临时目录，并通过 `TMPDIR` 等环境变量传给 Agent；删除沙箱前校验路径在沙箱根目录内；识别没有活跃 Run 的孤儿沙箱。
- **覆盖**：FR-RUN-004、FR-RUN-005（临时目录部分）、FR-RUN-009、FR-SEC-004
- **依赖**：A-03
- **规模**：M
- **分支**：`plan/A-08-sandbox`
- **验收**：
  - A-08-AC1：沙箱路径不在工作区目录树内，且两次创建的路径不同。
  - A-08-AC2：沙箱内 `git branch -a`、`git tag`、`git log --all` 只显示基线及其祖先提交。
  - A-08-AC3：清理函数拒绝删除沙箱根目录以外的路径（包括符号链接指向的路径）。
  - A-08-AC4：在沙箱中修改文件后，被评测项目主工作区 `git status` 不变。

### A-09 Agent Adapter 接口

- **内容**：按架构 8.1、8.2 节定义接口和能力声明；能力不支持时返回明确的 `Unsupported` 结果；实现一个脚本化的 Fake Adapter，可按场景修改文件、输出事件、正常退出、出错、超时，用于不消耗额度的测试；接口契约测试套件，后续每个 Adapter 都要通过。
- **覆盖**：FR-AGENT-001、FR-AGENT-005、FR-AGENT-006
- **依赖**：A-06、A-07
- **规模**：M
- **分支**：`plan/A-09-adapter-spi`
- **验收**：
  - A-09-AC1：Fake Adapter 通过接口契约测试套件。
  - A-09-AC2：查询不支持的能力（例如费用上报）返回 `Unsupported` 及原因，不返回空值或 0。
  - A-09-AC3：Adapter 返回结果中没有质量判断字段（契约测试断言）。

### A-10 进程控制与恢复

- **内容**：Agent 以独立进程组启动；超时和取消先请求正常停止，宽限期后终止整个进程组；任何结束方式都执行候选回收；Run 租约和心跳；控制进程重启后识别未结束的 Run：进程仍在则恢复监控，进程不在则标记异常，不启动第二个写入者。
- **覆盖**：FR-RUN-006、NFR-RELI-001、NFR-RELI-002、架构 13.1、13.2 节
- **依赖**：A-09
- **规模**：M
- **分支**：`plan/A-10-process`
- **验收**：
  - A-10-AC1：Fake Adapter 超时场景下 Run 状态为 `timed_out`，日志和已修改文件被回收。
  - A-10-AC2：取消后不残留 Agent 子进程（检查进程组）。
  - A-10-AC3：Run 进行中杀掉控制进程再重启，该 Run 被识别并按规则处理，没有重复启动。

### A-11 Kimi 用量和行为探查

- **内容**：在样例项目上用 `kimi -p --output-format stream-json` 执行一个小任务，确认：stream-json 是否带 `usage`；会话 ID 如何获取；会话记录文件位置及与会话 ID 的对应关系；非交互模式下写文件需要的权限参数；`--agent-file`、`--skills-dir` 能否屏蔽用户级技能、插件和 MCP；如何关闭记忆或索引类功能。结论写入 `control/research/kimi-probe.md`；脱敏后的输出样本保存为解析器测试数据。会消耗少量 Kimi 额度，执行前需要确认。
- **覆盖**：架构 8.3 节待核实项；决定 D-04
- **依赖**：A-04
- **规模**：S
- **分支**：`plan/A-11-kimi-probe`
- **验收**：
  - A-11-AC1：探查记录写明 Kimi 版本、执行的命令、每个问题的结论和依据。
  - A-11-AC2：确定 Run 级用量主数据源，并写入架构 8.3 节。
  - A-11-AC3：脱敏样本存入 `tests/fixtures/kimi/`，不含账号标识和密钥。

### A-12 Kimi 受控 profile

- **内容**：根据 A-11 结论，在 `control/agent-profiles/kimi/` 建立受控 Agent 定义、空技能目录和权限配置；计算有效配置哈希（profile 文件内容、CLI 参数、相关配置项）；Adapter 启动时只使用该 profile。
- **覆盖**：FR-AGENT-008
- **依赖**：A-11
- **规模**：S
- **分支**：`plan/A-12-kimi-profile`
- **验收**：
  - A-12-AC1：同一 profile 两次计算的有效配置哈希相同；修改任一配置项后哈希改变。
  - A-12-AC2：使用 profile 执行的会话中，不出现用户级技能、插件和 MCP（依据 A-11 确定的检查方法）。

### A-13 Kimi Adapter

- **内容**：实现 Kimi Adapter：在沙箱中以 `kimi -p` 启动，固定 `-m` 模型和受控 profile，保存原始输出，转换为标准事件，记录 Kimi 版本和会话 ID；启动失败、模型不可用、中途退出分别映射到 `delivery` 和 `native_status`。
- **覆盖**：FR-AGENT-002、FR-AGENT-004、FR-AGENT-009
- **依赖**：A-08、A-10、A-12
- **规模**：L
- **分支**：`plan/A-13-kimi-adapter`
- **验收**：
  - A-13-AC1：Kimi Adapter 通过 A-09 的接口契约测试套件（使用录制样本，不调用真实 Kimi）。
  - A-13-AC2：真实执行样例 Task 后，`raw-events.jsonl`、`events.jsonl`、`stdout.log`、`stderr.log` 齐全，Run 记录有 Kimi 版本和会话 ID。
  - A-13-AC3：指定不存在的模型时，Run 结束为 `failed`，错误信息被保存。
  - A-13-AC4：横向比较配置中指定 `auto` 等由 Agent 自选模型的值时，创建 Run 被拒绝。

### A-14 候选回收

- **内容**：Run 结束后，以基线为参照计算全部变更（含新增的未跟踪文件，按 `.gitignore` 排除）；生成 `patch.diff` 和文件清单；平台在沙箱中以 `agent/<requirement-id>/<task-id>/<run-id>` 分支创建候选提交；Agent 自己产生的提交也纳入，以基线为参照计算差异；记录 Agent 是否改动了沙箱内的 Git 配置。
- **覆盖**：FR-RUN-003、FR-RUN-006（回收部分）
- **依赖**：A-06、A-08
- **规模**：M
- **分支**：`plan/A-14-candidate`
- **验收**：
  - A-14-AC1：`patch.diff` 能干净地应用到同一基线的新 clone，应用后文件内容与沙箱一致（含新增文件和二进制文件）。
  - A-14-AC2：Agent 在沙箱中自行提交时，回收的 patch 仍以基线为参照。
  - A-14-AC3：被评测项目主仓库中不出现候选分支。

### A-15 用量采集、价目表与成本记录

- **内容**：按 A-11 确定的主数据源实现 `collect_usage`，写入 Usage（通道、单位、token 类型、解析器版本）；价目表文件格式和 `agentscompare pricebook validate`；按价目表生成 CostRecord，`lifecycle_stage` 由 Run 类型自动确定；阶段 A 只计算标价金额，订阅的摊销后金额记为 `unavailable`，到阶段 B 实现；`agentscompare usage collect` 命令。
- **覆盖**：FR-AGENT-010、FR-OBS-003、FR-COST-001（部分）、FR-COST-002、FR-COST-004
- **依赖**：A-01、A-11
- **规模**：M
- **分支**：`plan/A-15-usage-cost`
- **验收**：
  - A-15-AC1：录制样本解析出的 token 数与样本中原始字段一致，单位和通道正确。
  - A-15-AC2：价目表中没有对应模型时，`list_cost` 为 `unavailable`，不为 0。
  - A-15-AC3：实现 Run 的 CostRecord `lifecycle_stage` 为 `implementation`，不需要人工填写。
  - A-15-AC4：价目表缺少币种、生效日期或来源时校验失败。

### A-16 脱敏

- **内容**：对 CLI 输出、标准事件和导出内容做脱敏：API key、Bearer token、Cookie、常见密钥格式、邮箱；原始文件不改动，只限本机可读；脱敏规则带版本。
- **覆盖**：FR-OBS-005
- **依赖**：A-07
- **规模**：S
- **分支**：`plan/A-16-redaction`
- **验收**：
  - A-16-AC1：测试样本中每类敏感信息在标准事件和 CLI 输出中都被替换。
  - A-16-AC2：原始事件文件内容不变，权限为 600。

### A-17 端到端闭环

- **内容**：把以上细化项串成完整流程：登记样例项目 → 创建 Requirement 和 3 个 Task → 批准 → 用 Kimi 执行第一个 Task → 回收候选 → 采集用量和成本；`run start`、`run watch`、`run cancel`、`run collect` 命令；编写阶段 A 退出记录 `control/plans/evidence/phase-a-exit.md`。
- **覆盖**：MVP 验收第 1、2、3、8 条和第 9 条的主工作区部分
- **依赖**：A-04 至 A-16 全部
- **规模**：M
- **分支**：`plan/A-17-e2e`
- **验收**：
  - A-17-AC1：用 Fake Adapter 跑完整流程的自动化测试通过。
  - A-17-AC2：用真实 Kimi 跑完整流程一次，从 Run 记录能追溯到 Task 版本、基线、配置、patch、原始日志、标准事件、用量和成本记录。
  - A-17-AC3：`run cancel` 后沙箱被安全清理，证据文件保留。
  - A-17-AC4：`scripts/plan_coverage.py` 无错误输出。

## 6. 依赖与状态

```mermaid
graph LR
  A00[A-00 骨架] --> A01[A-01 SQLite]
  A00 --> A04[A-04 样例项目]
  A01 --> A02[A-02 产物]
  A01 --> A03[A-03 项目登记]
  A01 --> A05[A-05 Task 规格]
  A02 --> A06[A-06 Run]
  A05 --> A06
  A01 --> A07[A-07 事件]
  A02 --> A07
  A03 --> A08[A-08 沙箱]
  A06 --> A09[A-09 Adapter 接口]
  A07 --> A09
  A09 --> A10[A-10 进程控制]
  A04 --> A11[A-11 Kimi 探查]
  A11 --> A12[A-12 Kimi profile]
  A08 --> A13[A-13 Kimi Adapter]
  A10 --> A13
  A12 --> A13
  A06 --> A14[A-14 候选回收]
  A08 --> A14
  A11 --> A15[A-15 用量与成本]
  A01 --> A15
  A07 --> A16[A-16 脱敏]
  A13 --> A17[A-17 端到端]
  A14 --> A17
  A15 --> A17
  A16 --> A17
```

A-11 只依赖样例项目，可以尽早做；它的结论决定 A-12、A-13、A-15 的细节。

| ID | 名称 | 规模 | 依赖 | 分支 | Issue |
|---|---|---|---|---|---|
| A-00 | 工程骨架 | M | P-01、D-01、D-02 | `plan/A-00-skeleton` | #1 |
| A-01 | SQLite 存储与迁移 | M | A-00 | `plan/A-01-sqlite` | #2 |
| A-02 | 文件产物存储 | S | A-01 | `plan/A-02-artifacts` | #3 |
| A-03 | 项目登记 | S | A-01 | `plan/A-03-project` | #4 |
| A-04 | 样例被评测项目 | S | A-00 | `plan/A-04-sample-project` | #5 |
| A-05 | Requirement 与 Task 规格和校验 | M | A-01 | `plan/A-05-task-spec` | #6 |
| A-06 | Run 服务与状态机 | M | A-02、A-05 | `plan/A-06-run` | #7 |
| A-07 | 事件存储 | M | A-01、A-02 | `plan/A-07-events` | #8 |
| A-08 | 沙箱管理 | M | A-03 | `plan/A-08-sandbox` | #9 |
| A-09 | Agent Adapter 接口 | M | A-06、A-07 | `plan/A-09-adapter-spi` | #10 |
| A-10 | 进程控制与恢复 | M | A-09 | `plan/A-10-process` | #11 |
| A-11 | Kimi 用量和行为探查 | S | A-04 | `plan/A-11-kimi-probe` | #12 |
| A-12 | Kimi 受控 profile | S | A-11 | `plan/A-12-kimi-profile` | #13 |
| A-13 | Kimi Adapter | L | A-08、A-10、A-12 | `plan/A-13-kimi-adapter` | #14 |
| A-14 | 候选回收 | M | A-06、A-08 | `plan/A-14-candidate` | #15 |
| A-15 | 用量采集、价目表与成本记录 | M | A-01、A-11 | `plan/A-15-usage-cost` | #16 |
| A-16 | 脱敏 | S | A-07 | `plan/A-16-redaction` | #17 |
| A-17 | 端到端闭环 | M | A-04 至 A-16 | `plan/A-17-e2e` | #18 |

Issue 列在创建 Issue 后填写编号。进度状态见 GitHub Project `agentscompare`。

估算合计：S 6 个、M 11 个、L 1 个，按上限计约 28 个工作日，按下限计约 15 个工作日。

## 7. 需求覆盖矩阵

阶段 A 范围内的需求和覆盖它的细化项。`部分` 表示剩余部分在后续阶段完成。

| 需求 | 细化项 | 覆盖程度 |
|---|---|---|
| FR-PROJ-001 | A-03 | 完整 |
| FR-PROJ-002 | A-03、A-06 | 部分：基线校验和锁文件记录；测试环境信息在阶段 B |
| FR-PROJ-003 | A-03 | 完整 |
| FR-AGENT-001 | A-09 | 完整 |
| FR-AGENT-002 | A-13 | 完整 |
| FR-AGENT-004 | A-06、A-13 | 完整 |
| FR-AGENT-005 | A-09 | 完整 |
| FR-AGENT-006 | A-09 | 完整（接口层面；由阶段 C 的 Kiro Adapter 验证） |
| FR-AGENT-008 | A-12 | 部分：Kimi；Kiro 在阶段 C |
| FR-AGENT-009 | A-13 | 完整 |
| FR-AGENT-010 | A-15 | 部分：Kimi |
| FR-TASK-001 至 FR-TASK-005 | A-05 | 完整 |
| FR-RUN-001 | A-06 | 完整 |
| FR-RUN-003 | A-14 | 部分：候选提交；合并在阶段 D |
| FR-RUN-004 | A-08 | 完整 |
| FR-RUN-005 | A-08 | 部分：临时目录；端口和数据库实例在阶段 B |
| FR-RUN-006 | A-10、A-14 | 完整 |
| FR-RUN-007 | A-06 | 完整 |
| FR-RUN-009 | A-08 | 完整 |
| FR-OBS-001 | A-02、A-07 | 部分：测试结果在阶段 B |
| FR-OBS-002 | A-07 | 完整 |
| FR-OBS-003 | A-15 | 完整 |
| FR-OBS-005 | A-16 | 完整 |
| FR-COST-001 | A-15 | 部分：标价金额；摊销后金额在阶段 B |
| FR-COST-002 | A-15 | 完整 |
| FR-COST-004 | A-15 | 完整 |
| FR-SEC-004 | A-08 | 完整 |
| NFR-RELI-001、NFR-RELI-002 | A-10 | 完整 |
| NFR-REPRO-001 | A-06 | 完整 |
| NFR-PORT-001 | A-00 | 完整 |

## 8. 阶段 A 退出条件

1. 第 6 节所有细化项的 Issue 已关闭，且都由带 `Plan-Item` trailer 的合并提交关闭。
2. `scripts/plan_coverage.py` 无错误输出。
3. A-17-AC2 的真实 Kimi 执行记录写入 `control/plans/evidence/phase-a-exit.md`。
4. A-11 的结论已同步到架构文档 8.3 节。

## 9. 风险

| 风险 | 应对 |
|---|---|
| Kimi stream-json 不带用量，会话记录格式也不稳定 | A-11 提前探查；解析器按 Kimi 版本管理；取不到时记为 `unavailable`，不阻塞其他细化项 |
| 真实调用 Kimi 的测试消耗额度且结果不稳定 | 自动化测试使用 Fake Adapter 和录制样本；真实调用只在 A-11、A-13-AC2、A-17-AC2 手动执行 |
| 细化项拆得过细，合并开销大 | 规模为 S 且互不依赖的细化项可以合在一个分支，合并提交中列出全部 `Plan-Item` |
| 沙箱在工作区外，清理逻辑出错可能误删 | A-08-AC3 覆盖越界路径和符号链接 |
