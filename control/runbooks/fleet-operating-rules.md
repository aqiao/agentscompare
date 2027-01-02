# 远程多 Agent 车队运行规则与共享问题手册

本文件是所有角色（controller / frontend / backend / reviewer）和调度器共享的运行约定。**上位强制标准见 `control/architecture/architecture.md` 第 21 章（v0.5）**，本文件侧重日常排查与操作命令；两者冲突时以架构文档为准。机器执行的规则定义在 `scripts/fleet_recovery.py`（通过 `fleet_scheduler.py deploy` 分发到各节点），这里是规则的人类与 Agent 可读说明。

## 1. 分工原则：先程序，后模型

1. 大模型（Kimi / Kiro）只负责写代码、按代码意见修改代码、审查代码逻辑。
2. 环境问题、Git 状态问题、GitHub API 抖动、PR 文案/commit 格式、非必需 CI 状态，全部由 Python 程序检查和处理，**不把平台报错原样塞给开发模型去改代码**。
3. 出错时程序先识别错误类型（`classify_error`），命中责任链规则（`RecoveryChain`）就执行对应动作。

## 2. 已知问题与程序处理方式（规则库）

| 问题类别 (`category`) | 典型错误特征 | 程序动作 | 是否消耗模型 token |
|---|---|---|---|
| `workspace` | clone 报 `destination path ... already exists`、目录非空 | 程序先清理旧目录（`run_implement`/`run_review` 均已加），再原地重试当前阶段 | 否（LLM 结果已缓存） |
| `git_diverged` | `non-fast-forward`、`Updates were rejected` | 任务分支使用 `--force-with-lease` 安全强推；提示模型只追加提交；原地重试阶段 | 否 |
| `infra` | 超时、`HTTP 429/502/503/504`、`rate limit`、DNS/连接重置 | 指数退避（15s/30s/60s）原地重试当前阶段，最多 3 次；仍失败进入有界整单重试 | 否 |
| `code_gate` | `LOCAL_GATE_FAILED`（ruff 或 pytest 在推送前失败） | 不推送、不叫 Kiro 审查；只把 ruff/pytest 输出尾部摘要反馈给 Kimi 进入下一轮修复 | 是（仅编码模型，跳过审查模型） |
| `auth_budget` / `BUDGET_EXCEEDED` | 401、登录失效、Kiro 账号被 suspend、预算超限 | 立即 `HALT`：任务与 Issue 标记失败，顺序派单服务停机，不重试 | 否（立即止血） |
| 未分类错误 (`unknown`) | 其他新出现的错误 | 程序层原地重试当前阶段 1 次（下游 LLM 已缓存不会重跑）；仍失败交给有界整单重试并记入 `incidents` | 否 |

## 3. Review 结论的程序化过滤

- Reviewer 只审代码逻辑、正确性、安全性、接口契约实现和测试质量。
- 分支命名、PR 标题/正文、已有 commit message 由平台统一管理。Reviewer 的 findings 如果指向这些元数据伪位置（如 `file` 为空、`PR`、包含“标题/正文/分支/commit message”），或者只拿 `Plan Coverage` / `Amplify` 非必需 CI 说事，`filter_review` 会在程序里剔除。
- 如果剔除后 `REQUEST_CHANGES` 没有任何剩余 findings，程序直接改成 `APPROVE` 并记录 `filtered_findings` 数量，不再让 Kimi 空改一轮。
- 已有 PR 且当前 SHA 已有原生 APPROVED 记录、必需 CI 全绿时，`run_task` 直接合并，跳过实现和审查。

## 4. 各角色的硬约束（同时写入 Prompt）

- 开发 Agent（Kimi on backend/frontend）：
  - 在当前分支已有提交基础上追加提交，禁止 `git reset` / `git rebase` / `--amend` 改写远端已有历史。
  - 不修改分支名、PR 标题或 PR 正文。
  - 推送前平台强制运行 `uv run ruff check .` 和 `uv run pytest -q`（有 `pyproject.toml` 时），不通过不推送。
- 审查 Agent（Kiro on reviewer）：
  - 只读审查，运行测试，不修改候选代码、不提交、不 push。
  - 只输出 `verdict` / `summary` / `findings` JSON。
- GitHub 身份：
  - `dwlle-ac-controller` App：建 PR、创建 Issue 评论、打标签、合并。
  - `dwlle-ac-dev` App：backend 与 frontend 推送代码分支。
  - `dwlle-ac-reviewer` App：Kiro 审查运行环境。
  - `jjhe369`（GitHub 协作者 PAT）：用于提交分支保护认可的 APPROVE / REQUEST_CHANGES（Bot 的 APPROVE 不被 GitHub 必需审批计数）。通过 REST `/pulls/{n}/reviews` 提交（避开该账号 GraphQL 配额），并用同一 token 校验 review 记录（该账号的 review 对其他身份列表不可见）。

## 5. 防烧 Token 预算与共享记录

- 单任务一次运行最多 `review_rounds`（代码硬上限 3）轮。
- 顺序派单服务（`sequence_plan_issues.py`）：
  - 每次只给一个依赖已满足的 Issue 打 `agentscompare-task` 标签；`max_parallel_issues=1`、`max_parallel_tasks=1`。
  - 整单失败最多自动重试 2 次（退避 2 分钟、5 分钟），计数持久化在 controller 的 `sequencer-state.json`，重启不清零。
  - 2 小时窗口全局自动重试超过 6 次触发熔断停机。服务退出码 1 且 `Restart=no`，不会自动复活。
- SQLite 共享表（`~/.local/share/agentscompare-fleet/state.db`）：
  - `incidents`：所有捕获的错误类别、处理动作、错误签名和原文，供聚合高频问题后补充新规则。
  - `budget_ledger`：每次模型调用的 Kiro credits / Kimi tokens 用量。
- 默认硬预算（可在 `control/fleet-agents.json` 覆盖）：
  - 单 Issue Kiro credits 上限 `200`，全局 1 小时 Kiro credits 上限 `600`；
  - 单 Issue Kimi 总 tokens 上限 `15,000,000`。
  - 触发任一上限抛 `BUDGET_EXCEEDED` 并立即停机，绝不重试。

## 6. 后续问题收集与演进流程

1. 新错误发生时，先查看 `incidents` 表里 `category`、`action`、`signature` 的聚合结果，确认是已知规则的复发还是新签名。
2. 如果能用脚本确定性地修，优先在 `fleet_recovery.py` 增加规则（或把新特征加入 `classify_error`），配单元测试（用真实报错文本做 fixture），测试通过后再部署，不在生产任务里让 LLM 试错。
3. 状态需要跨机器共享到更强的数据库时，可将 `incidents` 与 `budget_ledger` 迁移到 Aurora PostgreSQL（凭据从 Secrets Manager / 环境变量读取，不配置 AWS AK/SK）。


## 7. v0.5 新增机制索引

- **不可变部署与版本锁定**：`deploy()` 已改为生成 `~/.local/share/agentscompare-fleet/releases/<release_id>/` 目录并原子更新 `current` 软链接，`~/.local/lib/agentscompare/` 下为指向真实 release 文件的软链接；在途任务通过 `SELF_SCRIPT_FILE` 锁定旧版本直到跑完，回滚只需切回旧软链接。
- **无进展停机**：单任务连续两次尝试代码树哈希与反馈签名相同时报 `NO_PROGRESS` 立即终止，顺序派单对 `NO_PROGRESS` 与 `BUDGET_EXCEEDED` 一样直接停机不重试。
- **零提交与确认阻塞规则**：`fleet_recovery.py` 的 `classify_error` 将“没有产生新提交”归为 `no_changes` 并给出写文件反馈；prompt 已写明无人值守常规额度授权，禁止等待人工确认空手退出。
- **CI 自我修改策略门禁**：`scripts/check_policy_gate.py` 位于必需检查 `Lint (ruff)` 中。核心受保护文件/CI/预算配置改动需人工标签 `allow-core-policy`（开发 App 无 `issues` 权限无法自行添加）；`labeled`/`unlabeled` 都会触发 CI 重新检查。`fleet_recovery.py` 的 AST 纯计算检查任何情况下不可豁免。
- **SelfHeal-1/2/3 模块**：`scripts/fleet_issue_factory.py`（去重限流开单）、`scripts/fleet_red_green.py`（Red-Green 验证）、`scripts/fleet_staging_gate.py`（Staging 验证与生产批准指针）**已合入 main 但尚未作为常驻服务串联运行**；启用时需独立编排，保持 `prod-approved-release.json` 与生产 `current` 软链接分离。
