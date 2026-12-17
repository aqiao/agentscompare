"""命令输出。--json 模式下，成功和失败都只向标准输出写一行 JSON 对象。

成功：{"ok": true, "data": {...}}
失败：{"ok": false, "error": {"code": "...", "message": "..."}}
"""

from __future__ import annotations

import json
import sys
from typing import Any


def emit_ok(data: dict[str, Any]) -> None:
    _write({"ok": True, "data": data})


def emit_error(code: str, message: str) -> None:
    _write({"ok": False, "error": {"code": code, "message": message}})


def _write(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
