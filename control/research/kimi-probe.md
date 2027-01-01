# A-11：Kimi 用量和行为探查

## 1. 环境、范围与命令

| 项目 | 结果 |
|---|---|
| 执行日期 | 2027-01-01（UTC） |
| Kimi 版本 | `kimi --version` 原样输出 `2.11.1` |
| 本机 OS | Amazon Linux 2023.12.20261219；Linux 6.18.65-135.196.amzn2023.x86_64，x86_64 |
| 固定模型 | `kimi-code/k3.2-flash`，由 `kimi provider list` 确认是已配置模型；未使用 auto |
| 样例基线 | `sample-duration`，HEAD `7947fd3ca633958237118a1cbe32c3843af780ed` |
| 嵌套 `kimi` 探查调用 | 共 2 次：1 次实际模型任务、1 次参数冲突检查；未超过 10 次 |
| 原始输出处理 | stdout/stderr 分离保存在工作区外临时目录；仅脱敏结果进入仓库 |

### 1.1 不消耗额度的只读探查

执行了以下命令：

```bash
kimi --version
kimi --help
kimi -p --help
kimi provider list
kimi session --help
kimi export --help
date --iso-8601=seconds
uname -a
```

`kimi --help` 与 `kimi -p --help` 均列出 `--output-format text|stream-json`、`-m`、`--agent-file`、`--skills-dir`、`--yolo`、`--auto` 和 `--plan`。帮助文本说明 `--skills-dir` 是“instead of auto-discovered user and project directories”，而 `--agent-file` 是加载并选择一个 agent 定义。

### 1.2 样例项目

样例生成及 clone 均位于平台工作区外。以下命令中的 `<SANDBOX>` 是脱敏后的临时目录：

```bash
uv run python scripts/make_sample_project.py --dest <SANDBOX>/sample-duration
git clone --quiet <SANDBOX>/sample-duration <SANDBOX>/sandbox
git -C <SANDBOX>/sandbox rev-parse HEAD
```

最小 agent 文件只声明 `Read`、`Write`，`subagents: []`；技能目录为空。脱敏后的 `<SANDBOX>/agent.md` 全文如下，内容无需脱敏替换：

```yaml
---
name: a11-probe
description: Minimal agent for the A-11 behavior probe
tools:
  - Read
  - Write
subagents: []
---

Follow the user's small file-writing request exactly. Use the Write tool once, then report the relative path and file contents. Do not use any other tool.
```

第 1 次探查在 `<SANDBOX>/sandbox` 中执行，完整命令为：

```bash
KIMI_DISABLE_TELEMETRY=1 KIMI_CODE_NO_AUTO_UPDATE=1 KIMI_CODE_BUILTIN_PRODUCT_SKILLS=0 kimi -m kimi-code/k3.2-flash -p '在当前仓库根目录新建文件 A11_PROBE.txt，内容严格为两行：第一行 A-11，第二行 write-file-ok。不要修改其他文件，不要运行测试。' --output-format stream-json --agent-file <SANDBOX>/agent.md --skills-dir <SANDBOX>/empty-skills > <SANDBOX>/raw/stream-json-write-file.jsonl 2> <SANDBOX>/raw/stderr-write-file.log
```

结果为退出码 0；`A11_PROBE.txt` 内容恰为 `A-11\nwrite-file-ok\n`，`git status --short` 只显示这个新文件。stdout 5 行，stderr 0 字节。

第 2 次探查检查 `--yolo` 是否能作为 `-p` 的额外权限参数，完整命令为：

```bash
KIMI_DISABLE_TELEMETRY=1 KIMI_CODE_NO_AUTO_UPDATE=1 kimi -m kimi-code/k3.2-flash -p '在当前仓库根目录新建文件 A11_PROBE.txt，内容严格为两行：第一行 A-11，第二行 write-file-ok。不要修改其他文件，不要运行测试。' --output-format stream-json --yolo > <SANDBOX>/raw/stream-json-yolo.jsonl 2> <SANDBOX>/raw/stderr-yolo.log
```

结果为退出码 1，stdout 0 字节，stderr 为：

```text
error: Cannot combine --prompt with --yolo.
```

该次在参数校验阶段退出，没有调用模型。

## 2. Run 级用量主数据源

**结论：`session_file`。**

Kimi 2.11.1 本次 `stream-json` 没有 `usage`；同一次 Run 的主 Agent `agents/main/wire.jsonl` 有两条 `type == "usage.record"`，包含每次模型请求的 token 分项和模型名。因此架构 8.3 节应将 Run 级用量主数据源记为 `session_file`，与 8.2 节 `usage_channels` 的取值一致。

### 2.1 字段映射

只读取 `usage.record`，其 `usageScope` 本次均为 `turn`；同一 turn 内每次模型请求各出现一条。建议的标准字段映射如下：

| 原始字段 | 标准语义 | 第 1 条 | 第 2 条 | 合计 |
|---|---|---:|---:|---:|
| `inputOther` | `input_tokens`：普通/未缓存输入 token，不含下列缓存分项 | 1623 | 282 | 1905 |
| `output` | `output_tokens`：输出 token | 224 | 51 | 275 |
| `inputCacheRead` | `cache_read_tokens`：读取提示词缓存的输入 token | 缺失 | 1623 | 1623 |
| `inputCacheCreation` | `cache_creation_tokens`：创建提示词缓存的输入 token | 0 | 0 | 0 |
| 外层 `model` | 实际模型别名 | `kimi-code/k3.2-flash` | `kimi-code/k3.2-flash` | — |

原始记录摘录：

```json
{"type":"usage.record","agentId":"main","model":"kimi-code/k3.2-flash","usage":{"inputOther":1623,"output":224,"inputCacheCreation":0},"usageScope":"turn"}
{"type":"usage.record","agentId":"main","model":"kimi-code/k3.2-flash","usage":{"inputOther":282,"output":51,"inputCacheRead":1623,"inputCacheCreation":0},"usageScope":"turn"}
```

需要总输入量时，应按每条记录汇总 `inputOther + inputCacheRead + inputCacheCreation`，不能把 `inputOther` 当作包含缓存的总输入。原始记录中缺失的缓存字段应在解析结果中保留“缺失”事实；若汇总规则将缺失视为 0，应明确这是汇总规则，不回写伪造原始字段。

### 2.2 备用来源与限制

- 同一 `wire.jsonl` 的 `context.append_loop_event` 内还重复出现 `event.usage`，数值与对应 `usage.record` 相同。它只能作为文件内一致性检查和恢复备用，**不可与 `usage.record` 重复相加**。
- 当前版本的 `stream` 可作为事件、会话 ID 和完成状态来源，但不能作为本次 Run 的 token 备用来源。会话文件缺失或无法解析时，Run token 用量记为 `unavailable`，不从回复文本估算。
- 专用账号、严格顺序执行时可另存 `balance_delta` 用于账户级对账；它不是本次可验证的独立 Run token 来源，也不替代 `session_file`。
- 会话格式是版本相关格式，解析器应按 Kimi 版本固定并保存原始文件。主 Agent 和子 Agent 各有 `wire.jsonl`；有子 Agent 的 Run 需要汇总所有相关文件，不能只读 `agents/main/`。
- `usage` 没有金额、credit 或账户剩余额度。此次实际模型任务共观测到 3,803 个分项 token（1,905 `inputOther`、1,623 `inputCacheRead`、275 `output`，缓存创建为 0）；未读取账户前后余额，这些数值不等同于最终账单扣费。

## 3. Q1：`stream-json` 是否带 `usage`

**结论：** 在 Kimi 2.11.1、本次成功写文件场景中，stdout 不带 `usage`。用量位于会话文件的 `usage.record`，原始字段为 `inputOther`、`output`、`inputCacheRead`、`inputCacheCreation`。

**依据：** 第 1 次命令的 stdout 共 5 行，依次为：

1. `system.version`；
2. 带 `Write` 工具调用的 assistant 行；
3. 写文件 tool 结果；
4. 最终 assistant 文本；
5. `session.resume_hint`。

逐行 JSON 解析后递归检查没有 `usage`。同一会话的 `wire.jsonl` 第 15、22 行有第 2 节所列 `usage.record`。脱敏样本见 `tests/fixtures/kimi/2.11.1/stream-json-write-file.jsonl` 和 `session-write-file.jsonl`。

**置信度：已验证。** 结论范围是本机 2.11.1 和该场景，不外推为所有未来版本永远没有流式用量。

## 4. Q2：会话 ID 如何获取

**结论：** 从 `stream-json` stdout 末尾 `type == "session.resume_hint"` 行的 `session_id` 字段获取；同一行的 `command`/`content` 给出恢复命令。本次 stderr 为空，会话 ID 不需要从 stderr 提取。

脱敏后的记录为：

```json
{"role":"meta","type":"session.resume_hint","session_id":"00000000-0000-4000-8000-000000000001","command":"kimi -r 00000000-0000-4000-8000-000000000001","content":"To resume this session: kimi -r 00000000-0000-4000-8000-000000000001"}
```

**依据：** 第 1 次命令 stdout 最后一行；官方 `kimi` 命令文档也说明 `-p` 自动保存会话，stream-json 通过 `session.resume_hint` 输出 ID，之后可传给 `-S`/`--session`。

**置信度：已验证。**

## 5. Q3：会话记录位置及与会话 ID 的关系

**结论：** 默认数据根下路径规则为：

```text
<HOME>/.kimi-code/sessions/<workspaceId>/<sessionId>/
├── state.json
└── agents/
    └── main/
        └── wire.jsonl
```

`workspaceId` 是工作区 bucket；本次为 `wd_sandbox_0f21f0b3a74a`。目录名中的 `<sessionId>` 与 `session.resume_hint.session_id` 完全一致，`state.json` 的 `id` 也一致。主 Agent 完整通信和用量在 `agents/main/wire.jsonl`；子 Agent 位于同一 session 目录的其他 `agents/<id>/wire.jsonl`。

本次源路径脱敏后为：

```text
<HOME>/.kimi-code/sessions/wd_sandbox_0f21f0b3a74a/00000000-0000-4000-8000-000000000001/agents/main/wire.jsonl
```

**依据：** 运行后用 Q2 的真实 ID 定位到上述目录；`state.json` 的 `id`、工作目录和 prompt 与本次 Run 对应。官方 Data locations 文档给出 `sessions/<workspaceId>/<sessionId>/` 及 `agents/main/wire.jsonl` 规则，并说明 `session_index.jsonl` 的 `sessionId`、`sessionDir`、`workDir` 可用于索引。设置 `KIMI_CODE_HOME` 时，用该数据根替换 `<HOME>/.kimi-code`。

**置信度：已验证。**

## 6. Q4：非交互写文件权限与 D-04

**结论：** `kimi -p` 本身使用 `auto` 权限模式，常规写文件不需要也不接受额外的 `--yolo`；官方文档同时说明 `-p` 与 `--yolo`、`--auto` 冲突。权限边界必须由受控 agent 工具集、配置 deny 规则和平台沙箱共同提供。

**依据：**

- 第 1 次命令未传权限参数，成功写文件；会话 `permission.set_mode` 明确记录 `mode: "auto"`。
- 第 2 次命令传入 `--yolo`，退出码 1，stderr 为 `error: Cannot combine --prompt with --yolo.`，没有模型调用。
- 官方 `kimi` 命令文档的 Flag Conflict Rules 写明 `--prompt` 不能与 `--yolo`、`--auto`、`--plan` 组合，print mode 默认自动批准常规文件操作和 shell 命令，但配置中的 `deny` 规则仍生效。

**置信度：已验证。** `--auto` 的冲突来自同一官方规则，未再消耗一次调用重复验证。

### D-04 推荐

D-04 推荐命令行**不传** `--yolo` 或 `--auto`，使用：

```text
kimi -m <固定模型> -p <prompt> --output-format stream-json
     --agent-file <受控agent文件> --skills-dir <受控技能目录>
```

理由是 `-p` 已自动批准常规工具，追加参数只会使命令失败，不能形成更细粒度权限，更不能提供隔离。最小 agent 文件用 `tools`/`disallowedTools` 限制能力，受控配置用 `[[permission.rules]]` 的 `deny` 明确禁止越界命令和工具；工作区外独立 clone、路径审计以及必要时的独立 OS 用户/容器才承担隔离职责。不得把自动批准模式描述为安全沙箱。

## 7. Q5：屏蔽用户级技能、插件和 MCP

**结论：**

- `--skills-dir` **能替换**自动发现的用户级和项目级技能目录，可重复传入多个受控目录；传一个空目录可得到空的外部技能目录。
- `--agent-file` **只选择主 Agent 及其 prompt/工具集，不是全局清理开关**，不能据此声称用户插件或用户 MCP 被屏蔽。
- Kimi 专属的用户配置、技能、插件和 MCP 应通过每次 Run 使用新的 `KIMI_CODE_HOME` 隔离。通用 `~/.agents` 仍位于真实 OS home，因此仍需显式 `--skills-dir`；项目内 `.kimi-code/mcp.json` 也应通过干净基线审查和信任策略控制。

**依据：** 本机帮助文本和官方 Skills/Agents/Data locations 文档给出上述作用域。本次会话记录显示：

- `profile.bind.profileName == "a11-probe"`；
- `profile.bind.activeToolNames == ["Read", "Write"]`；
- `profile.bind.systemPrompt` 只有最小 agent 正文，没有技能目录或插件注入文本；
- `tools.settled` 只有 `Read`、`select_tools`、`Write`，没有 `mcp__...` 工具；
- `plugin.session_start.content` 为 `null`；
- `changeNotifier.snapshot.agentsMdFiles` 为空。

本机默认数据根在探查前没有用户 `skills/`、`plugins/` 或 `mcp.json`，所以本次是干净环境负例，不是用预置恶意/标记资源完成的正向屏蔽实验。

**置信度：文档推断。** 参数语义和本次有效结果已核对；“已安装用户插件/MCP 时仍被完全屏蔽”尚需 A-12 用标记资源做正向验证。

## 8. Q6：关闭记忆或索引类功能

**结论：** 2.11.1 的帮助和配置文档没有给出关闭所有会话持久化、长期记忆或代码索引的统一开关。每次 Run 使用全新 `KIMI_CODE_HOME`、启动新会话且不用 `-c`/`-S`，可避免读取旧会话和用户级跨项目状态；产物回收后删除该临时数据根。`KIMI_CODE_PERSISTENCE_MINIDB_READMODEL=0` 可关闭派生的 SQLite session read model，但不会关闭权威会话记录。

**依据：**

- Sessions/Data locations 文档明确每次会话保存 `session_index.jsonl`、`state.json` 和 `wire.jsonl`，派生 SQLite 索引可从权威会话数据重建。
- Environment variables 文档列出 `KIMI_CODE_PERSISTENCE_MINIDB_READMODEL`；`KIMI_CODE_SESSION_INDEX_WAL=0` 只关闭 WAL，不等于关闭索引。
- 本次实测即使是一次性 `-p`，仍生成完整会话目录，证明“非交互”不等于“无持久化”。
- `KIMI_DISABLE_TELEMETRY=1` 只关闭匿名遥测；`KIMI_CODE_BUILTIN_PRODUCT_SKILLS=0` 只关闭内置产品技能，二者都不能当作记忆开关。

**置信度：文档推断。** 新数据根隔离和 read-model 开关有官方依据；未发现一个可声明为“全部记忆/索引关闭”的选项，也未把会话文件删除宣传为运行时禁用。

## 9. A-12 可直接使用的干净会话检查方法

1. 为每次 Run 创建独立 `KIMI_CODE_HOME`，以安全方式提供登录状态；使用新沙箱、新会话、固定模型、受控 `--agent-file` 和空/受控 `--skills-dir`，不恢复旧会话。
2. Run 结束后定位该次 `agents/main/wire.jsonl`；有子 Agent 时同时检查其他 `agents/*/wire.jsonl`。以下检查覆盖每个相关文件，并按文件中的记录顺序处理。
3. 从 `profile.bind.activeToolNames` 取得 agent 工具 allowlist，并断言它与受控 agent 文件一致。对启动时的 `tools.settled` 以及每次 `llm.tools_snapshot`，断言实际工具名属于 `allowlist ∪ {select_tools}` 且不含 `mcp__`。`select_tools` 是运行时自带的按需加载器，不属于 agent allowlist，必须单独列为允许项；本次 `Read`、`Write` 样本因此应通过，不能把它误判为污染。
4. 将 `tool_select.initialized` 作为按需工具目录单独审计，记录每个工具的 `name`、`source`、`origin`，断言没有 `mcp__` 工具或正向控制使用的唯一标记。该目录可含尚未加载的内置工具，不能直接要求整个目录符合 agent allowlist；是否可加载由后续公告决定。
5. 按 wire 顺序扫描**全部** `context.append_message`，尤其是 `message.origin.kind == "injection"` 的消息，从消息文本中提取 `<tools_added>`/`<tools_removed>` 公告。以空集合开始，按公告顺序依次加入和移除工具名，折叠出每个时点及最终的按需可加载集合；断言这些公告和集合都不含 `mcp__` 工具、唯一标记或 allowlist 外工具。这样即使 MCP 工具只被延迟公告、从未调用，也会被发现。本次样本只有日期和权限模式注入，没有这两个公告，**公告的具体记录格式和折叠解析器尚未实测**；A-12 必须用第 8 步的正向控制先取得带公告的样本，再固定解析和断言，不能以本次空结果代替验证。
6. 断言 `plugin.session_start.content` 为 `null`。同时扫描 `profile.bind.systemPrompt` 和所有 `context.append_message`（不限于 injection），确认没有用户技能清单、`SKILL.md`/`<skill-loaded>` 内容、插件 section 或唯一标记；需要默认 prompt 时，检查 `${skills}`、`${plugin_sections}` 展开后的实际内容，而不只检查 agent 文件模板。
7. 检查 `changeNotifier.snapshot.agentsMdFiles` 和项目 `.kimi-code/mcp.json`，确认没有意外全局指令或项目 MCP；审计工具调用参数中的沙箱外路径。
8. 增加正向控制：准备带唯一标记技能、插件和 MCP 的 `marker-home`，以及干净的 `empty-home`。对照 Run 使用 `marker-home` 并允许相应资源加载，先证明 prompt/注入消息、按需工具目录、`<tools_added>`/`<tools_removed>` 公告或调用记录确实能看到标记，并借此确认公告格式和折叠规则；隔离 Run 改用 `empty-home`、受控 agent 文件和空/受控技能目录，再断言上述所有通道均无标记、`mcp__` 或 allowlist 外工具。技能、插件和 MCP 分别做对照，避免某一个参数掩盖其他通道。仅检查“当前机器本来就没有这些资源”不足以证明屏蔽能力。

## 10. 样本和自查

样本目录为 `tests/fixtures/kimi/`，版本目录为 `2.11.1/`。README 记录完整 prompt、命令、日期、脱敏规则和文件来源。

- `stream-json-write-file.jsonl`：5 行；
- `session-write-file.jsonl`：28 行，同一次 Run 的完整主 Agent `wire.jsonl`；
- 会话 ID 统一替换为 `00000000-0000-4000-8000-000000000001`；
- 两个 JSONL 文件所有非空行均重新解析成功；脱敏前后递归结构和非字符串值一致；两次 usage 数值逐项一致；
- 已按冻结的 key、Bearer、JWT、邮箱、主目录、Cookie 和 API key 禁止模式扫描全部样本文件，无命中；原始临时目录名和原会话 ID 也无残留。

## 11. 官方文档依据

- [`kimi` Command](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html)：print mode、stream-json、会话 ID、权限冲突和技能目录参数。
- [Data locations](https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/data-locations.html)：数据根、session 路径和文件格式。
- [Sessions and context](https://www.kimi.com/code/docs/en/kimi-code-cli/guides/sessions.html)：会话持久化和恢复。
- [Agent Skills](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/skills.html)：技能发现层级和 `--skills-dir` 替换语义。
- [Agents and Sub-Agents](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/agents.html)：agent 文件作用域、prompt 和工具集。
- [Model Context Protocol](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/mcp.html)：用户/项目 MCP 和工具命名。
- [Plugins](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/plugins.html)：插件的用户级安装和 prompt/MCP 注入。
- [Environment variables](https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/env-vars.html)：数据根、遥测、内置技能和 session read model 开关。
