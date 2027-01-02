"""Pure helpers for deduplicated, rate-limited automatic bug issues."""

from __future__ import annotations

import copy
import hashlib
import re

AUTO_LABEL = "fleet-bugfix"
FINGERPRINT_MARKER = "<!-- fleet-bug-fingerprint: {fingerprint} -->"
HOUR_SECONDS = 3600
MAX_SNIPPET_CHARS = 1500
MAX_TITLE_CHARS = 90

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
    r"-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_TOKEN_RES = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gh[os]_[A-Za-z0-9]{20,}"),
)
_ISO_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_TMP_PATH_RE = re.compile(r"/tmp/[A-Za-z0-9_.-]+")
_HEX_HASH_RE = re.compile(r"\b[0-9a-fA-F]{7,}\b")
_WHITESPACE_RE = re.compile(r"\s+")
_FINGERPRINT_RE = re.compile(
    r"<!--\s*fleet-bug-fingerprint:\s*([0-9a-f]{16})\s*-->"
)
_BACKTICK_RUN_RE = re.compile(r"`+")


def redact_secrets(text: str) -> str:
    """Redact supported GitHub tokens and PEM private key blocks."""
    redacted = _PEM_PRIVATE_KEY_RE.sub("<REDACTED_KEY>", text)
    for token_re in _TOKEN_RES:
        redacted = token_re.sub("<REDACTED_TOKEN>", redacted)
    return redacted


def normalize_error(text: str) -> str:
    """Remove variable timestamps, temporary paths, hashes, and whitespace."""
    normalized = _ISO_TIMESTAMP_RE.sub("<TS>", text)
    normalized = _TMP_PATH_RE.sub("<TMP>", normalized)
    normalized = _HEX_HASH_RE.sub("<SHA>", normalized)
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def compute_fingerprint(category: str, error_text: str, stage: str = "") -> str:
    """Compute a stable 16-character fingerprint for an error."""
    normalized = normalize_error(error_text)
    source = f"{category}|{stage}|{normalized}"
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


def parse_open_issue_fingerprints(open_issues: list[dict]) -> dict[str, int]:
    """Map the first fingerprint marker in each open issue to its number."""
    fingerprints: dict[str, int] = {}
    for issue in open_issues:
        body = issue.get("body")
        if not isinstance(body, str):
            continue
        match = _FINGERPRINT_RE.search(body)
        if match is None:
            continue
        fingerprint = match.group(1)
        if fingerprint not in fingerprints:
            fingerprints[fingerprint] = int(issue["number"])
    return fingerprints


def _decision(
    action: str,
    reason: str,
    issue_number: int | None = None,
    comment_after_seconds: float | None = None,
) -> dict:
    return {
        "action": action,
        "reason": reason,
        "issue_number": issue_number,
        "comment_after_seconds": comment_after_seconds,
    }


def _has_auto_label(issue: dict) -> bool:
    labels = issue.get("labels") or []
    for label in labels:
        if isinstance(label, str) and label == AUTO_LABEL:
            return True
        if isinstance(label, dict) and label.get("name") == AUTO_LABEL:
            return True
    return False


def decide_action(
    fingerprint: str,
    open_issues: list[dict],
    recent_create_timestamps: list[float],
    now_ts: float,
    last_comment_ts: float | None = None,
    max_open_auto_issues: int = 1,
    max_new_per_hour: int = 2,
    comment_cooldown_seconds: float = 1800.0,
) -> dict:
    """Choose whether to comment, create, or skip without external effects."""
    existing = parse_open_issue_fingerprints(open_issues)
    issue_number = existing.get(fingerprint)
    if issue_number is not None:
        if (
            last_comment_ts is not None
            and now_ts - last_comment_ts < comment_cooldown_seconds
        ):
            remaining = comment_cooldown_seconds - (now_ts - last_comment_ts)
            return _decision(
                "skip",
                "cooldown：同指纹 Issue 的评论仍在冷却期",
                issue_number,
                float(remaining),
            )
        return _decision(
            "comment_existing",
            "duplicate：已存在同指纹的 open Issue，追加评论而不新建",
            issue_number,
        )

    auto_issue_count = sum(1 for issue in open_issues if _has_auto_label(issue))
    if auto_issue_count >= max_open_auto_issues:
        return _decision(
            "skip",
            "open_limit：在途自动修复 Issue 已达上限",
        )

    recent_count = sum(
        1
        for timestamp in recent_create_timestamps
        if 0 <= now_ts - timestamp < HOUR_SECONDS
    )
    if recent_count >= max_new_per_hour:
        return _decision(
            "skip",
            "hourly_limit：每小时新建配额已用完",
        )
    return _decision("create_new", "new_fingerprint：可以创建新的自动修复 Issue")


def _truncate_title(title: str) -> str:
    if len(title) <= MAX_TITLE_CHARS:
        return title
    return title[: MAX_TITLE_CHARS - 1].rstrip() + "…"


def _clean_metadata(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", redact_secrets(text)).strip()


def _markdown_code_block(text: str) -> str:
    runs = _BACKTICK_RUN_RE.findall(text)
    longest_run = max((len(run) for run in runs), default=0)
    fence = "`" * max(3, longest_run + 1)
    return f"{fence}text\n{text}\n{fence}"


def build_issue_payload(
    category: str,
    stage: str,
    error_text: str,
    fingerprint: str,
    sample_tail: str = "",
    occurrences: int = 1,
    release_id: str = "",
    allowed_files: list[str] | None = None,
) -> dict:
    """Build a redacted standard issue payload for an automatic bug fix."""
    clean_category = _clean_metadata(category)
    clean_stage = _clean_metadata(stage)
    clean_release_id = _clean_metadata(release_id)
    redacted_error = redact_secrets(error_text)
    summary = next(
        (line.strip() for line in redacted_error.splitlines() if line.strip()),
        "",
    )
    summary = _WHITESPACE_RE.sub(" ", summary)
    title = _truncate_title(
        f"[AutoFix] {clean_category}/{clean_stage or '-'}: {summary}"
    )
    error_snippet = redacted_error[:MAX_SNIPPET_CHARS]
    tail_snippet = redact_secrets(sample_tail)[:MAX_SNIPPET_CHARS]
    error_block = _markdown_code_block(error_snippet)
    tail_block = _markdown_code_block(tail_snippet or "无")

    if allowed_files is None:
        allowed_files_text = "默认只允许修改非保护的业务/规则代码文件。"
    else:
        files = "\n".join(f"- `{path}`" for path in allowed_files) or "- 无"
        allowed_files_text = "只允许修改以下文件：\n" + files

    marker = FINGERPRINT_MARKER.format(fingerprint=fingerprint)
    body = f"""{marker}

## 错误信息

- 错误分类：{clean_category}
- 阶段：{clean_stage or '-'}
- Release：{clean_release_id or '-'}
- 出现次数：{occurrences}

### 错误摘要

{error_block}

### 日志样本尾部

{tail_block}

## 改动范围

{allowed_files_text}

禁止修改预算保护配置；禁止修改 `.github/workflows/`；禁止把任何 token/密钥写入仓库。

## Red-Green 回归测试要求

必须新增或修改一个 `tests/test_*.py` 回归测试来复现该错误；
必须证明该测试在旧基线上失败（Red）、修复后通过（Green），且全量 pytest 通过。

本 Issue 由线上异常自动汇总生成；合并到 main 不会自动部署到生产环境。"""
    return {"title": title, "body": body, "labels": [AUTO_LABEL]}


def apply_decision_and_record(
    decision: dict,
    state: dict,
    fingerprint: str,
    now_ts: float,
) -> dict:
    """Return updated in-memory rate-limit state without mutating the input."""
    updated = copy.deepcopy(state)
    timestamps = updated.get("create_timestamps", [])
    updated["create_timestamps"] = [
        timestamp
        for timestamp in timestamps
        if 0 <= now_ts - timestamp < HOUR_SECONDS
    ]
    if decision["action"] == "create_new":
        updated["create_timestamps"].append(now_ts)

    last_comments = updated.get("last_comments", {})
    updated["last_comments"] = last_comments
    if decision["action"] == "comment_existing":
        last_comments[fingerprint] = now_ts
    return updated
