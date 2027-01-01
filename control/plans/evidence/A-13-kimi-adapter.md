# A-13-AC2：真实 Kimi 样例 Task 执行证据

| 项目 | 结果 |
|---|---|
| 执行日期 | 2027-01-01（UTC） |
| Kimi 版本 | `kimi --version` 原样输出 `2.11.1` |
| OS | Amazon Linux 2023.12.20261219，Linux x86_64，内核 `6.18.65-135.196.amzn2023.x86_64` |
| 样例项目 | `projects/sample-duration`，基线 `7947fd3ca633958237118a1cbe32c3843af780ed` |
| 样例 Task | `T1-parse-duration` 版本 1 |
| 默认固定模型 | `kimi-code/k3.2-flash` |
| 真实 Kimi 调用 | 2 次：默认模型 1 次，不存在模型 1 次 |

## 1. 执行命令

以下命令均从仓库根目录执行，使用默认 `.runtime/` 和工作区外沙箱。命令本身不含本机绝对路径或凭据。

```bash
uv run python scripts/kimi_sample_run.py --yes
uv run python scripts/kimi_sample_run.py --yes --model kimi-code/does-not-exist
```

脚本先通过 `scripts/make_sample_project.py` 生成或复用样例仓库，登记项目并导入 `tests/fixtures/sample-requirements/sample-duration.yaml`，批准第一个 Task。两次执行复用了同一 Requirement 和 Task，分别创建独立 Run。脚本输出版本、会话 ID、配置哈希、退出码和产物清单；每个产物同时核对文件 SHA-256、字节数及 `artifact` 表登记。

## 2. 默认模型 Run

Run 记录中的相关字段如下：

| 字段 | 值 |
|---|---|
| `run_id` | `run_71e5855a6f964ede98c7e78e6b8963c2` |
| `status` | `succeeded` |
| `exit_reason` | `agent_exited` |
| `exit_code` | `0` |
| `delivery` | `confirmed` |
| `native_status` | `completed` |
| `agent_version` | `2.11.1` |
| `agent_session_id` | `session_af7ec131-3aed-4dfb-9fdb-da7d4e1920a7` |
| `effective_config_hash` | `sha256:df3cbd6364ad41361584a6e5eb5f255f1fefbdcac21d3b9b4cf40a05868daaed` |

`raw-events.jsonl`、`events.jsonl`、`stdout.log`、`stderr.log` 均存在并已在 `artifact` 表登记。`agent_version` 和 `agent_session_id` 均非空，满足 A-13-AC2。`changed-files.json` 记录本次 Task 修改了 `sample_duration/__init__.py` 和 `tests/test_package.py`；此记录只证明 Agent 实际执行并产生变更，不作质量判断。

`runs/run_71e5855a6f964ede98c7e78e6b8963c2/` 的完整产物清单：

| 产物 | 类型 | 字节数 | SHA-256 |
|---|---|---:|---|
| `changed-files.json` | `result` | 231 | `db54a04676b3bcc3ff6c8938cee4fb1cd4db836e99284bf88d72413cea4c5f2c` |
| `config.json` | `config` | 910 | `a3ff739dd4183bb6d4349ec73d1a91f3061e41cd985c76cab65f1904c69f98ef` |
| `events.jsonl` | `events` | 10366 | `1b8884a8f5470b284a94e1e9ad3c90fbfa971fb4681c2186b74984b2e0c09d29` |
| `exit.json` | `result` | 165 | `ceb887830aef283e571952f4c6df56599dff82cb41e8dda2cb70f9cee2ee3113` |
| `process.json` | `result` | 1563 | `887dfb282dbf7da5123ecb9523cfa10638d78b095bca5d6be9f32c88c47eadba` |
| `raw-events.jsonl` | `raw_log` | 6754 | `f0175a7d5469c9483b8567ae069c8a1d4a97d09721bf16ec525dce0122ecbc11` |
| `stderr.log` | `raw_log` | 0 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| `stdout.log` | `raw_log` | 6754 | `f0175a7d5469c9483b8567ae069c8a1d4a97d09721bf16ec525dce0122ecbc11` |

以上 8 项的 `registered` 和 `registration_matches` 均为 `true`。

## 3. 不存在模型 Run（A-13-AC3 真实补充证据）

Run 记录中的相关字段如下：

| 字段 | 值 |
|---|---|
| `run_id` | `run_200223897c55485c8c9ac5046f976c4f` |
| `requested_model` | `kimi-code/does-not-exist` |
| `status` | `failed` |
| `exit_reason` | `agent_exited` |
| `exit_code` | `1` |
| `delivery` | `not_sent` |
| `native_status` | `failed` |
| `agent_version` | `2.11.1` |
| `agent_session_id` | `null` |
| `effective_config_hash` | `sha256:bd6603fbfd1b7d2aae733d1a61c9d8edc073c6168de9a81eb50c49aea5bce1c4` |

`runs/run_200223897c55485c8c9ac5046f976c4f/` 的完整产物清单：

| 产物 | 类型 | 字节数 | SHA-256 |
|---|---|---:|---|
| `changed-files.json` | `result` | 79 | `0b56fda36e3a0512081af5149b0b5f4974afd4528cb3fd43b0963fbea4c4e61a` |
| `config.json` | `config` | 914 | `2dbef5a95a500da661beb4833d03c03a4242d90dd85a4a394a59a9a744a10959` |
| `events.jsonl` | `events` | 273 | `0ab9deb11de7a91538b9e2457599d9d583b536c3b756b32f69399f8c5ec2d2a7` |
| `exit.json` | `result` | 165 | `19d9e5914f66f95f8b9079a57234fa99bd17566bd78a9eac5668ac597ab150d9` |
| `process.json` | `result` | 1567 | `303fe111db478ec17f80449f37b9b4ea0ef29295108952179859dd6714f5eb51` |
| `raw-events.jsonl` | `raw_log` | 59 | `455c107e937fed0bc8ad432d94d0a9dd9942fc079c187178e02ecb886f2e4b9d` |
| `stderr.log` | `raw_log` | 221 | `8d62e2f530f1e270934b6ab391aa9c49237de5ef15a635ed976babab9bfe384d` |
| `stdout.log` | `raw_log` | 59 | `455c107e937fed0bc8ad432d94d0a9dd9942fc079c187178e02ecb886f2e4b9d` |

以上 8 项的 `registered` 和 `registration_matches` 均为 `true`。

`stderr.log` 的实际内容如下，仅按 `tests/fixtures/kimi/README.md` 的规则将沙箱绝对路径替换为 `<SANDBOX>`：

```text
error: failed to run prompt: Model "kimi-code/does-not-exist" is not configured in config.toml.
See log: <SANDBOX>/adapter/kimi-home/logs/kimi-code.log
```

实际退出码为 1。`stdout.log` 只有一行 `role=meta`、`type=system.version` 的版本事件，没有 `role=assistant` 或 `role=tool` 的行，也没有 `session.resume_hint`。因此实际行为与 Adapter 的 `model_unavailable` 判定条件完全一致；`native_error` 以 `model_unavailable: ` 开头并保存了上述 stderr。无需向 kimi-adapter 负责人反馈判定差异。

## 4. 结论

默认模型的真实 Run 已产生并登记完整原始事件、标准事件和 stdout/stderr 日志，Run 中冻结了 Kimi 版本并回收了非空会话 ID，A-13-AC2 通过。指定不存在模型的真实 Run 结束为 `failed`，stderr 错误信息完整保留，退出码和输出形态支持现有 `model_unavailable` 映射，可作为 A-13-AC3 的真实补充证据。
