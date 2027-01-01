from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from agentscompare import paths, store
from agentscompare.errors import AgentsCompareError

_VERSION_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_CURRENCY_PATTERN = re.compile(r"\A[A-Z]{3}\Z")
_DATE_PATTERN = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_DECIMAL_PATTERN = r"\A[0-9]+(\.[0-9]+)?\Z"

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["version", "effective_from", "currency", "source", "items"],
    "properties": {
        "version": {"type": "string", "pattern": _VERSION_PATTERN.pattern},
        "effective_from": {"type": "string", "pattern": _DATE_PATTERN.pattern},
        "currency": {"type": "string", "pattern": _CURRENCY_PATTERN.pattern},
        "source": {"type": "string", "minLength": 1},
        "fx_rates": {
            "type": "object",
            "propertyNames": {"type": "string", "pattern": _CURRENCY_PATTERN.pattern},
            "additionalProperties": {"type": "string", "pattern": _DECIMAL_PATTERN},
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["provider", "model", "charge_type", "unit", "per", "prices"],
                "properties": {
                    "provider": {"type": "string", "minLength": 1},
                    "model": {"type": "string", "minLength": 1},
                    "charge_type": {
                        "type": "string",
                        "enum": ["subscription", "usage", "overage"],
                    },
                    "unit": {"type": "string", "enum": ["token"]},
                    "per": {"type": "integer", "minimum": 1},
                    "prices": {
                        "type": "object",
                        "minProperties": 1,
                        "additionalProperties": False,
                        "properties": {
                            token_type: {"type": "string", "pattern": _DECIMAL_PATTERN}
                            for token_type in (
                                "input",
                                "output",
                                "cache_read",
                                "cache_creation",
                            )
                        },
                    },
                    "source": {"type": "string", "minLength": 1},
                },
            },
        },
    },
}


class _PriceBookLoader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.constructor.ConstructorError(
                None, None, "不支持 YAML 别名", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key: {key}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _construct_timestamp(loader: _PriceBookLoader, node: yaml.Node) -> Any:
    try:
        return yaml.constructor.SafeConstructor.construct_yaml_timestamp(loader, node)
    except ValueError:
        return loader.construct_scalar(node)


_PriceBookLoader.add_constructor("tag:yaml.org,2002:timestamp", _construct_timestamp)


@dataclass(frozen=True)
class PriceItem:
    provider: str
    model: str
    charge_type: str
    unit: str
    per: int
    prices: Mapping[str, Decimal]
    source: str | None = None


@dataclass(frozen=True)
class PriceBook:
    version: str
    effective_from: str
    currency: str
    source: str
    fx_rates: dict[str, str]
    items: tuple[PriceItem, ...]
    path: Path
    sha256: str


def _is_integer(_checker: Any, instance: Any) -> bool:
    return isinstance(instance, int) and not isinstance(instance, bool)


@lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    jsonschema.Draft202012Validator.check_schema(_SCHEMA)
    type_checker = jsonschema.Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", _is_integer
    )
    validator_class = jsonschema.validators.extend(
        jsonschema.Draft202012Validator, type_checker=type_checker
    )
    return validator_class(_SCHEMA)


def _format_path(parts: Iterator[Any]) -> str:
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif path:
            path += f".{part}"
        else:
            path = str(part)
    return path or "$"


def _child_path(parent: str, field: Any) -> str:
    return f"{parent}.{field}" if parent != "$" else str(field)


def _schema_issues(error: jsonschema.ValidationError) -> list[dict[str, str]]:
    path = _format_path(iter(error.absolute_path))
    if error.validator == "required":
        return [
            {
                "path": _child_path(path, field),
                "message": f"缺少必填字段：{field}",
            }
            for field in error.validator_value
            if field not in error.instance
        ]
    if error.validator == "additionalProperties":
        known_fields = set(error.schema.get("properties", {}))
        return [
            {
                "path": _child_path(path, field),
                "message": f"未知字段：{field}",
            }
            for field in error.instance
            if field not in known_fields
        ]
    return [{"path": path, "message": error.message}]


def _string_key_issues(data: Any) -> list[dict[str, str]]:
    issues = []
    pending = [(data, "$")]
    while pending:
        value, path = pending.pop()
        if isinstance(value, Mapping):
            for key, child in value.items():
                child_path = _child_path(path, key)
                if not isinstance(key, str):
                    issues.append({"path": child_path, "message": "对象的键必须是字符串"})
                else:
                    pending.append((child, child_path))
        elif isinstance(value, list):
            pending.extend(
                (child, f"{path}[{index}]") for index, child in enumerate(value)
            )
    return issues


def _validation_issues(data: Any) -> list[dict[str, str]]:
    if not isinstance(data, Mapping):
        return [{"path": "$", "message": "价目表顶层必须是对象"}]
    key_issues = _string_key_issues(data)
    if key_issues:
        return key_issues

    issues = [
        issue for error in _validator().iter_errors(data) for issue in _schema_issues(error)
    ]
    effective_from = data.get("effective_from")
    if isinstance(effective_from, str) and _DATE_PATTERN.fullmatch(effective_from):
        try:
            date.fromisoformat(effective_from)
        except ValueError:
            issues.append(
                {"path": "effective_from", "message": "生效日期必须是有效的 ISO 日期"}
            )

    items = data.get("items")
    if isinstance(items, list):
        seen: dict[tuple[str, str], int] = {}
        for index, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            provider = item.get("provider")
            model = item.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                continue
            key = (provider, model)
            if key in seen:
                issues.append(
                    {
                        "path": f"items[{index}].model",
                        "message": f"(provider, model) 重复，首次出现在 items[{seen[key]}]",
                    }
                )
            else:
                seen[key] = index
    unique_issues = {(issue["path"], issue["message"]): issue for issue in issues}
    return sorted(unique_issues.values(), key=lambda issue: (issue["path"], issue["message"]))


def _invalid(path: Path, issues: list[dict[str, str]]) -> AgentsCompareError:
    return AgentsCompareError(
        "price_book_invalid",
        f"价目表校验失败，共 {len(issues)} 个问题：{path}",
        {"path": str(path), "issues": issues},
    )


def load_price_book(path: Path) -> PriceBook:
    book_path = Path(path)
    try:
        content = book_path.read_bytes()
        text = content.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AgentsCompareError(
            "price_book_not_found",
            f"价目表文件不存在或不可读：{book_path}",
            {"path": str(book_path)},
        ) from exc

    try:
        data = yaml.load(text, Loader=_PriceBookLoader)
    except (yaml.YAMLError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        message = " ".join(str(exc).split())
        raise _invalid(book_path, [{"path": "$", "message": message}]) from exc
    if isinstance(data, Mapping) and isinstance(data.get("effective_from"), date):
        if not isinstance(data["effective_from"], datetime):
            data = dict(data)
            data["effective_from"] = data["effective_from"].isoformat()

    issues = _validation_issues(data)
    if issues:
        raise _invalid(book_path, issues)

    items = tuple(
        PriceItem(
            provider=item["provider"],
            model=item["model"],
            charge_type=item["charge_type"],
            unit=item["unit"],
            per=item["per"],
            prices={
                token_type: Decimal(price) for token_type, price in item["prices"].items()
            },
            source=item.get("source"),
        )
        for item in data["items"]
    )
    return PriceBook(
        version=data["version"],
        effective_from=data["effective_from"],
        currency=data["currency"],
        source=data["source"],
        fx_rates=dict(data.get("fx_rates", {})),
        items=items,
        path=book_path,
        sha256=hashlib.sha256(content).hexdigest(),
    )


def find_price_item(book: PriceBook, provider: str, model: str) -> PriceItem | None:
    return next(
        (
            item
            for item in book.items
            if item.provider == provider and item.model == model
        ),
        None,
    )


def list_cost(item: PriceItem, token_type: str, quantity: Decimal) -> Decimal | None:
    price = item.prices.get(token_type)
    if price is None:
        return None
    return quantity * price / Decimal(item.per)


def format_amount(amount: Decimal) -> str:
    if amount == 0:
        return "0"
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _items_ref(book: PriceBook) -> str:
    book_path = book.path.resolve()
    workspace = paths.workspace_root()
    try:
        book_path = book_path.relative_to(workspace)
    except ValueError:
        pass
    return f"{book_path}#sha256={book.sha256}"


def register_price_book(conn: sqlite3.Connection, book: PriceBook) -> None:
    items_ref = _items_ref(book)
    with store.transaction(conn):
        existing = conn.execute(
            "SELECT items_ref FROM price_book WHERE version = ?", (book.version,)
        ).fetchone()
        if existing is not None:
            if existing["items_ref"].endswith(f"#sha256={book.sha256}"):
                return
            raise AgentsCompareError(
                "price_book_conflict",
                f"价目表版本已存在且内容不同：{book.version}",
                {"path": str(book.path), "version": book.version},
            )
        conn.execute(
            """
            INSERT INTO price_book (
                version, effective_from, items_ref, fx_rates, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                book.version,
                book.effective_from,
                items_ref,
                json.dumps(book.fx_rates, sort_keys=True, separators=(",", ":")),
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
