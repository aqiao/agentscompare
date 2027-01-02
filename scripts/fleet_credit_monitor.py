"""Pure parsers and alert helpers for per-session agent usage."""

import json
import re

DEFAULT_KIRO_CREDITS_PER_SESSION = 5.0
DEFAULT_KIMI_TOKENS_PER_SESSION = 500000
DEFAULT_COOLDOWN_SECONDS = 1800.0
MAX_MARKDOWN_CHARS = 3500


def parse_kiro_session_credits(text: str) -> dict:
    """Parse the last Kiro credits value and its nearby elapsed time."""
    text = text or ""
    matches = list(re.finditer(r"Credits:\s*([0-9,]+(?:\.[0-9]+)?)", text))
    if not matches:
        return {"credits": 0.0, "elapsed_seconds": None}

    match = matches[-1]
    credits = float(match.group(1).replace(",", ""))
    window = text[match.start() : match.end() + 80]
    time_match = re.search(
        r"Time:\s*(?:(\d+)\s*h\s*)?(?:(\d+)\s*m\s*)?"
        r"(?:(\d+(?:\.\d+)?)\s*s)?",
        window,
    )
    elapsed_seconds = None
    if time_match is not None and any(group is not None for group in time_match.groups()):
        hours, minutes, seconds = time_match.groups()
        elapsed_seconds = int(int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0))
    return {"credits": credits, "elapsed_seconds": elapsed_seconds}


def extract_kimi_session_id(stdout_jsonl: str) -> str | None:
    """Extract a session ID, preferring the final session resume hint."""
    resume_session_id = None
    fallback_session_id = None
    for line in (stdout_jsonl or "").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        session_id = obj.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            continue
        fallback_session_id = session_id
        if obj.get("type") == "session.resume_hint":
            resume_session_id = session_id
    return resume_session_id or fallback_session_id


def parse_kimi_wire_usage(wire_text: str) -> dict:
    """Sum only authoritative Kimi usage records from wire JSONL text."""
    input_uncached_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    output_tokens = 0
    records_count = 0
    fields = (
        ("inputOther", "uncached"),
        ("inputCacheRead", "cache_read"),
        ("inputCacheCreation", "cache_create"),
        ("output", "out_tokens"),
    )

    for line in (wire_text or "").splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "usage.record":
            continue
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            continue

        converted = {}
        try:
            for source_name, target_name in fields:
                value = usage.get(source_name)
                if isinstance(value, bool):
                    raise ValueError
                converted[target_name] = 0 if value is None else int(value)
        except (TypeError, ValueError):
            continue

        input_uncached_tokens += converted["uncached"]
        cache_read_tokens += converted["cache_read"]
        cache_creation_tokens += converted["cache_create"]
        output_tokens += converted["out_tokens"]
        records_count += 1

    return {
        "credits": 0.0,
        "input_tokens": input_uncached_tokens + cache_read_tokens + cache_creation_tokens,
        "input_uncached_tokens": input_uncached_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "output_tokens": output_tokens,
        "records_count": records_count,
    }


def _resolve_threshold(
    thresholds: dict | None, role: str, key: str, default: float
) -> float | None:
    value = default
    if isinstance(thresholds, dict):
        if key in thresholds:
            value = thresholds[key]
        overrides = thresholds.get("per_role_overrides")
        if isinstance(overrides, dict):
            role_overrides = overrides.get(role)
            if isinstance(role_overrides, dict) and key in role_overrides:
                value = role_overrides[key]
    if value is None:
        return None
    try:
        resolved = float(value)
    except (TypeError, ValueError):
        return None
    return resolved if resolved > 0 else None


def _session_metrics(usage: dict) -> dict:
    metrics = {"credits": float(usage.get("credits") or 0.0)}
    if usage.get("elapsed_seconds") is not None:
        metrics["elapsed_seconds"] = usage["elapsed_seconds"]
    for key in (
        "input_tokens",
        "input_uncached_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "output_tokens",
        "records_count",
    ):
        if key in usage:
            metrics[key] = usage[key]
    return metrics


def evaluate_session_thresholds(
    usage: dict, role: str, stage: str, thresholds: dict | None = None
) -> list[dict]:
    """Return credit and token alerts for usage above enabled thresholds."""
    alerts = []
    credit_actual = float(usage.get("credits") or 0.0)
    if credit_actual > 0 or stage in ("decompose", "review"):
        credit_threshold = _resolve_threshold(
            thresholds, role, "kiro_credits_per_session", DEFAULT_KIRO_CREDITS_PER_SESSION
        )
        if credit_threshold is not None and credit_actual > credit_threshold:
            alert_type = "session_credit_exceeded"
            alerts.append(
                {
                    "alert_type": alert_type,
                    "severity": "warning",
                    "role": role,
                    "stage": stage,
                    "actual": credit_actual,
                    "threshold": credit_threshold,
                    "ratio": round(credit_actual / credit_threshold, 2),
                    "dedupe_key": f"{alert_type}:{role}:{stage}",
                    "metrics": _session_metrics(usage),
                }
            )

    if int(usage.get("records_count") or 0) > 0 or stage == "implement":
        token_threshold = _resolve_threshold(
            thresholds, role, "kimi_tokens_per_session", DEFAULT_KIMI_TOKENS_PER_SESSION
        )
        token_actual = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        if token_threshold is not None and token_actual > token_threshold:
            alert_type = "session_tokens_exceeded"
            alerts.append(
                {
                    "alert_type": alert_type,
                    "severity": "warning",
                    "role": role,
                    "stage": stage,
                    "actual": token_actual,
                    "threshold": token_threshold,
                    "ratio": round(token_actual / token_threshold, 2),
                    "dedupe_key": f"{alert_type}:{role}:{stage}",
                    "metrics": _session_metrics(usage),
                }
            )
    return alerts


def apply_cooldown(
    candidates: list[dict],
    cooldown_state: dict[str, float] | None,
    now_ts: float,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
) -> tuple[list[dict], dict[str, float]]:
    """Filter alerts by dedupe key and return a new cooldown state."""
    emitted = []
    state_out = dict(cooldown_state or {})
    for candidate in candidates:
        key = candidate["dedupe_key"]
        if key in state_out and now_ts - state_out[key] < cooldown_seconds:
            continue
        emitted.append(candidate)
        state_out[key] = now_ts
    return emitted, state_out


def format_session_alerts_markdown(alerts: list[dict], context: dict | None = None) -> str:
    """Format concise, redacted Markdown for session usage alerts."""
    if not alerts:
        return ""

    context = context or {}
    header = "**Session usage alerts**"
    if "issue_number" in context and context["issue_number"] is not None:
        header += f" · Issue #{context['issue_number']}"
    if "task_id" in context and context["task_id"] is not None:
        header += f" · task `{context['task_id']}`"
    if "repo" in context and context["repo"] is not None:
        header += f" · repo `{context['repo']}`"

    lines = [header]
    for alert in alerts:
        alert_type = alert["alert_type"]
        if alert_type == "session_credit_exceeded":
            actual = f"{alert['actual']:.2f}"
            threshold = f"{alert['threshold']:.2f}"
        elif alert_type == "session_tokens_exceeded":
            actual = str(int(alert["actual"]))
            threshold = str(int(alert["threshold"]))
        else:
            actual = str(alert["actual"])
            threshold = str(alert["threshold"])
        severity = str(alert.get("severity", "WARNING")).upper()
        line = (
            f"- [{severity}] {alert_type} | role `{alert['role']}` | "
            f"stage `{alert['stage']}` | actual {actual} / threshold {threshold}"
        )
        if alert.get("ratio") is not None:
            line += f" | ratio {alert['ratio']}x"
        lines.append(line)

    text = re.sub(r"ghp_[A-Za-z0-9]{10,}", "<REDACTED>", "\n".join(lines))
    suffix = "\n…(truncated)"
    if len(text) > MAX_MARKDOWN_CHARS:
        text = text[: MAX_MARKDOWN_CHARS - len(suffix)] + suffix
    return text
