"""为派生内容提供带版本的脱敏规则。

脱敏只作用于标准事件、CLI 输出和导出等派生内容，原始文件保持逐字节不变。
后续的导出和报告功能必须调用 redact_value。
任何规则或占位符变更都必须提高 REDACTION_VERSION。
"""

import re
from typing import Any

REDACTION_VERSION = "1"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?P<label>(?:[A-Z0-9]+ )*PRIVATE KEY)-----"
    r".*?"
    r"-----END (?P=label)-----",
    re.DOTALL,
)
_BEARER_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"(?P<scheme>Bearer[ \t]+)(?P<token>[^\s\"',;\\]+)",
    re.IGNORECASE,
)
_COOKIE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"(?P<header>Cookie|Set-Cookie)(?P<separator>[ \t]*:[ \t]*)(?P<value>[^\r\n]+)",
    re.IGNORECASE,
)
_API_KEY_ASSIGNMENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"(?P<name>x-api-key|api[_-]?key|[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*_API_KEY)"
    r"(?P<key_quote>(?:\\[\"']|[\"'])?)"
    r"(?P<separator>[ \t]*[:=][ \t]*)"
    r"(?P<value>"
    r"\\\"(?:(?!\\\")[^\r\n])*\\\""
    r"|\"(?:\\.|[^\"\\\r\n])*\""
    r"|'(?:\\.|[^'\\\r\n])*'"
    r"|\[REDACTED:(?:api_key|bearer_token|cookie|secret|email)\]"
    r"|[^\s,;\]\}]+"
    r")",
    re.IGNORECASE,
)
_SK_API_KEY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))sk-[A-Za-z0-9_-]{16,}"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"(?P<name>access_token|refresh_token|auth_token|client_secret|password|secret)"
    r"(?P<key_quote>(?:\\[\"']|[\"'])?)"
    r"(?P<separator>[ \t]*[:=][ \t]*)"
    r"(?P<value>"
    r"\\\"(?:(?!\\\")[^\r\n])*\\\""
    r"|\"(?:\\.|[^\"\\\r\n])*\""
    r"|'(?:\\.|[^'\\\r\n])*'"
    r"|\[REDACTED:(?:api_key|bearer_token|cookie|secret|email)\]"
    r"|[^\s,;\]\}]+"
    r")",
    re.IGNORECASE,
)
_AWS_ACCESS_KEY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))(?:AKIA|ASIA)[0-9A-Z]{16}\b"
)
_GITHUB_TOKEN_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))(?:"
    r"gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9])"
    r"|github_pat_[A-Za-z0-9_]{22,}(?![A-Za-z0-9_])"
    r")"
)
_SLACK_TOKEN_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
    r"xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])"
)
_JWT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt]))"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
)
_EMAIL_RE = re.compile(
    r"(?:(?<![A-Za-z0-9._%+-])|(?<=\\[nrt]))"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_PLACEHOLDER_RE = re.compile(
    r"(\[REDACTED:(?:api_key|bearer_token|cookie|secret|email)\]|"
    r"<REDACTED_(?:KEY|EMAIL|ACCOUNT)>|<SANDBOX>|<HOME>)"
)

_BEARER_KEY_RE = re.compile(r"authorization|proxy-authorization", re.IGNORECASE)
_COOKIE_KEY_RE = re.compile(r"cookie|set-cookie", re.IGNORECASE)
_API_KEY_KEY_RE = re.compile(r"api[_-]?key|x-api-key|.+_api_key", re.IGNORECASE)
_SECRET_KEY_RE = re.compile(
    r"access_token|refresh_token|auth_token|client_secret|password|secret|private_key",
    re.IGNORECASE,
)
_KEY_CATEGORIES = (
    (_BEARER_KEY_RE, "bearer_token"),
    (_COOKIE_KEY_RE, "cookie"),
    (_API_KEY_KEY_RE, "api_key"),
    (_SECRET_KEY_RE, "secret"),
)


def _is_placeholder_value(value: str) -> bool:
    value = value.strip()
    for quote in ('"', "'", r'\"'):
        if value.startswith(quote) and value.endswith(quote) and len(value) >= 2 * len(quote):
            value = value[len(quote) : -len(quote)]
            break
    return _PLACEHOLDER_RE.fullmatch(value) is not None


def _replace_bearer(match: re.Match[str]) -> str:
    if _is_placeholder_value(match.group("token")):
        return match.group(0)
    return f"{match.group('scheme')}[REDACTED:bearer_token]"


def _replace_cookie(match: re.Match[str]) -> str:
    if _is_placeholder_value(match.group("value")):
        return match.group(0)
    return f"{match.group('header')}{match.group('separator')}[REDACTED:cookie]"


def _replace_assignment(match: re.Match[str], category: str) -> str:
    if _is_placeholder_value(match.group("value")):
        return match.group(0)
    return (
        f"{match.group('name')}{match.group('key_quote')}{match.group('separator')}"
        f"[REDACTED:{category}]"
    )


def _redact_text(text: str) -> str:
    text = _PRIVATE_KEY_RE.sub("[REDACTED:secret]", text)
    text = _BEARER_RE.sub(_replace_bearer, text)
    text = _COOKIE_RE.sub(_replace_cookie, text)
    text = _API_KEY_ASSIGNMENT_RE.sub(
        lambda match: _replace_assignment(match, "api_key"), text
    )
    text = _SK_API_KEY_RE.sub("[REDACTED:api_key]", text)
    text = _SECRET_ASSIGNMENT_RE.sub(lambda match: _replace_assignment(match, "secret"), text)
    text = _AWS_ACCESS_KEY_RE.sub("[REDACTED:secret]", text)
    text = _GITHUB_TOKEN_RE.sub("[REDACTED:secret]", text)
    text = _SLACK_TOKEN_RE.sub("[REDACTED:secret]", text)
    text = _JWT_RE.sub("[REDACTED:secret]", text)
    while True:
        redacted = _EMAIL_RE.sub("[REDACTED:email]", text)
        if redacted == text:
            return text
        text = redacted


def redact_text(text: str) -> str:
    """对字符串按版本 1 的全部规则执行脱敏，保留已有占位符。"""
    return _redact_text(text)


def _key_category(key: str) -> str | None:
    for pattern, category in _KEY_CATEGORIES:
        if pattern.fullmatch(key):
            return category
    return None


def redact_value(value: Any) -> Any:
    """递归脱敏容器和字符串，保留字典键及非字符串标量。"""
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            category = _key_category(key) if isinstance(key, str) else None
            if category is not None and isinstance(item, str):
                bearer_match = _BEARER_RE.fullmatch(item)
                is_placeholder = _PLACEHOLDER_RE.fullmatch(item) is not None or (
                    bearer_match is not None
                    and _PLACEHOLDER_RE.fullmatch(bearer_match.group("token")) is not None
                )
                redacted[key] = item if is_placeholder else f"[REDACTED:{category}]"
            else:
                redacted[key] = redact_value(item)
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
