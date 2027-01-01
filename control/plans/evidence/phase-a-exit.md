# 阶段 A 退出记录

执行日期：2027-01-01（UTC）。本文记录 A-17-AC2 的真实 Kimi 闭环、A-17-AC4 的覆盖率检查，以及 `control/plans/phase-a.md` 第 8 节退出条件的核验结果。

当前结论：真实 Kimi 闭环和任务指定的离线覆盖率检查已通过。阶段完全退出仍受 Issue #18 的合并状态及 A-02 历史合并提交缺少 `Plan-Item` trailer 两项阻塞，详见第 5 节。

## 1. A-17-AC2：真实 Kimi 完整闭环

| 项目 | 结果 |
|---|---|
| Kimi 版本 | `kimi --version` 原样输出 `2.11.1` |
| 固定模型 | `kimi-code/k3.2-flash`；未使用 `auto` 或其他 Agent 自选值 |
| 受控 profile | `control/agent-profiles/kimi/` |
| 样例项目 | `projects/sample-duration` |
| Requirement | `REQ-sample-duration` 版本 1 |
| Tasks | `T1-parse-duration`、`T2-error-handling`、`T3-cli`，均为版本 1，均已从 `draft` 批准为 `ready` |
| 执行 Task | `T1-parse-duration` 版本 1 |
| `run_id` | `run_b672db2f2f904115a47a5896a5b988c3` |
| Run 结果 | `status=succeeded`、`exit_reason=agent_exited`、`delivery=confirmed`、`native_status=completed` |
| 收尾与回收 | `run watch` 返回 `terminal=true`、`finalized=true`、`event_count=20`；`run collect` 返回 `recollected=true` |
| 价目表 | `test-2026.01`，来自 `tests/fixtures/pricing/test-price-book.yaml` |

### 1.1 实际执行的命令

以下命令均从仓库根目录顺序执行。使用 `--detach` 创建独立 worker，再由 `run watch` 等待真实执行和收尾完成。

```bash
uv run python scripts/make_sample_project.py
uv run agentscompare --json project add projects/sample-duration
uv run agentscompare --json requirement create tests/fixtures/sample-requirements/sample-duration.yaml
uv run agentscompare --json task approve T1-parse-duration --version 1
uv run agentscompare --json task approve T2-error-handling --version 1
uv run agentscompare --json task approve T3-cli --version 1
kimi --version
uv run agentscompare --json run start T1-parse-duration --task-version 1 --agent kimi --model kimi-code/k3.2-flash --timeout 1200 --price-book tests/fixtures/pricing/test-price-book.yaml --kimi-profile control/agent-profiles/kimi --detach
uv run agentscompare --json run watch run_b672db2f2f904115a47a5896a5b988c3 --timeout 1200
uv run agentscompare --json run collect run_b672db2f2f904115a47a5896a5b988c3 --price-book tests/fixtures/pricing/test-price-book.yaml
```

`run start` 返回 `status=created`、`detached=true`。Run 时间为 `created_at=2027-01-01T22:08:11+00:00`、`started_at=2027-01-01T22:08:12+00:00`、`ended_at=2027-01-01T22:08:31+00:00`。

## 2. `run collect --json` 的脱敏 trace

本节仅摘录上述 `agentscompare --json run collect` 输出的结构化字段。原始日志内容没有复制到本文；产物位置均以 `.runtime/` 下的相对路径表示。

### 2.1 Task、基线与配置

| 字段 | 值 |
|---|---|
| `trace.task.id` | `T1-parse-duration` |
| `trace.task.version` | `1` |
| `trace.task.spec_hash` | `718f6852cedcb56569709ecb829392b82ea8b28e8a2a1c2733f8f630498c8eb4` |
| `trace.project.id` | `sample-duration` |
| `trace.project.base_commit` | `7947fd3ca633958237118a1cbe32c3843af780ed` |
| `trace.config.path` | `runs/run_b672db2f2f904115a47a5896a5b988c3/config.json` |
| `trace.config.sha256` | `af13e8633ced1dfdbf646276451ef1ac8d0e493a1d6518898adb546b848b43c7` |
| `trace.config.effective_config_hash` | `sha256:df3cbd6364ad41361584a6e5eb5f255f1fefbdcac21d3b9b4cf40a05868daaed` |
| `trace.config.prompt_template_hash` | `d4e442e4fb2c55854fcfd5995577811a61b698dc2a1da2aede06922b7a8353a3` |
| `trace.config.price_book_version` | `test-2026.01` |
| `trace.run.agent_version` | `2.11.1` |
| `trace.run.adapter_version` | `1` |
| `trace.run.requested_model` | `kimi-code/k3.2-flash` |

### 2.2 patch、原始日志和标准事件

| 产物 | `.runtime/` 相对路径 | 字节数 | SHA-256 |
|---|---|---:|---|
| patch | `runs/run_b672db2f2f904115a47a5896a5b988c3/patch.diff` | 1751 | `4f6cc890c35c2fe96685983876c2a09a94f82f711601f8a0415c0e6bfa4d5770` |
| 原始事件 | `runs/run_b672db2f2f904115a47a5896a5b988c3/raw-events.jsonl` | 7256 | `8c3feb722f869b0e3f7fa002312567327a427790967ccccec4eae6ed203fbae5` |
| stdout | `runs/run_b672db2f2f904115a47a5896a5b988c3/stdout.log` | 7256 | `8c3feb722f869b0e3f7fa002312567327a427790967ccccec4eae6ed203fbae5` |
| stderr | `runs/run_b672db2f2f904115a47a5896a5b988c3/stderr.log` | 0 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| 标准事件 | `runs/run_b672db2f2f904115a47a5896a5b988c3/events.jsonl` | 11307 | `bc1e340dd818e7d3f2f19f4bf396f0581bb2e430ac79e16213bbaead34095456` |
| Kimi 会话用量来源 | `runs/run_b672db2f2f904115a47a5896a5b988c3/kimi-session/agents/main/wire.jsonl` | 102807 | `e3d334949126346815baa085f061a4012bedae80cc2d765ae3e2d1b4fe240c8e` |

候选分支为 `agent/REQ-sample-duration/T1-parse-duration/run_b672db2f2f904115a47a5896a5b988c3`。trace 共登记 14 个产物；逐项重算后，所有产物的 SHA-256 和字节数均与 Artifact 记录一致。样例主工作区 `git status --short` 为空，`HEAD` 仍为上述基线。

### 2.3 Usage 行

全部 15 行均为 `channel=session_file`、`source=reported`、`unit=token`、`model=kimi-code/k3.2-flash`、`parser_version=kimi-wire-usage/2.11.1/1`。下表的行号与各行 `raw_ref` 共同指向上表 Kimi 会话文件。

| `sequence` | `raw_ref` 行号 | `token_type` | `quantity` |
|---:|---:|---|---:|
| 1 | L15 | `input` | 3457 |
| 2 | L15 | `output` | 89 |
| 3 | L15 | `cache_creation` | 0 |
| 4 | L23 | `input` | 501 |
| 5 | L23 | `output` | 154 |
| 6 | L23 | `cache_read` | 3457 |
| 7 | L23 | `cache_creation` | 0 |
| 8 | L35 | `input` | 378 |
| 9 | L35 | `output` | 941 |
| 10 | L35 | `cache_read` | 3958 |
| 11 | L35 | `cache_creation` | 0 |
| 12 | L45 | `input` | 1052 |
| 13 | L45 | `output` | 711 |
| 14 | L45 | `cache_read` | 4336 |
| 15 | L45 | `cache_creation` | 0 |

汇总用量为 `input=5388`、`output=1895`、`cache_creation=0`、`cache_read=11751` token。`usage_source=reported`，没有 `unavailable_reason`。

### 2.4 CostRecord 行

4 条记录均为 `cost_object_type=run`、`lifecycle_stage=implementation`、`charge_type=usage`、`provider=kimi`、`resource=kimi-code/k3.2-flash`、`price_book_version=test-2026.01`、`currency=USD`。

| CostRecord ID | 对应用量类型 | `consumed_quantity` | `list_cost` |
|---|---|---:|---|
| `cost_44d1a027c689464eb14451b7ce44f70a` | `input` | 5388 token | `unavailable`（JSON 中为 `null`） |
| `cost_6ccc11d372834d219103f233b89bd43b` | `output` | 1895 token | `unavailable`（JSON 中为 `null`） |
| `cost_bb047fd5c2d6444da9d6c9199e6767ea` | `cache_creation` | 0 token | `unavailable`（JSON 中为 `null`） |
| `cost_551904d81ca04ea18e342ca46f2e9f1f` | `cache_read` | 11751 token | `unavailable`（JSON 中为 `null`） |

不可用原因：所登记的测试价目表只有 `provider=kimi`、`model=kimi-for-testing` 的价格项，没有本次固定模型 `kimi-code/k3.2-flash` 的价格项。按价目表契约，缺少模型时 `list_cost` 必须为不可用而不是 0；`billed_cost` 和 `effective_cost` 也均为 `null`。该测试价目表不代表供应商实际价格。

## 3. A-17-AC4：覆盖率检查

任务指定命令的实际输出如下。此处使用 `--no-github` 是为了在最终 PR 合并前核验全部测试/证据和需求矩阵；GitHub 状态另外通过 `gh` 和联网覆盖率命令核验，见第 4、5 节。

```bash
uv run python scripts/plan_coverage.py --no-github
```

```text
验收检查：58/58 已覆盖；错误 0 个
```

同时执行了联网补充检查：

```bash
uv run python scripts/plan_coverage.py
```

```text
错误：A-17 已有 Plan-Item 提交合并到 main，但 Issue #18 仍打开
验收检查：58/58 已覆盖；错误 1 个
```

唯一错误来自最终 PR 合并前 #18 仍打开，未出现验收覆盖或需求矩阵错误。另运行 `uv run pytest tests/test_e2e_phase_a.py`，结果为 `2 passed in 8.49s`，A-17-AC1 和 A-17-AC3 的自动化闭环及取消清理回归均通过。

## 4. 阶段 A 第 8 节退出条件核验

- [ ] **条件 1：所有细化项 Issue 已关闭，并由带 `Plan-Item` trailer 的合并提交关闭。** `gh issue list --milestone Phase A --state all` 显示 #1 至 #17 为 `CLOSED`，#18 为 `OPEN`。`git log main --merges` 显示 A-00 至 A-16 均有合并记录，但 A-02 的合并提交 `f75d284` 正文没有 `Plan-Item: A-02`；其分支提交虽在 main 历史中且 #3 已关闭，仍不满足“合并提交带 trailer”的文字条件。A-17 已有 `31e8ae7`、`d87a4e5`、`fa1e43f` 三个带 trailer 的合并提交，最终 PR 合并后还需复核 #18 的关闭状态。
- [ ] **条件 2：`scripts/plan_coverage.py` 无错误输出。** 第 3 节任务指定的 `--no-github` 检查通过。联网检查另外发现了 #18 在最终 PR 合并前仍打开的预期状态错误，因此阶段退出前必须在合并后重跑默认命令。
- [x] **条件 3：真实 Kimi 执行记录已写入本文。** 第 1、2 节记录 A-17-AC2 的版本、固定模型、命令、Run、Task/基线/配置、patch、日志、事件、用量和成本追溯信息。
- [x] **条件 4：A-11 结论已同步到架构 8.3。** `control/architecture/architecture.md:553` 起已记录 Kimi 2.11.1、非交互参数、会话 ID 和文件位置；`control/architecture/architecture.md:578` 明确 Run 级主数据源为 `session_file`，并列出 `usage.record`、备用来源和字段映射。对应合并提交为 `929fcc8`，正文含 `Plan-Item: A-11`。

## 5. 开放项

1. **最终 PR 合并后复核 #18 并重跑联网覆盖率检查。** 当前 #18 打开是任务执行时的实际状态；本角色不执行合并。合并后应确认 Issue 自动关闭，并确认默认 `uv run python scripts/plan_coverage.py` 无错误。
2. **处理 A-02 历史合并提交缺少 trailer 的问题。** `f75d284` 已存在且本任务不改写历史；需要仓库控制器决定符合历史保留要求的补救方式。本文只记录该缺口，不把 A-17-AC4 的覆盖率脚本结果当作对该文字条件的替代证明。

## 6. 敏感信息检查

本文不包含账号标识、登录凭据、API key、Bearer token、Cookie、邮箱或本机用户目录。真实会话 ID、沙箱绝对路径、原始事件和日志正文均未写入本文；仅保留 Run、Task、配置、产物路径、哈希、用量和成本等验收所需字段。
