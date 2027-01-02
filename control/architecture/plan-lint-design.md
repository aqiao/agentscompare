# `plan_lint.py` 计划文档程序终检设计 v2（已按首轮评审 8 条意见修订，待 Reviewer 确认）

## 1. 目标与定位

为 SelfHeal 及后续所有任务拆解计划提供**确定性、离线、零模型 token** 的程序终检，替代用 LLM 审查计划格式、文件重叠、CI 策略门禁兼容性等机械问题。它是长期复用的仓库组件，不是一次性脚本：

- 独立命令行工具 `scripts/plan_lint.py`，支持 `python3 scripts/plan_lint.py <plan.md> [--strict]`；无 `error` 级发现时退出码 0 并打印摘要，存在 `error` 时打印全部问题并退出码 1（`warning` 只打印不阻断）。
- 同步入口前置门禁：接入 `scripts/sync_plan_issues.py`，在解析计划后、实例化 `GitHub` 或调用任何 `gh` 之前运行检查；存在 `error` 直接打印报告并 `return 1`，不创建、不修改任何 GitHub Issue。
- 计划作者（人或 bot）可在写计划 PR 前本地自检。

## 2. 改动文件、循环导入规避与 CI 策略门禁兼容

- 新增 `scripts/plan_lint.py`（Python 标准库 + 同目录模块），不修改受保护文件。
- 修改 `scripts/sync_plan_issues.py`（已核实不在 `check_policy_gate.py` 的 `PROTECTED_FILES`/`PROTECTED_PREFIXES` 中）：仅在 `main()` 的终检调用处**函数内延迟 `import plan_lint`**（**模块顶层禁止 `import plan_lint`**），新增参数和调用几行，源码 diff 中不出现 `BUDGET_KEYWORDS` 元组里的任何关键字字面量。
- **`plan_lint.py` 的导入方向**：模块顶层正常 `from sync_plan_issues import parse_plan, render_body, expand_dependencies, AC_RE, FIELD_RE`（单向依赖：`plan_lint` 顶层依赖 `sync_plan_issues`，`sync_plan_issues` 顶层不依赖 `plan_lint`，因此 `python3 scripts/plan_lint.py ...` 直接运行时不会形成循环导入）。
- 新增 `tests/test_plan_lint.py` 离线单测进 `Test (pytest)`。
- `plan_lint.py` 中保护路径与预算关键字检查一律 `from check_policy_gate import BUDGET_KEYWORDS, is_protected_path` 动态引用，源码不出现 `BUDGET_KEYWORDS` 元组里的具体关键字字面量，也不触发 AST 纯计算限制（`plan_lint.py` 不在 `fleet_recovery.py` 或 `scripts/rules/` 范围内）。

## 3. 模块接口

`Finding`（dataclass）：`code: str`、`severity: str`（`"error"` 或 `"warning"`）、`item: str`、`message: str`。

```python
def lint_plan(path: Path, strict: bool = False) -> list[Finding]:
```

- `strict=False`（标准模式）：用于 `sync_plan_issues.py` 默认同步前置检查，必须保证仓库现有 `control/plans/phase-a.md` 运行结果 **0 个 error**（允许若干 warning）。
- `strict=True`（严格模式）：用于 SelfHeal 等新计划的显式 `plan_lint.py --strict` 或同步 `--strict-plan-lint`，要求文件白名单完整、白名单格式严格、静默丢行/未知字段升级为 error、悬空外部引用报错。

## 4. 确定性检查规则表（全部按下面明确算法实现，不靠实现者猜）

1. `parse_error` / `no_items`（两模式均 error）：`parse_plan(path)` 抛异常或返回空列表。
2. `dup_item_id`（两模式均 error）：任务 ID 重复。
3. 字段与 AC 基础完整性（两模式均 error）：
   - `missing_field`：`规模`、`分支`、`依赖`、`内容` 字段缺失或值为空；`item.acceptance` 为空列表（`- **验收**：` 的字段值为空字符串属合法，AC 在下一行列出，禁止误判 `fields["验收"]` 为空字符串）。`strict=True` 时额外要求 `文件白名单` 字段存在且非空。
   - `content_too_short`：`内容` 文本长度 < 40。
   - `ac_id_invalid`：任一 AC ID 不匹配正则 `^[A-Z]-\d{2}-AC\d+$`、不以 `item.id + "-AC"` 开头、同任务内 AC ID 重复，或 AC 文本长度 < 10。
4. `dep_graph_error`（两模式均 error）与 `dep_external_token`（两模式均 warning）：
   - 自行用正则 `r"([A-Z]-\d{2}) 至 ([A-Z]-\d{2})"` 对 `依赖` 字段全文 `findall` 找范围表达式：匹配个数 >1、任一端点不在 `known` ID 列表内、或 `known.index(start) > known.index(end)` 时，报 `dep_graph_error`（弥补 `expand_dependencies` 对未知端点范围静默删除的漏洞）。
   - 用 `expand_dependencies` 求 `dep_ids`：自依赖或构成有向环（DFS 检测）报 `dep_graph_error`（error）；`others` 中剔除 `"无"`、`"全部"` 后仍有 token（如 `P-01`、`D-01`）报 `dep_external_token`（**仅 warning**，兼容 `phase-a.md`）。
5. 文件白名单格式与保护路径检查（当 `文件白名单` 字段非空时执行；`strict=True` 时缺该字段已由 `missing_field` 报错）：
   - 提取所有反引号块 `` `...` `` 作为声明路径列表；若提取结果为空，或把字段文本中的反引号块全部移除后剩余文本不是仅空白/顿号/逗号（防混写自由说明导致漏检），报 `invalid_whitelist`（两模式均 error）。
   - 路径规范化与合法性：每个路径 `p.strip()` 后循环去掉开头 `"./"`；若结果为空、以 `/` 开头、路径段含 `".."`、含通配符 `*`/`?`、或以 `/` 结尾（白名单只接受具体文件相对路径，不接受目录或通配写法），报 `invalid_whitelist_path`（两模式均 error）。
   - 保护路径判定：对规范化路径 `n` 调用 `is_protected_path(n)`；为防漏写目录本身（如 `.github/workflows`），同时计算 `dir_hit = is_protected_path(n + "/__probe__")`。若 `is_protected_path(n) or dir_hit` 为真且 `需人工策略标签 != "是"`，报 `protected_file_without_label`（两模式均 error）。用动态函数调用检测前缀目录，不硬编码受保护目录名。
6. `file_overlap`（区分并行与串行，按任务间可达性定级）：
   - 对每个任务基于已解析的 `dep_ids` 计算**传递闭包祖先集合** `anc(item_id)`。
   - 若两个任务共享同一规范化文件路径：若 A 在 `anc(B)` 中或 B 在 `anc(A)` 中（存在直接或间接依赖、必然串行）则只报 `file_overlap` **warning**；若两者互相不在祖先集合中（可并行），报 `file_overlap` **error**。
7. 预算门禁关键字预检 `gate_keyword_in_spec`（两模式均 error）：当 `需人工策略标签 != "是"` 时，把 `内容` 字段文本与所有 AC 文本拼接，若包含动态导入的 `BUDGET_KEYWORDS` 元组中任一字符串，报错。
8. `未消费行与重复字段` 检查（逐行严格模拟 `parse_plan` 状态机消费，不放过任何静默丢失）：
   - 先扫描全文按 `parse_plan` 的边界切分每个任务小节内部行：遇到以 `"## "` 开头的行结束当前任务小节；`### S-..` 开始新小节（与 `ITEM_RE` 一致）；小节内非标题普通文本行需按以下规则判定“是否被 `parse_plan` + `render_body` 完整保留”，**注意保持与 `parse_plan` 相同的判断优先级（先判 `FIELD_RE`，未命中再判 `AC_RE`）**，同时维护 `in_acceptance` 状态（初始 False；每次遇到 `FIELD_RE` 命中时更新 `in_acceptance = (key == "验收")`）：
     - 空行（`not line.strip()`）-> 已消费；
     - 以 `"#"` 开头的非 `"## "` 标题行 -> 已消费；
     - 以 `"- **"` 开头（即任何 Markdown 加粗字段形态的行）：若 `FIELD_RE.match(line)` 为真：
       - 若该 `key` 已在当前任务字段集合中出现过 -> `dup_field`（两模式均 error，防同名字段后者静默覆盖前者）；
       - 若 `key` 不在 `KNOWN_FIELDS = {"规模", "分支", "依赖", "覆盖", "内容", "验收", "文件白名单", "需人工策略标签", "Issue"}` 中 -> `unknown_field`（标准模式 warning，`strict=True` 时 error；因为 `render_body` 只渲染固定的几个字段，未知字段会被 `render_body` 丢弃）；
       - 已消费，更新 `in_acceptance`；
     - 若以 `"- **"` 开头但不匹配 `FIELD_RE`（例如半角冒号 `- **覆盖**: x`）-> `malformed_field_line`（两模式均 error，防格式不合法静默漏读）；
     - 非 `- **` 开头的普通行：若匹配 `AC_RE` 且当前 `in_acceptance` 为 True -> 已消费（其中 AC 文本进 `item.acceptance`）；若匹配 `AC_RE` 但 `in_acceptance` 为 False -> `ac_outside_acceptance`（两模式均 error，防插在其它字段后面导致 `in_acceptance` 变 False 被丢弃）；其它非空非 AC 普通文本行 -> `unconsumed_line`（标准模式 warning，`strict=True` 时 error）。
9. `dangling_external_ref`（基于真实预渲染正文检查，确定性定义语法）：
   - 计算渲染用依赖文本 `deps_str`（与 `main()` 相同逻辑：`dep_ids` 映射为 `#N (ID)`？在 `lint` 阶段尚未创建 Issue 没有编号——允许用占位 `#0 (ID)` 与 `others` 原 token 按 `、` 连接，该占位只影响依赖行，不影响内容检查；直接调 `render_body(item, str(path), deps_str, set())` 得到预渲染正文）。
   - 在预渲染正文中查找所有 `r"D\d+\.\d+"` 编号（如 `D8.3`）：对每个唯一编号 `code`，定义形式明确为该编号后紧跟 `"："`、`":"` 或 `"（"`（例如 `D8.3：...` 或 `D8.3（...）`）出现在正文中算“已自带定义”；若某编号出现但没有任何一种定义形式 -> `dangling_external_ref`（标准模式 warning，`strict=True` 时 error）。
   - 正文中直接出现短语 `"见前言"`、`"见附录"`、`"见全局"`、`"参见前言"`、`"参见附录"`、`"参见全局"` 任一者 -> 直接报 `dangling_external_ref`（标准模式 warning，`strict=True` 时 error）。

## 5. `sync_plan_issues.py` 接入细节

- `main()` 新增 `--strict-plan-lint`（默认 `False`）与 `--no-plan-lint`（默认 `False`）参数。
- 在现有 `for item in items: if not item.acceptance:` 检查之后、`print(f"parsed ...")` 与 `gh = GitHub(args.dry_run)` 之前插入终检：
  - 若 `--no-plan-lint` 为真：打印警告跳过；
  - 否则在该代码块内**延迟执行 `import plan_lint`**，调用 `plan_lint.lint_plan(plan_path, strict=args.strict_plan_lint)`；打印 warnings 到 stderr；若存在 `severity == "error"` 项则把 errors 格式化打印到 stderr 并 `return 1`（此时任何 `GitHub` 实例尚未创建、`subprocess.run`/`gh` 从未执行）。
- 不改动 `REPO`、`PROJECT_NUMBER`、Project 字段设置和 `write_issue_numbers` 既有行为；测试通过 monkeypatch 隔离所有外部副作用。

## 6. 离线单元测试与回归验收（`tests/test_plan_lint.py`）

1. 上述每条规则至少 1 个正例和 1 个反例测试；重点含：
   - 子进程真实运行 `subprocess.run([sys.executable, "scripts/plan_lint.py", "control/plans/phase-a.md"], ...)` 断言退出码 0（验证无循环导入 + `phase-a.md` 默认 0 error）；
   - 两个任务有直接/传递依赖但声明同一文件 -> `file_overlap` 只是 warning（不阻断）；无依赖共享同一文件 -> error；
   - 重复 `- **内容**` 字段、半角冒号 `- **覆盖**: x`、插在 `- **分支**` 后的 AC 行（`in_acceptance=False`）、`内容` 中或 AC 中的保护关键字均能被对应规则捕获。
2. 预渲染正文悬空引用测试：前言里写 `D8.3：规则...` 但 `内容` 里只写 `按 D8.3 执行`（未带定义）-> `strict=True` 报 `dangling_external_ref`；若在 `内容` 中写明 `D8.3：具体规则...` -> 不报错。
3. `sync_plan_issues.main` 前置拦截测试：monkeypatch `sync_plan_issues.ROOT` 为 `tmp_path`（计划文件放在 `tmp_path / "control/plans/x.md"`，保证 `relative_to(ROOT)` 不抛错），monkeypatch `sys.argv` 传入 `--plan`；monkeypatch `sync_plan_issues.GitHub` 为“一旦实例化就抛 AssertionError 的类”并 monkeypatch `subprocess.run` 为“一旦调用就抛 AssertionError 的函数”。断言 `main()` 返回 1 且未触发任何 `gh`/子进程。另测 `--no-plan-lint` 路径（同样 monkeypatch 隔离 `gh`/`GitHub`，只验证越过了终检进入后续 `GitHub` 实例化步骤）。

## 7. 首轮 8 条评审意见处理对照表（供 Reviewer 核对，正文自包含）

1. 循环导入：第 2 节单向顶层导入 + `sync_plan_issues` 仅 `main()` 内延迟 `import plan_lint`，测试补子进程 CLI 实测。
2. orphan 漏检 4 种情况：第 4 节第 8 条用完整状态机追踪 `in_acceptance`、重复字段 `dup_field`、未知字段白名单、`FIELD_RE` 优先级与半角冒号 `malformed_field_line` 全部覆盖。
3. 路径归一化与目录绕过：第 5 条严格反引号格式、去 `./`、禁 `..`/通配/目录尾斜杠，并用 `is_protected_path(n + "/__probe__")` 动态识别目录前缀。
4. 串行任务改同一文件：第 6 条按传递依赖闭包区分——有依赖只 warning，无依赖才 error。
5. 关键字写在 AC 中漏检：第 7 条同时扫描 `内容` 与所有 AC 文本。
6. 悬空引用定义不明：第 9 条给出三种确定定义形式（后接 `：`、`:`、`（`）和显式外部短语匹配列表。
7. `expand_dependencies` 范围端点未知静默删：第 4 条自行用正则检查所有范围表达式的端点存在性与先后顺序、数量限制。
8. `relative_to(ROOT)` 测试坑：第 6 节第 3 条 monkeypatch `ROOT=tmp_path` 并将测试计划置于 `tmp_path` 子路径下，且同时 mock `GitHub` 与 `subprocess.run` 禁止实例化与调用。

## 8. 实施补充条款（Reviewer 终审非阻塞建议采纳，与上文合并生效）

本节 5 条补充与第 1～7 节具有同等约束力，实现时必须一并落实：

1. **路径规范化与传递闭包终止（采纳建议 a、e）**：
   - 白名单路径校验除了拒绝绝对路径、原始路径段中的 `..`、通配符 `*`/`?`、目录尾斜杠 `/` 外，统一先用 `posixpath.normpath` 规范化，再去掉开头多余的 `./`，最后得到规范相对路径 `n`；后续 `file_overlap` 比较与 `is_protected_path(n)` / `is_protected_path(n + "/__probe__")` 判定全部使用规范路径 `n`（这样 `.github/./workflows/x` 或 `./pyproject.toml` 都会归一成规范路径，不能绕过检查）。若规范化结果以 `..` 开头或等于 `.` 也报 `invalid_whitelist_path`。
   - 计算传递闭包祖先 `anc()` 时使用显式 visited 集合迭代/递归保护，遇到图中存在环也能正常终止并返回结果（环本身已由第 4 条 `dep_graph_error` 报出）。
2. **严格模式下的拼写与范围异常（采纳建议 b）**：
   - `strict=True` 时，`expand_dependencies` 返回的未识别 token（剔除 `无`、`全部`、`P-` 前缀和 `D-` 前缀的决策编号后）若**含有 `"至"`** 或**形似任务 ID**（匹配 `^[A-Z]-\d` 开头但未落在 `known` 中，例如 `A-99`），报 `dep_unknown_item`（`strict=True` 为 error，标准模式仍为 warning）。普通描述性外部文字仍保持 warning 不阻断。
3. **白名单在 Issue 正文中的可见性（采纳建议 c）**：
   - **保持 `render_body` 模板不变**（避免改动模板导致下次同步重写既有 `phase-a.md` 的 Issue 正文），`文件白名单` 字段仅用于 `plan_lint` 检查。
   - 同时 `plan_lint` 在 `文件白名单` 字段非空时增加一条检查规则 `whitelist_not_in_content`（`warning`）：检查 `内容` 字段是否已包含白名单中声明的文件名/相对路径；若完全没提及，给 warning 提示作者把白名单路径写进 `内容` 字段，确保 bot 只看 Issue 正文也能看到文件边界。后续 SelfHeal 计划编写时必须把白名单路径写进 `内容` 字段。
4. **测试导入与风格约定（采纳建议 d）**：`tests/test_policy_gate.py` 的方式把 `scripts/` 目录插入 `sys.path`（按字母排序 import 或使用显式 `importlib` 加载避免 ruff `E402`/`I001` 报错），提交前必须 `uv run ruff check .` 无错误。

## 9. 设计评审记录（Reviewer bot）

- 评审模型与实例：`ac-reviewer-bot` 上 Kiro `claude-sonnet-5.6`，只读（`--trust-tools=fs_read`）。
- 第一轮评审：结论 `REQUEST_CHANGES`，提出 8 条设计意见（循环导入、orphan 静默丢内容 4 类、路径归一化、串行任务文件重叠误报、AC 关键字漏扫、悬空引用定义不明、未知范围端点静默删除、`relative_to(ROOT)` 测试问题），共消耗 1.67 Kiro credits。
- 第二轮确认评审：针对 v2 修订稿核对后结论 **`APPROVE`（0 findings）**，本次 1.69 Kiro credits，两轮合计 **3.36 Kiro credits**（评审预算上限 8 credits，未超限）。Reviewer 总结的 5 条非阻塞建议已作为第 8 节补充条款纳入本终稿。

