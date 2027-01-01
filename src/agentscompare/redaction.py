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
_BEARER_RE = re.compile(r"\b(Bearer[ \t]+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_COOKIE_RE = re.compile(
    r"\b(Cookie|Set-Cookie)([ \t]*:[ \t]*)[^\r\n]*[^\s\r\n][^\r\n]*",
    re.IGNORECASE,
)
_API_KEY_ASSIGNMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(x-api-key|api[_-]?key|[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*_API_KEY)"
    r"([ \t]*[:=][ \t]*)"
    r"(?:\"(?:\\.|[^\"\\\r\n])+\"|'(?:\\.|[^'\\\r\n])+'|[^\s,;]+)",
    re.IGNORECASE,
)
_SK_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(access_token|refresh_token|auth_token|client_secret|password|secret)"
    r"([ \t]*[:=][ \t]*)"
    r"(?:\"(?:\\.|[^\"\\\r\n])+\"|'(?:\\.|[^'\\\r\n])+'|[^\s,;]+)",
    re.IGNORECASE,
)
_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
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


def _redact_text(text: str) -> str:
    text = _PRIVATE_KEY_RE.sub("[REDACTED:secret]", text)
    text = _BEARER_RE.sub(lambda match: f"{match.group(1)}[REDACTED:bearer_token]", text)
    text = _COOKIE_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED:cookie]", text
    )
    text = _API_KEY_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED:api_key]", text
    )
    text = _SK_API_KEY_RE.sub("[REDACTED:api_key]", text)
    text = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED:secret]", text
    )
    text = _AWS_ACCESS_KEY_RE.sub("[REDACTED:secret]", text)
    text = _GITHUB_TOKEN_RE.sub("[REDACTED:secret]", text)
    text = _SLACK_TOKEN_RE.sub("[REDACTED:secret]", text)
    text = _JWT_RE.sub("[REDACTED:secret]", text)
    return _EMAIL_RE.sub("[REDACTED:email]", text)


def redact_text(text: str) -> str:
    """对字符串按版本 1 的全部规则执行脱敏，保留已有占位符。"""
    return "".join(
        part if _PLACEHOLDER_RE.fullmatch(part) else _redact_text(part)
        for part in _PLACEHOLDER_RE.split(text)
    )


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
                redacted[key] = (
                    redact_text(item)
                    if _PLACEHOLDER_RE.search(item)
                    else f"[REDACTED:{category}]"
                )
            else:
                redacted[key] = redact_value(item)
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
