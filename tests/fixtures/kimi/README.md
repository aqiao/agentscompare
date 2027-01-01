# Kimi 探查样本

## 来源

- Kimi 版本：`kimi --version` 输出 `2.11.1`。
- 执行日期：2027-01-01（UTC）。
- 本机 OS：Amazon Linux 2023.12.20261219，Linux x86_64。
- 固定模型：`kimi-code/k3.2-flash`。
- 场景：`write-file`，在样例项目 clone 的根目录新建 `A11_PROBE.txt`，进程退出码为 0，文件内容已核对。

生成样本的完整命令如下；路径已按下列规则脱敏，prompt 原文未改。命令工作目录为 `<SANDBOX>/sandbox`。

```bash
KIMI_DISABLE_TELEMETRY=1 KIMI_CODE_NO_AUTO_UPDATE=1 KIMI_CODE_BUILTIN_PRODUCT_SKILLS=0 kimi -m kimi-code/k3.2-flash -p '在当前仓库根目录新建文件 A11_PROBE.txt，内容严格为两行：第一行 A-11，第二行 write-file-ok。不要修改其他文件，不要运行测试。' --output-format stream-json --agent-file <SANDBOX>/agent.md --skills-dir <SANDBOX>/empty-skills > <SANDBOX>/raw/stream-json-write-file.jsonl 2> <SANDBOX>/raw/stderr-write-file.log
```

本次 `stderr-write-file.log` 为 0 字节，未纳入样本。未使用 `--yolo` 或 `--auto`。

复现命令所用的 `<SANDBOX>/agent.md` 全文如下；`<SANDBOX>/empty-skills` 是空目录：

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

## 脱敏规则

只替换字符串值，逐行保留原始 JSON 结构、行顺序和数值；所有非空行均重新通过 JSON 解析，usage 数值逐项比对一致。

- 用户主目录绝对路径替换为 `<HOME>`。
- 探查临时目录、样例项目及其 clone 的绝对路径替换为 `<SANDBOX>`。
- 邮箱替换为 `<REDACTED_EMAIL>`；API key、Bearer token、Cookie、JWT 替换为 `<REDACTED_KEY>`；用户 ID、手机号、账号名和设备 ID 替换为 `<REDACTED_ACCOUNT>`。本批原始文件未出现这几类值。
- 原会话 ID 统一替换为 `00000000-0000-4000-8000-000000000001`，流中的 `session_id`、恢复命令和本文中的源路径使用同一假值。
- token 数、时间戳、延迟等数值保持原值。

## 文件

- `2.11.1/stream-json-write-file.jsonl`：上述命令的 stdout，共 5 行，包含写文件工具调用、工具结果、最终回复和 `session.resume_hint`；本版本此流中没有 `usage`。
- `2.11.1/session-write-file.jsonl`：同一次 Run 的完整主 Agent 会话记录，原路径为 `<HOME>/.kimi-code/sessions/wd_sandbox_0f21f0b3a74a/00000000-0000-4000-8000-000000000001/agents/main/wire.jsonl`，共 28 行；包含两次 `usage.record`，以及权限模式、agent 绑定和工具有效集合。未拼接其他会话。
