import copy
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from agentscompare import paths, store
from agentscompare.errors import AgentsCompareError
from agentscompare.pricebook import (
    find_price_item,
    format_amount,
    list_cost,
    load_price_book,
    register_price_book,
)

ROOT = Path(__file__).resolve().parents[1]
VALID_PATH = ROOT / "tests/fixtures/pricing/test-price-book.yaml"


def _price_book_data():
    return yaml.safe_load(VALID_PATH.read_text(encoding="utf-8"))


def _write_price_book(tmp_path: Path, data) -> Path:
    path = tmp_path / "price-book.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def _invalid_issues(path: Path) -> list[dict]:
    with pytest.raises(AgentsCompareError) as captured:
        load_price_book(path)
    assert captured.value.code == "price_book_invalid"
    assert captured.value.details["path"] == str(path)
    return captured.value.details["issues"]


def _run_validate(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agentscompare", "--json", "pricebook", "validate", str(path)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=10,
    )


@pytest.mark.plan("A-15-AC4")
@pytest.mark.parametrize("missing_field", ["currency", "effective_from", "source"])
def test_required_price_book_fields_are_validated_and_reported_by_cli(
    tmp_path, missing_field
):
    data = _price_book_data()
    del data[missing_field]
    path = _write_price_book(tmp_path, data)

    issues = _invalid_issues(path)
    assert missing_field in {issue["path"] for issue in issues}

    proc = _run_validate(path)
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "price_book_invalid"
    assert payload["error"]["details"]["path"] == str(path)
    assert missing_field in {
        issue["path"] for issue in payload["error"]["details"]["issues"]
    }


def test_multiple_missing_required_fields_are_reported_once_each(tmp_path):
    data = _price_book_data()
    del data["currency"]
    del data["source"]
    path = _write_price_book(tmp_path, data)

    issues = _invalid_issues(path)

    assert [issue["path"] for issue in issues] == ["currency", "source"]


@pytest.mark.parametrize(
    ("case", "expected_path"),
    [
        ("version_trailing_newline", "version"),
        ("currency_format", "currency"),
        ("currency_trailing_newline", "currency"),
        ("invalid_date", "effective_from"),
        ("invalid_date_trailing_newline", "effective_from"),
        ("price_float", "items[0].prices.input"),
        ("price_int", "items[0].prices.input"),
        ("price_negative", "items[0].prices.input"),
        ("price_not_decimal", "items[0].prices.input"),
        ("price_trailing_newline", "items[0].prices.input"),
        ("price_unicode_digits", "items[0].prices.input"),
        ("duplicate_model", "items[1].model"),
        ("unit", "items[0].unit"),
        ("per_zero", "items[0].per"),
        ("per_string", "items[0].per"),
        ("unknown_top_key", "unexpected"),
        ("unknown_item_key", "items[0].unexpected"),
    ],
)
def test_invalid_price_book_reports_field_path(tmp_path, case, expected_path):
    data = _price_book_data()
    item = data["items"][0]
    if case == "version_trailing_newline":
        data["version"] = "v1\n"
    elif case == "currency_format":
        data["currency"] = "usd"
    elif case == "currency_trailing_newline":
        data["currency"] = "USD\n"
    elif case == "invalid_date":
        data["effective_from"] = "2025-02-30"
    elif case == "invalid_date_trailing_newline":
        data["effective_from"] = "2026-02-30\n"
    elif case == "price_float":
        item["prices"]["input"] = 1.25
    elif case == "price_int":
        item["prices"]["input"] = 1
    elif case == "price_negative":
        item["prices"]["input"] = "-1.25"
    elif case == "price_not_decimal":
        item["prices"]["input"] = "1.2.3"
    elif case == "price_trailing_newline":
        item["prices"]["input"] = "1.0\n"
    elif case == "price_unicode_digits":
        item["prices"]["input"] = "١٢"
    elif case == "duplicate_model":
        data["items"].append(copy.deepcopy(item))
    elif case == "unit":
        item["unit"] = "request"
    elif case == "per_zero":
        item["per"] = 0
    elif case == "per_string":
        item["per"] = "1000000"
    elif case == "unknown_top_key":
        data["unexpected"] = True
    elif case == "unknown_item_key":
        item["unexpected"] = True
    path = _write_price_book(tmp_path, data)

    issues = _invalid_issues(path)

    assert expected_path in {issue["path"] for issue in issues}


def test_invalid_unquoted_yaml_date_reports_effective_from(tmp_path):
    path = tmp_path / "price-book.yaml"
    path.write_text(
        VALID_PATH.read_text(encoding="utf-8").replace("2026-01-01", "2025-02-30"),
        encoding="utf-8",
    )

    issues = _invalid_issues(path)

    assert "effective_from" in {issue["path"] for issue in issues}


def test_self_referential_yaml_alias_is_rejected_by_loader_and_cli(tmp_path):
    path = tmp_path / "price-book.yaml"
    path.write_text("a: &x\n  b: *x\n", encoding="utf-8")

    issues = _invalid_issues(path)

    assert issues[0]["path"] == "$"
    assert "不支持 YAML 别名" in issues[0]["message"]
    proc = _run_validate(path)
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["error"]["code"] == "price_book_invalid"


def test_load_calculate_and_format_without_losing_decimal_precision():
    book = load_price_book(VALID_PATH)

    assert book.version == "test-2026.01"
    assert book.effective_from == "2026-01-01"
    assert book.currency == "USD"
    assert book.fx_rates == {"USD": "1", "EUR": "0.9"}
    assert book.path == VALID_PATH
    assert book.sha256 == hashlib.sha256(VALID_PATH.read_bytes()).hexdigest()
    item = find_price_item(book, "kimi", "kimi-for-testing")
    assert item is not None
    assert item.prices["input"] == Decimal("1.000000")
    cost = list_cost(item, "input", Decimal(1905))
    assert cost == Decimal("0.001905")
    assert format_amount(cost) == "0.001905"
    assert format_amount(Decimal("1E-7")) == "0.0000001"
    assert format_amount(Decimal("1000.000")) == "1000"
    assert format_amount(Decimal("0.000")) == "0"
    assert find_price_item(book, "kimi", "unknown") is None
    assert list_cost(item, "unknown", Decimal(1905)) is None


def test_register_price_book_is_idempotent_and_rejects_changed_content(tmp_path):
    conn = store.connect(tmp_path / "state.db")
    try:
        store.migrate(conn)
        book = load_price_book(VALID_PATH)
        register_price_book(conn, book)
        register_price_book(conn, book)

        rows = conn.execute("SELECT * FROM price_book").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["version"] == book.version
        assert row["effective_from"] == "2026-01-01"
        assert row["items_ref"] == (
            f"tests/fixtures/pricing/test-price-book.yaml#sha256={book.sha256}"
        )
        assert json.loads(row["fx_rates"]) == book.fx_rates
        created_at = datetime.fromisoformat(row["created_at"])
        assert created_at.tzinfo == UTC
        assert created_at.microsecond == 0

        changed = _price_book_data()
        changed["items"][0]["prices"]["input"] = "9.999"
        changed_book = load_price_book(_write_price_book(tmp_path, changed))
        with pytest.raises(AgentsCompareError) as captured:
            register_price_book(conn, changed_book)
        assert captured.value.code == "price_book_conflict"
        assert conn.execute("SELECT COUNT(*) FROM price_book").fetchone()[0] == 1
    finally:
        conn.close()


def test_register_price_book_outside_current_workspace_uses_absolute_path(
    tmp_path, monkeypatch
):
    other_workspace = tmp_path / "other-workspace"
    (other_workspace / "control/pricing").mkdir(parents=True)
    (other_workspace / "pyproject.toml").write_text("", encoding="utf-8")
    book_path = other_workspace / "control/pricing/price-book.yaml"
    book_path.write_bytes(VALID_PATH.read_bytes())
    monkeypatch.setenv(paths.ENV_WORKSPACE, str(ROOT))
    conn = store.connect(tmp_path / "state.db")
    try:
        store.migrate(conn)
        book = load_price_book(book_path)

        register_price_book(conn, book)

        row = conn.execute("SELECT items_ref FROM price_book").fetchone()
        assert row["items_ref"] == f"{book_path.resolve()}#sha256={book.sha256}"
    finally:
        conn.close()


def test_pricebook_validate_json_outputs_contract_fields():
    proc = _run_validate(VALID_PATH)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == {
        "ok": True,
        "data": {
            "path": str(VALID_PATH),
            "version": "test-2026.01",
            "effective_from": "2026-01-01",
            "currency": "USD",
            "source": "Test fixture only; not a public price source.",
            "sha256": hashlib.sha256(VALID_PATH.read_bytes()).hexdigest(),
            "item_count": 1,
        },
    }


def test_load_missing_price_book_uses_not_found_error(tmp_path):
    path = tmp_path / "missing.yaml"

    with pytest.raises(AgentsCompareError) as captured:
        load_price_book(path)

    assert captured.value.code == "price_book_not_found"
    assert captured.value.details == {"path": str(path)}
