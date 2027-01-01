import json
from pathlib import Path

import pytest

from agentscompare.events import (
    ConvertedEvent,
    EventRecorder,
    KimiStreamJsonConverter,
    RawLine,
    get_converter,
    regenerate_events,
)
from agentscompare.store import connect, migrate

RECEIVED_AT = "2026-12-31T00:00:00+00:00"
FIXTURE_PATH = (
    Path(__file__).parent
    / "fixtures"
    / "kimi"
    / "2.11.1"
    / "stream-json-write-file.jsonl"
)


def fixture_lines() -> list[bytes]:
    return FIXTURE_PATH.read_bytes().splitlines()


def insert(conn, table, **values):
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )


def seed_run(conn):
    insert(
        conn,
        "project",
        id="p1",
        name="demo",
        repo_path="/x/p1",
        default_branch="main",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "requirement",
        id="r1",
        version=1,
        project_id="p1",
        title="R",
        spec_path="r.yaml",
        spec_hash="h",
        acceptance_spec="[]",
        status="draft",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "task",
        id="t1",
        version=1,
        requirement_id="r1",
        requirement_version=1,
        title="T",
        goal="g",
        non_goals="[]",
        base_commit="abc",
        depends_on="[]",
        acceptance_spec="[]",
        verification_spec="{}",
        task_class="feature",
        size_class="S",
        comparison_grade=0,
        budget_spec="{}",
        status="draft",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "run",
        id="run-1",
        task_id="t1",
        task_version=1,
        project_id="p1",
        base_commit="abc",
        agent_type="kimi",
        lifecycle_stage="implementation",
        isolation_level="L1",
        status="created",
        created_at="2026-12-16T00:00:00Z",
    )


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "state.db")
    migrate(conn)
    seed_run(conn)
    yield conn
    conn.close()


@pytest.fixture
def runtime_dir(tmp_path):
    return tmp_path / "runtime"


@pytest.mark.plan("A-13-AC1")
def test_kimi_converter_is_registered_and_exported() -> None:
    converter = get_converter("kimi-stream-json")

    assert isinstance(converter, KimiStreamJsonConverter)
    assert converter.name == "kimi-stream-json"
    assert converter.version == "1"


@pytest.mark.plan("A-13-AC1")
def test_stream_fixture_converts_to_expected_standard_events() -> None:
    converter = get_converter("kimi-stream-json")
    records = [json.loads(line) for line in fixture_lines()]
    tool_call = records[1]["tool_calls"][0]

    events = [
        event
        for line_no, data in enumerate(fixture_lines(), start=1)
        for event in converter.convert(RawLine(line_no, data, RECEIVED_AT))
    ]

    assert events == [
        ConvertedEvent(
            "agent.session_started", {"agent": "kimi", "version": "2.11.1"}, None
        ),
        ConvertedEvent(
            "agent.tool_started",
            {
                "tool_call_id": tool_call["id"],
                "tool": "Write",
                "arguments": tool_call["function"]["arguments"],
            },
            None,
        ),
        ConvertedEvent(
            "agent.tool_completed",
            {
                "tool_call_id": tool_call["id"],
                "content": "Wrote 19 bytes to A11_PROBE.txt",
            },
            None,
        ),
        ConvertedEvent(
            "agent.message",
            {"role": "assistant", "content": records[3]["content"]},
            None,
        ),
        ConvertedEvent(
            "agent.session_reported",
            {"session_id": "00000000-0000-4000-8000-000000000001"},
            None,
        ),
    ]


@pytest.mark.plan("A-13-AC1")
def test_assistant_message_precedes_tool_calls_in_original_order() -> None:
    value = {
        "role": "assistant",
        "content": "Creating both files.",
        "tool_calls": [
            {
                "id": "call-1",
                "function": {"name": "Write", "arguments": '{"path":"one.txt"}'},
            },
            {
                "id": "call-2",
                "function": {"name": "Write", "arguments": '{"path":"two.txt"}'},
            },
        ],
    }
    line = RawLine(1, json.dumps(value).encode(), RECEIVED_AT)

    events = get_converter("kimi-stream-json").convert(line)

    assert [event.event_type for event in events] == [
        "agent.message",
        "agent.tool_started",
        "agent.tool_started",
    ]
    assert [event.payload.get("tool_call_id") for event in events[1:]] == [
        "call-1",
        "call-2",
    ]


@pytest.mark.plan("A-13-AC1")
@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b'{"secret":"\xff"}', "invalid_utf8"),
        (b"{broken", "invalid_json"),
        (b'{"value":NaN}', "invalid_json"),
        (b'["not","an","object"]', "not_object"),
    ],
)
def test_invalid_lines_return_kimi_parse_failure(data: bytes, error: str) -> None:
    events = get_converter("kimi-stream-json").convert(RawLine(8, data, RECEIVED_AT))

    assert len(events) == 1
    assert events[0].event_type == "event.parse_failed"
    assert events[0].timestamp is None
    assert events[0].payload["error"] == error
    assert events[0].payload["converter"] == "kimi-stream-json"
    assert events[0].payload["converter_version"] == "1"
    assert events[0].payload["raw_line"] == 8


@pytest.mark.plan("A-13-AC1")
@pytest.mark.parametrize(
    "value",
    [
        {"type": "system.version", "version": "2.11.1"},
        {"role": "meta", "type": "unknown", "value": 1},
        {"role": "meta", "type": "system.version"},
        {"role": "meta", "type": "session.resume_hint", "session_id": 7},
        {"role": "assistant", "content": None},
        {"role": "assistant", "tool_calls": {}},
        {"role": "assistant", "content": "partial", "tool_calls": [{"id": "call-1"}]},
        {"role": "tool", "tool_call_id": "call-1"},
        {"role": "tool", "tool_call_id": 7, "content": "done"},
    ],
)
def test_unknown_or_malformed_objects_fall_back_to_raw_event(value: dict) -> None:
    line = RawLine(3, json.dumps(value).encode(), RECEIVED_AT)

    events = get_converter("kimi-stream-json").convert(line)

    assert events == [ConvertedEvent("agent.raw_event", {"data": value}, None)]


@pytest.mark.plan("A-13-AC1")
@pytest.mark.parametrize("data", [b"", b" \t\r"])
def test_blank_lines_produce_no_events(data: bytes) -> None:
    assert get_converter("kimi-stream-json").convert(RawLine(1, data, RECEIVED_AT)) == []


@pytest.mark.plan("A-13-AC1")
@pytest.mark.parametrize("data", [fixture_lines()[1], b"{broken", b"\xff"])
def test_conversion_is_deterministic(data: bytes) -> None:
    converter = get_converter("kimi-stream-json")
    line = RawLine(5, data, RECEIVED_AT)

    assert converter.convert(line) == converter.convert(line)


@pytest.mark.plan("A-13-AC1")
def test_event_regeneration_is_byte_identical_for_kimi_fixture(db, runtime_dir) -> None:
    with EventRecorder(
        db, "run-1", converter="kimi-stream-json", runtime_dir=runtime_dir
    ) as recorder:
        for index, data in enumerate(fixture_lines()):
            received_at = f"2026-12-31T00:00:0{index}+00:00"
            recorder.record_raw_line(data, received_at=received_at)

    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    original_bytes = events_path.read_bytes()
    events_path.unlink()

    result = regenerate_events(db, "run-1", runtime_dir=runtime_dir)

    assert result.converter == "kimi-stream-json"
    assert result.converter_version == "1"
    assert result.event_count == 5
    assert events_path.read_bytes() == original_bytes
