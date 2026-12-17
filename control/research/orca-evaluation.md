# Orca 调研：能否作为 AgentsCompare 的执行层

| 项目 | 内容 |
|---|---|
| 日期 | 2026-12-16 |
| 对象 | Stably AI Orca（github.com/stablyai/orca，MIT） |
| 方法 | 阅读官方文档源码 `docs/site/content/docs/`（cli、agents、model、telemetry 等 17 页）和 README；本机未安装 Orca，结论未经实测 |
| 相关文档 | `control/architecture/architecture.md` ADR-010、15.4 节 |

## 1. 结论

不把 Orca 作为 MVP 横向评测的执行层。执行层继续直接调用 `kiro-cli` 和 `kimi` 的 headless 接口。

Orca 适合作为开发者日常使用的多 Agent 工作台。它覆盖了原始需求 1（接入本地 Agent）和需求 6（IM 协作）的大部分，AgentsCompare 不重复建设这两块，只做评测、指标和证据链。

## 2. Orca 提供什么

| 能力 | 说明 | 来源 |
|---|---|---|
| Agent 接入 | 30 多个 CLI Agent，包括 Kiro 和 Kimi | `agents/supported.mdx` |
| 结构化聊天 | Kiro 需要 CLI ≥ 3.1.0，Kimi Code 需要 ≥ 2.5.0 | `agents/native-chat.mdx` |
| 工作区 | 每个任务一个真实 git worktree | `model/worktrees.mdx` |
| 编排 | Run、Task、Dispatch、Message、Decision gate；worker 嵌套深度默认 4 | `cli/orchestration.mdx` |
| CLI | `orca` 命令，`--json` 输出，需要 Orca 运行时在线（`orca status --json`） | `cli/overview.mdx` |
| 运行位置 | 本机、SSH、Remote Orca Server（`orca serve`）、按工作区创建的 VM 或 Docker（`orca.yaml` 配方） | `ways-to-run.mdx` |
| 用量 | 状态栏显示各家额度窗口和重置时间；Stats 用本地价目表估算 Claude、Codex 已知模型的费用 | `agents/usage-tracking.mdx` |
| 会话历史 | 扫描各 Agent 自己的磁盘会话记录，包括 Kiro 和 Kimi | `agents/session-history.mdx` |
| 外部入口 | Slack、Linear、GitHub 触发 Bot；手机 App | README |

## 3. 不适合作为评测执行层的原因

按影响从大到小排列：

1. **无法通过 Orca 固定 Kiro 和 Kimi 的模型。** `worker-start` 的 `--model`、`--effort` 只支持 Claude、Codex、Copilot、Cursor、Antigravity、Grok、Muse、Pi，其他 Agent 使用自身配置里的模型。横向比较必须按 Run 固定模型，这一点直接冲突。
2. **会改变提示词和完成判定。** 编排 worker 会收到 Orca 注入的前言，要求它调用 `orca orchestration send --type worker_done` 汇报完成。这使参评提示词和裸调用不同；完成信号也来自 Agent 自报，而且文档规定“结果不好也报 succeeded”。
3. **同一仓库的 worktree 共享对象库和分支引用。** 候选之间能通过 `git branch -a`、`git log --all` 看到彼此的提交，不满足 FR-RUN-004 对横向比较的要求。`orca.yaml` 的 VM、Docker 配方能提供更强隔离，但标为实验功能。
4. **接口不稳定。** 编排功能在 Settings → Experimental 下，旧命令 `orchestration run` 已经废弃为空操作，文档写明命令参数随版本变化，项目每天发版。适配器维护成本高。
5. **用量和事件不满足 Run 级归属。** Kimi 只有账户级额度窗口；Kiro 不在用量跟踪列表里。没有找到导出单次会话 token、credits 或原始事件流的 CLI。
6. **默认权限偏宽。** 新启动的 Agent 默认带绕过确认的参数（Kimi 是 `--yolo`），需要在 Settings → Agents 改为 Manual。
7. **默认发送遥测。** 产品遥测发往 PostHog 美国节点，内容包括按会话汇总的 token 数和匿名会话 ID。要满足 NFR-LOCAL-001，需要设置 `DO_NOT_TRACK=1` 或 `ORCA_TELEMETRY_DISABLED=1`。

本机现状：`kiro-cli 3.10.3` 满足 Orca 结构化聊天要求；`kimi 2.1.1` 低于 2.5.0，在 Orca 里只能以终端方式运行。

## 4. 可以借鉴或集成的部分

### 4.1 设计借鉴

- **生命周期区分“已结算、已结束、已销毁”。** 只有确认进程退出才算销毁；超时或失联不能当作退出。可用于架构 13 节的恢复逻辑。
- **`--retry-of` 和熔断。** 重试默认复用失败 worker 的工作区；Agent 未汇报就退出时，Task 回到 `ready`，多次失败后熔断。
- **Decision gate。** 第一个决议生效，重复提交相同决议幂等，不同决议报 `answer_conflict`。适合人工批准 Task 和合并。

另一个同名项目 orcastrator（github.com/ratley/orca，只支持 Codex、Claude、Cursor）的返回格式可以直接借鉴到 Agent Adapter SPI：

- 结果分三个互相独立的维度：`delivery`（Agent 是否收到）、`nativeStatus`（进程或协议状态）、`semanticOutcome`（只有外部验证器能给出，默认 `unknown`）。
- 每轮返回 `usage`（输入、输出 token，费用）和 `timing`（墙钟、API、启动耗时）。
- 状态保存在 `${ORCA_HOME}/lanes/<id>/`，包含 `lane.json` 和追加写入的 `events.ndjson`。

### 4.2 后续集成（P2）

- **被动采集。** 开发者在 Orca 中日常使用 Kiro、Kimi 产生的会话记录，本来就落在各 Agent 的磁盘目录。AgentsCompare 直接读取这些记录，积累真实项目的用量和结果数据，作为推荐功能的输入。
- **结果回写。** 用 `orca worktree set --comment ... --workspace-status ...` 把评测结论回写到 Orca 工作区卡片。
- **IM 入口。** 需求 6 优先评估 Orca Bot 的 Slack 接入，再决定是否自建 IM Gateway。

## 5. 待实测事项

1. Settings → Agents 中给 Kiro、Kimi 设置的启动参数是否能做到按工作区或按启动固定模型。
2. Orca 编排状态（Run、Task、Dispatch）存放位置和格式，能否只读导出。
3. Stats 中按会话的 token 统计是否覆盖 Kiro、Kimi，能否导出。
4. `orca.yaml` 的本地 Docker 配方能否给每个候选一个独立 clone。
