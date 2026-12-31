import hashlib

import pytest

from agentscompare.errors import AgentsCompareError
from agentscompare.events.converters import (
    DEFAULT_CONVERTER,
    ConvertedEvent,
    RawLine,
    convert_line,
    get_converter,
)
from agentscompare.events.envelope import (
    build_envelope,
    parse_envelope_line,
    serialize_envelope,
)

RECEIVED_AT = "2026-12-31T00:00:00+00:00"


def make_envelope() -> dict:
    converted = ConvertedEvent(
        "agent.raw_event",
        {"data": {"message": "你好", "value": 2}},
        None,
    )
    return build_envelope("run-1", 3, 7, converted, RECEIVED_AT)


def assert_corrupt(data: bytes) -> None:
    with pytest.raises(AgentsCompareError) as info:
        parse_envelope_line(data)
    assert info.value.code == "events_corrupt"


@pytest.mark.plan("A-07-AC2")
def test_envelope_has_exact_keys_and_uses_received_at() -> None:
    envelope = make_envelope()

    assert envelope == {
        "run_id": "run-1",
        "sequence": 3,
        "timestamp": RECEIVED_AT,
        "event_type": "agent.raw_event",
        "payload": {"data": {"message": "你好", "value": 2}},
        "raw_artifact_ref": "runs/run-1/raw-events.jsonl#L7",
    }


@pytest.mark.plan("A-07-AC2")
def test_build_envelope_prefers_converter_timestamp() -> None:
    converted = ConvertedEvent("agent.message", {}, "2026-12-30T23:59:59+00:00")

    envelope = build_envelope("run-1", 1, 1, converted, RECEIVED_AT)

    assert envelope["timestamp"] == converted.timestamp


@pytest.mark.plan("A-07-AC2")
def test_serialize_envelope_is_canonical_and_byte_stable() -> None:
    envelope = make_envelope()
    expected = (
        '{"event_type":"agent.raw_event","payload":{"data":{"message":"你好","value":2}},'
        '"raw_artifact_ref":"runs/run-1/raw-events.jsonl#L7","run_id":"run-1",'
        '"sequence":3,"timestamp":"2026-12-31T00:00:00+00:00"}\n'
    ).encode()

    assert serialize_envelope(envelope) == expected
    assert serialize_envelope(envelope) == serialize_envelope(envelope)


@pytest.mark.plan("A-07-AC2")
def test_parse_envelope_line_round_trips_canonical_event() -> None:
    envelope = make_envelope()

    assert parse_envelope_line(serialize_envelope(envelope)) == envelope


@pytest.mark.plan("A-07-AC2")
def test_parse_envelope_line_accepts_null_raw_artifact_ref() -> None:
    envelope = make_envelope()
    envelope["raw_artifact_ref"] = None

    assert parse_envelope_line(serialize_envelope(envelope)) == envelope


@pytest.mark.plan("A-07-AC2")
@pytest.mark.parametrize("data", [b"{", b"\xff", b"[]", b'{"value":NaN}'])
def test_parse_envelope_line_rejects_invalid_json(data: bytes) -> None:
    assert_corrupt(data)


@pytest.mark.plan("A-07-AC2")
@pytest.mark.parametrize("key_change", ["missing", "extra"])
def test_parse_envelope_line_requires_exact_keys(key_change: str) -> None:
    envelope = make_envelope()
    if key_change == "missing":
        del envelope["sequence"]
    else:
        envelope["extra"] = "not allowed"

    assert_corrupt(serialize_envelope(envelope))


@pytest.mark.plan("A-07-AC2")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("run_id", None),
        ("sequence", "3"),
        ("sequence", True),
        ("sequence", 0),
        ("timestamp", None),
        ("event_type", 1),
        ("payload", []),
        ("raw_artifact_ref", 7),
    ],
)
def test_parse_envelope_line_rejects_wrong_types(key: str, value: object) -> None:
    envelope = make_envelope()
    envelope[key] = value

    assert_corrupt(serialize_envelope(envelope))


@pytest.mark.plan("A-07-AC2")
def test_serialize_envelope_rejects_non_json_numbers() -> None:
    envelope = make_envelope()
    envelope["payload"]["value"] = float("nan")

    with pytest.raises(ValueError):
        serialize_envelope(envelope)


@pytest.mark.plan("A-07-AC3")
def test_generic_jsonl_converts_json_object() -> None:
    converter = get_converter(DEFAULT_CONVERTER)
    line = RawLine(4, ' {"answer":42,"text":"你好"} \r'.encode(), RECEIVED_AT)

    assert converter.convert(line) == [
        ConvertedEvent(
            "agent.raw_event",
            {"data": {"answer": 42, "text": "你好"}},
            None,
        )
    ]


@pytest.mark.plan("A-07-AC3")
@pytest.mark.parametrize("data", [b"", b" ", b"\t\r", b"\v\f"])
def test_generic_jsonl_skips_blank_lines(data: bytes) -> None:
    converter = get_converter(DEFAULT_CONVERTER)

    assert converter.convert(RawLine(1, data, RECEIVED_AT)) == []


@pytest.mark.plan("A-07-AC3")
@pytest.mark.parametrize(
    ("data", "error", "message"),
    [
        (b'{"secret":"\xff"}', "invalid_utf8", "line is not valid UTF-8"),
        (b'{"secret":?}', "invalid_json", "line is not valid JSON"),
        (b'["secret"]', "not_object", "line is not a JSON object"),
        (b'{"value":NaN}', "invalid_json", "line is not valid JSON"),
        (b'{"value":Infinity}', "invalid_json", "line is not valid JSON"),
        (b'{"value":"\\ud800"}', "invalid_json", "line is not valid JSON"),
        (b'{"\\ud800":"value"}', "invalid_json", "line is not valid JSON"),
        (b'{"value":1e400}', "invalid_json", "line is not valid JSON"),
        (b'{"value":-1e400}', "invalid_json", "line is not valid JSON"),
    ],
)
def test_generic_jsonl_returns_metadata_only_parse_failure(
    data: bytes, error: str, message: str
) -> None:
    converter = get_converter(DEFAULT_CONVERTER)
    line = RawLine(8, data, RECEIVED_AT)

    events = converter.convert(line)

    assert len(events) == 1
    event = events[0]
    assert event.event_type == "event.parse_failed"
    assert event.timestamp is None
    assert event.payload == {
        "error": error,
        "message": message,
        "raw_line": 8,
        "raw_sha256": hashlib.sha256(data).hexdigest(),
        "raw_length": len(data),
        "converter": "generic-jsonl",
        "converter_version": "1",
    }
    assert "secret" not in str(event.payload)


@pytest.mark.plan("A-07-AC3")
def test_generic_jsonl_accepts_valid_surrogate_pair() -> None:
    converter = get_converter(DEFAULT_CONVERTER)
    line = RawLine(1, b'{"emoji":"\\ud83d\\ude00"}', RECEIVED_AT)

    events = converter.convert(line)

    assert events == [ConvertedEvent("agent.raw_event", {"data": {"emoji": "😀"}}, None)]
    envelope = build_envelope("run-1", 1, line.line_no, events[0], RECEIVED_AT)
    serialized = serialize_envelope(envelope)
    assert "😀".encode() in serialized
    assert parse_envelope_line(serialized) == envelope


@pytest.mark.plan("A-07-AC3")
def test_convert_line_turns_converter_exception_into_parse_failure() -> None:
    class BrokenConverter:
        name = "broken"
        version = "3"

        def convert(self, line: RawLine) -> list[ConvertedEvent]:
            raise RuntimeError(f"sensitive content: {line.data!r}")

    line = RawLine(2, b'{"secret":true}', RECEIVED_AT)

    events = convert_line(BrokenConverter(), line)

    assert len(events) == 1
    assert events[0].event_type == "event.parse_failed"
    assert events[0].payload == {
        "error": "converter_error",
        "message": "converter raised an exception",
        "raw_line": 2,
        "raw_sha256": hashlib.sha256(line.data).hexdigest(),
        "raw_length": len(line.data),
        "converter": "broken",
        "converter_version": "3",
    }
    assert "secret" not in str(events[0].payload)


@pytest.mark.plan("A-07-AC2")
def test_get_converter_rejects_unknown_name() -> None:
    with pytest.raises(AgentsCompareError) as info:
        get_converter("missing")

    assert info.value.code == "unknown_converter"
    assert info.value.details == {"converter": "missing"}


@pytest.mark.plan("A-07-AC2")
@pytest.mark.parametrize("data", [b'{"ok":true}', b"{broken", b"\xff", b""])
def test_conversion_is_deterministic(data: bytes) -> None:
    converter = get_converter(DEFAULT_CONVERTER)
    line = RawLine(5, data, RECEIVED_AT)

    assert converter.convert(line) == converter.convert(line)
    assert convert_line(converter, line) == convert_line(converter, line)
