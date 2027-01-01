import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare.adapters.kimi import KimiAdapter
from agentscompare.adapters.kimi_usage import (
    KIMI_USAGE_PARSER_VERSION,
    SUPPORTED_KIMI_VERSIONS,
)
from agentscompare.adapters.spi import Capability, Supported
from agentscompare.errors import AgentsCompareError

FIXTURE = Path(__file__).resolve().parent / "fixtures/kimi/2.11.1/session-write-file.jsonl"
MODEL = "kimi-code/k3.2-flash"
VERSION = "2.11.1"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
RUN_ID = "kimi-usage-test"


def usage_line(usage, *, model=MODEL, extra=None):
    value = {"type": "usage.record", "model": model, "usage": usage}
    if extra:
        value.update(extra)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def make_prepared(tmp_path, *, version=VERSION, write_stdout=True):
    home = tmp_path / "kimi-home"
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    if write_stdout:
        (control_dir / "stdout.log").write_text(
            json.dumps(
                {
                    "role": "meta",
                    "type": "session.resume_hint",
                    "session_id": SESSION_ID,
                }
            )
            + "\n",
            encoding="utf-8",
        )
    return SimpleNamespace(
        run_spec=SimpleNamespace(run_id=RUN_ID),
        control_dir=control_dir,
        state={"kimi_home": str(home), "kimi_version": version},
    )


def session_dir(prepared, bucket="wd_replay"):
    return Path(prepared.state["kimi_home"]) / "sessions" / bucket / SESSION_ID


def write_wire(prepared, content, *, bucket="wd_replay", agent="main"):
    path = session_dir(prepared, bucket) / "agents" / agent / "wire.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def make_adapter():
    return KimiAdapter(kimi_version=VERSION)


def assert_common_error_details(error, reason):
    assert error.code == "usage_unavailable"
    assert error.details is not None
    assert error.details["reason"] == reason
    assert error.details["channel"] == "session_file"
    assert error.details["unit"] == "token"
    assert error.details["parser_version"] == KIMI_USAGE_PARSER_VERSION
    assert set(error.details) == {
        "reason",
        "channel",
        "unit",
        "parser_version",
        "path",
    }


@pytest.mark.plan("A-15-AC1")
def test_recorded_fixture_preserves_each_reported_token_field(tmp_path):
    prepared = make_prepared(tmp_path)
    wire = write_wire(prepared, FIXTURE.read_bytes())
    adapter = make_adapter()

    result = adapter.collect_usage(prepared)

    assert [(record.kind, record.quantity) for record in result.records] == [
        ("input", 1623),
        ("output", 224),
        ("cache_creation", 0),
        ("input", 282),
        ("output", 51),
        ("cache_read", 1623),
        ("cache_creation", 0),
    ]
    assert [record.source_ref for record in result.records] == [
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L15",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L15",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L15",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L22",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L22",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L22",
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L22",
    ]
    for record in result.records:
        assert record.channel == "session_file"
        assert record.unit == "token"
        assert record.model == MODEL
        assert record.parser_version == KIMI_USAGE_PARSER_VERSION
    totals = {}
    for record in result.records:
        totals[record.kind] = totals.get(record.kind, 0) + record.quantity
    assert totals == {"input": 1905, "output": 275, "cache_read": 1623, "cache_creation": 0}
    assert adapter.usage_source_files(prepared) == (
        ("kimi-session/agents/main/wire.jsonl", wire.resolve()),
    )

    capabilities = adapter.capabilities()
    assert capabilities.query(Capability.supports_usage_report) == Supported(
        Capability.supports_usage_report
    )
    assert capabilities.usage_units == {"token"}
    assert capabilities.usage_channels == {"session_file"}
    assert SUPPORTED_KIMI_VERSIONS == {"2.11.1"}


@pytest.mark.parametrize(
    "reason",
    [
        "session_id_missing",
        "session_dir_not_found",
        "session_dir_ambiguous",
        "wire_missing",
        "wire_unparseable",
        "no_usage_records",
        "unsupported_kimi_version",
    ],
)
def test_collect_usage_reports_every_unavailable_reason(tmp_path, reason):
    prepared = make_prepared(
        tmp_path,
        version="9.9.9" if reason == "unsupported_kimi_version" else VERSION,
        write_stdout=reason != "session_id_missing",
    )
    expected_path = None
    if reason == "session_id_missing":
        expected_path = prepared.control_dir / "stdout.log"
    elif reason in {"session_dir_not_found", "session_dir_ambiguous"}:
        if reason == "session_dir_ambiguous":
            write_wire(prepared, usage_line({"inputOther": 1}), bucket="wd_one")
            write_wire(prepared, usage_line({"inputOther": 2}), bucket="wd_two")
        expected_path = (
            Path(prepared.state["kimi_home"]) / "sessions" / "*" / SESSION_ID
        )
    elif reason == "wire_missing":
        expected_path = session_dir(prepared) / "agents/main/wire.jsonl"
        expected_path.parent.mkdir(parents=True)
    elif reason == "wire_unparseable":
        expected_path = write_wire(prepared, b"[]\n")
    elif reason == "no_usage_records":
        write_wire(prepared, b'{"type":"metadata"}\n')
        expected_path = session_dir(prepared)

    with pytest.raises(AgentsCompareError) as caught:
        make_adapter().collect_usage(prepared)

    assert_common_error_details(caught.value, reason)
    assert caught.value.details["path"] == (
        None if expected_path is None else str(expected_path)
    )


@pytest.mark.parametrize(
    "usage",
    [
        None,
        [],
        {"inputOther": -1},
        {"inputOther": 1.5},
        {"inputOther": True},
        {"inputOther": "1"},
        {"output": None},
        {"inputCacheRead": -1},
        {"inputCacheCreation": 1.5},
    ],
)
def test_usage_record_rejects_invalid_usage_quantities(tmp_path, usage):
    prepared = make_prepared(tmp_path)
    wire = write_wire(prepared, usage_line(usage))

    with pytest.raises(AgentsCompareError) as caught:
        make_adapter().collect_usage(prepared)

    assert_common_error_details(caught.value, "wire_unparseable")
    assert caught.value.details["path"] == str(wire)


def test_wire_json_must_be_valid_and_use_crlf_safe_line_splitting(tmp_path):
    prepared = make_prepared(tmp_path)
    valid = usage_line(
        {"inputOther": 7},
        extra={"text": "before\u2028after"},
    )
    wire = write_wire(prepared, valid + b"\r\n")

    result = make_adapter().collect_usage(prepared)

    assert [(record.kind, record.quantity) for record in result.records] == [("input", 7)]
    wire.write_bytes(b"not json\n")
    with pytest.raises(AgentsCompareError) as caught:
        make_adapter().collect_usage(prepared)
    assert_common_error_details(caught.value, "wire_unparseable")


def test_multiple_agents_are_read_main_first_then_by_agent_name(tmp_path):
    prepared = make_prepared(tmp_path)
    write_wire(prepared, usage_line({"output": 1}) + b"\n")
    write_wire(prepared, usage_line({"inputOther": 2}) + b"\n", agent="zeta")
    write_wire(prepared, usage_line({"inputCacheRead": 3}) + b"\n", agent="alpha")

    adapter = make_adapter()
    result = adapter.collect_usage(prepared)

    assert [(record.kind, record.quantity) for record in result.records] == [
        ("output", 1),
        ("cache_read", 3),
        ("input", 2),
    ]
    assert [record.source_ref for record in result.records] == [
        f"runs/{RUN_ID}/kimi-session/agents/main/wire.jsonl#L1",
        f"runs/{RUN_ID}/kimi-session/agents/alpha/wire.jsonl#L1",
        f"runs/{RUN_ID}/kimi-session/agents/zeta/wire.jsonl#L1",
    ]
    assert [name for name, _ in adapter.usage_source_files(prepared)] == [
        "kimi-session/agents/main/wire.jsonl",
        "kimi-session/agents/alpha/wire.jsonl",
        "kimi-session/agents/zeta/wire.jsonl",
    ]


@pytest.mark.parametrize("case", ["session_id_missing", "session_dir_not_found", "ambiguous"])
def test_usage_source_files_returns_empty_when_session_cannot_be_located(tmp_path, case):
    prepared = make_prepared(tmp_path, write_stdout=case != "session_id_missing")
    if case == "ambiguous":
        write_wire(prepared, usage_line({"inputOther": 1}), bucket="wd_one")
        write_wire(prepared, usage_line({"inputOther": 2}), bucket="wd_two")

    assert make_adapter().usage_source_files(prepared) == ()
