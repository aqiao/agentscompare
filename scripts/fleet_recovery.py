"""Deterministic recovery rules, review filtering, and token budget helpers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

KNOWN_RULES_VERSION = 1

CATEGORY_WORKSPACE = "workspace"
CATEGORY_GIT_DIVERGED = "git_diverged"
CATEGORY_INFRA = "infra"
CATEGORY_AUTH_BUDGET = "auth_budget"
CATEGORY_CODE_GATE = "code_gate"
CATEGORY_NO_CHANGES = "no_changes"
CATEGORY_UNKNOWN = "unknown"

META_LOCATIONS = {
    "",
    "pr",
    "pull request",
    "metadata",
    "commit",
    "commit message",
    "branch",
    "标题",
    "正文",
    "分支",
    "提交信息",
}
CODE_SUFFIXES = (".py", ".toml", ".sql", ".json", ".yaml", ".yml", ".sh", ".md")


class BudgetExceededError(RuntimeError):
    pass


@dataclass
class RecoveryDecision:
    action: str  # retry_stage | agent_feedback | fail_attempt | halt
    delay_seconds: float = 0.0
    feedback: str = ""
    reason: str = ""


class RepairRule:
    name = "base"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        raise NotImplementedError

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        raise NotImplementedError


class FatalAuthOrBudgetRule(RepairRule):
    name = "fatal_auth_or_budget"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_AUTH_BUDGET or error.startswith("BUDGET_EXCEEDED")

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        return RecoveryDecision("halt", reason="认证失败或模型额度预算耗尽，禁止继续重试")


class CodeGateRule(RepairRule):
    name = "local_code_gate"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_CODE_GATE

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        cleaned = error.replace("LOCAL_GATE_FAILED:", "").strip()[-2200:]
        return RecoveryDecision(
            "agent_feedback",
            feedback=(
                "本地确定性检查（ruff/pytest）未通过，PR 未推送、未进入审查。"
                "请针对以下失败输出做最小修复（不要改动无关文件）：\n" + cleaned
            ),
            reason="本地测试或 lint 失败，直接反馈给开发模型，跳过本轮审查",
        )


class NoChangesRule(RepairRule):
    name = "no_changes_deliverable_missing"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_NO_CHANGES

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        return RecoveryDecision(
            "agent_feedback",
            feedback=(
                "上一轮你没有产生任何文件变更或提交。平台以无人值守模式运行，用户已明确授权"
                "常规探查、写文件和少量模型额度消耗；禁止以“等待维护者确认”为由空手结束。"
                "请将要求的结果（如调研报告 control/research/kimi-probe.md、脱敏样本文件）实际写入"
                "仓库工作区文件（探查类嵌套 CLI 调用控制在 10 次以内），"
                "并在完成后确认工作区有改动可提交。"
            ),
            reason="Agent 零提交退出，明确告知写文件义务与已授权额度后继续下一轮（受最大轮次限制）",
        )


class WorkspaceRepairRule(RepairRule):
    name = "workspace_cleanup"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_WORKSPACE

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        if attempt <= 2:
            return RecoveryDecision(
                "retry_stage", delay_seconds=2, reason="程序清理工作目录后原地重试该阶段"
            )
        return RecoveryDecision("fail_attempt", reason="工作区清理重试仍失败，进入有界整单重试")


class GitDivergedRule(RepairRule):
    name = "git_non_fast_forward"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_GIT_DIVERGED

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        if attempt <= 2:
            return RecoveryDecision(
                "retry_stage", delay_seconds=5, reason="git 分支竞态，程序重新同步后重推"
            )
        return RecoveryDecision("fail_attempt", reason="git push 连续被拒绝，停止烧 token")


class TransientInfraRule(RepairRule):
    name = "transient_infrastructure"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return category == CATEGORY_INFRA

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        if attempt <= 3:
            delay = min(60.0, 15.0 * (2 ** (attempt - 1)))
            return RecoveryDecision(
                "retry_stage",
                delay_seconds=delay,
                reason=f"网络或 API 瞬态错误，程序退避 {int(delay)}s 原地重试（不调用模型）",
            )
        return RecoveryDecision("fail_attempt", reason="瞬态基础设施错误原地重试 3 次仍失败")


class UnknownConservativeRule(RepairRule):
    name = "unknown_conservative"

    def matches(self, error: str, category: str, attempt: int) -> bool:
        return True

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        if attempt <= 1:
            return RecoveryDecision(
                "retry_stage",
                delay_seconds=10,
                reason="未分类错误，先在程序层原地重试一次当前阶段（LLM 结果已缓存不会重跑）",
            )
        return RecoveryDecision(
            "fail_attempt",
            reason="未分类错误原地重试无效，交由有界整单重试处理，不盲目喂给模型改代码",
        )


class RecoveryChain:
    def __init__(self, rules: list[RepairRule]) -> None:
        self.rules = rules

    def decide(self, error: str, category: str, attempt: int) -> RecoveryDecision:
        for rule in self.rules:
            if rule.matches(error, category, attempt):
                return rule.decide(error, category, attempt)
        return RecoveryDecision("fail_attempt", reason="默认安全策略")


def default_recovery_chain() -> RecoveryChain:
    return RecoveryChain(
        [
            FatalAuthOrBudgetRule(),
            CodeGateRule(),
            NoChangesRule(),
            WorkspaceRepairRule(),
            GitDivergedRule(),
            TransientInfraRule(),
            UnknownConservativeRule(),
        ]
    )


def classify_error(message: str) -> str:
    text = message or ""
    lower = text.lower()
    if "BUDGET_EXCEEDED" in text:
        return CATEGORY_AUTH_BUDGET
    if "LOCAL_GATE_FAILED" in text:
        return CATEGORY_CODE_GATE
    if "没有产生新提交" in text:
        return CATEGORY_NO_CHANGES
    if any(
        token in lower
        for token in (
            "bad credentials",
            "http 401",
            "unauthorized",
            "not logged in",
            "temporarilysuspendederror",
            "user id is temporarily suspended",
            "insufficient credits",
            "credit limit",
        )
    ):
        return CATEGORY_AUTH_BUDGET
    if (
        "destination path" in lower and "already exists" in lower
    ) or "not an empty directory" in lower:
        return CATEGORY_WORKSPACE
    if any(
        token in lower for token in ("non-fast-forward", "fetch first", "updates were rejected")
    ):
        return CATEGORY_GIT_DIVERGED
    if any(
        token in lower
        for token in (
            "timed out",
            "timeout",
            "connection reset",
            "connection refused",
            "could not resolve host",
            "temporary failure in name resolution",
            "http 429",
            "too many requests",
            "rate limit",
            "http 502",
            "http 503",
            "http 504",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "internal server error",
            "econnreset",
        )
    ):
        return CATEGORY_INFRA
    return CATEGORY_UNKNOWN


def is_meta_finding(finding: dict, changed_files: list[str]) -> bool:
    location = str(finding.get("file") or "").strip()
    location_lower = location.lower()
    reason = str(finding.get("reason") or "")

    if location_lower in META_LOCATIONS:
        return True
    if any(token in location for token in ("标题", "正文", "分支", "提交信息", "commit message")):
        return True
    if location and not location_lower.endswith(CODE_SUFFIXES) and "." not in location:
        return True
    if changed_files:
        matches_file = any(
            location == changed or location in changed or changed.endswith("/" + location)
            for changed in changed_files
        )
        if not matches_file and location_lower.endswith(CODE_SUFFIXES):
            # Cite-only test or unrelated file: keep if it cites real code and mentions defects.
            if not any(word in reason for word in ("PR", "标题", "正文", "trailer", "分支名")):
                return False
            return True
    if (
        ("Plan Coverage" in reason or "Amplify" in reason)
        and ".py" not in location
        and ".py" not in reason
    ):
        return True
    return False


def filter_review(review: dict, changed_files: list[str]) -> dict:
    filtered = dict(review)
    original = list(review.get("findings") or [])
    kept = [item for item in original if not is_meta_finding(item, changed_files)]
    removed = len(original) - len(kept)
    filtered["findings"] = kept
    if removed:
        filtered["filtered_findings"] = removed
    if filtered.get("verdict") == "REQUEST_CHANGES" and not kept:
        filtered["verdict"] = "APPROVE"
        filtered["summary"] = (
            str(filtered.get("summary", ""))
            + f"\n\n[平台确定性规则：{removed} 条非代码/元数据类意见已由程序过滤，视为通过。]"
        )
    return filtered


def parse_kiro_credits(text: str) -> float:
    matches = re.findall(r"Credits:\s*([0-9]+(?:\.[0-9]+)?)", text or "")
    return float(matches[-1]) if matches else 0.0


def _normalize_usage(raw: dict) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    input_tokens = raw.get("input_tokens") or raw.get("inputTokens") or 0
    output_tokens = raw.get("output_tokens") or raw.get("outputTokens") or 0
    total = raw.get("total_tokens") or raw.get("totalTokens")
    try:
        input_tokens = int(input_tokens)
        output_tokens = int(output_tokens)
        if total is not None and input_tokens == 0 and output_tokens == 0:
            return {"input_tokens": int(total), "output_tokens": 0}
        if input_tokens == 0 and output_tokens == 0:
            return None
        return {"input_tokens": input_tokens, "output_tokens": output_tokens}
    except (TypeError, ValueError):
        return None


def _find_usage_objects(obj: object, path_id: str | None = None) -> list[tuple[str | None, dict]]:
    found = []
    if isinstance(obj, dict):
        event_id = obj.get("id") or obj.get("uuid") or obj.get("message_id") or path_id
        if "usage" in obj:
            normalized = _normalize_usage(obj["usage"])
            if normalized:
                found.append((str(event_id) if event_id else None, normalized))
        for value in obj.values():
            found.extend(_find_usage_objects(value, event_id))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_find_usage_objects(item, path_id))
    return found


def parse_kimi_usage(jsonl_text: str) -> dict[str, float | int]:
    total_input = 0
    total_output = 0
    seen_ids: set[str] = set()
    last_usage: dict[str, int] | None = None
    events: list[tuple[str | None, dict[str, int]]] = []
    for line in (jsonl_text or "").splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        events.extend(_find_usage_objects(payload))
    if any(event_id for event_id, _ in events):
        for event_id, usage in events:
            key = event_id or f"anon-{len(seen_ids)}"
            if key not in seen_ids:
                seen_ids.add(key)
                total_input += usage["input_tokens"]
                total_output += usage["output_tokens"]
    else:
        last_usage = events[-1][1] if events else None
        if last_usage:
            total_input = last_usage["input_tokens"]
            total_output = last_usage["output_tokens"]
    return {
        "credits": 0.0,
        "input_tokens": total_input,
        "output_tokens": total_output,
    }


def signature_of(message: str) -> str:
    compact = re.sub(r"\s+", " ", (message or "").strip())[:160]
    return compact.lower()


def attempt_progress_signature(tree_hash: str | None, outcome_text: str) -> str:
    normalized = re.sub(r"\s+", " ", (outcome_text or "").strip().lower())[:1500]
    raw = f"{tree_hash or 'no-tree'}|{normalized}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def next_stall_state(
    prev_sig: str | None,
    prev_stalls: int,
    new_sig: str,
    max_stalls: int = 1,
) -> tuple[int, bool]:
    stalls = prev_stalls + 1 if prev_sig and new_sig == prev_sig else 0
    return stalls, stalls >= max_stalls
