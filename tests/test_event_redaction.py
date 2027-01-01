import copy
import hashlib
import json
import stat

import pytest

from agentscompare.events import EventRecorder, parse_envelope_line, regenerate_events
from agentscompare.redaction import REDACTION_VERSION
from agentscompare.store import connect, migrate

RECEIVED_AT = "2026-12-31T00:00:00+00:00"
CONVERTERS = ["generic-jsonl", "kimi-stream-json"]
API_KEY = "dict-api-key-secret"
BEARER_TOKEN = "dict-bearer-secret"
COOKIE = "dict-cookie-secret"
PASSWORD = "dict-password-secret"
EMAIL = "person@example.com"
ENV_API_KEY = "environment-api-key-secret"
SK_API_KEY = "sk-ant-abcdefghijklmnop"
TEXT_BEARER_TOKEN = "text-bearer-secret"
TEXT_COOKIE = "text-cookie-secret"
ACCESS_TOKEN = "access-token-secret"
AWS_ACCESS_KEY = f"AKIA{'A1' * 8}"
GITHUB_TOKEN = f"ghp_{'a' * 36}"
GITHUB_PAT = f"github_pat_{'A' * 22}"
SLACK_TOKEN = f"xoxb-{'a' * 10}"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature_value"
PRIVATE_KEY_BODY = "c2VjcmV0LWxpbmUtMQ=="
PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    f"{PRIVATE_KEY_BODY}\n"
    "-----END RSA PRIVATE KEY-----"
)
SAFE_VALUES = {
    "sha1": "a" * 40,
    "sha256": "0123456789abcdef" * 4,
    "uuid": "123e4567-e89b-42d3-a456-426614174000",
    "timestamp": "2026-12-16T16:00:00Z",
    "run_id": "run_01J6X7M8V0K2N4P6Q8R0T2W4Y6",
    "path": "/home/user/project/src/file.py",
    "reference": "runs/run-1/raw-events.jsonl#L9",
    "count": 7,
    "enabled": True,
    "nothing": None,
}
SENSITIVE_STRINGS = [
    API_KEY,
    BEARER_TOKEN,
    COOKIE,
    PASSWORD,
    EMAIL,
    ENV_API_KEY,
    SK_API_KEY,
    TEXT_BEARER_TOKEN,
    TEXT_COOKIE,
    ACCESS_TOKEN,
    AWS_ACCESS_KEY,
    GITHUB_TOKEN,
    GITHUB_PAT,
    SLACK_TOKEN,
    JWT,
    PRIVATE_KEY_BODY,
]


def sensitive_record():
    return {
        "role": "meta",
        "type": "test.sensitive",
        "api_key": API_KEY,
        "authorization": f"Bearer {BEARER_TOKEN}",
        "cookie": f"session={COOKIE}",
        "password": PASSWORD,
        "contact": f"Contact {EMAIL}",
        "details": [
            f"KIMI_API_KEY={ENV_API_KEY}",
            f"prefix {SK_API_KEY}",
            f"Bearer {TEXT_BEARER_TOKEN}",
            f"Set-Cookie: session={TEXT_COOKIE}; Path=/",
            f"access_token={ACCESS_TOKEN}",
            AWS_ACCESS_KEY,
            GITHUB_TOKEN,
            GITHUB_PAT,
            SLACK_TOKEN,
            JWT,
            PRIVATE_KEY,
        ],
        "safe": copy.deepcopy(SAFE_VALUES),
    }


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


def event_file_rows(path):
    data = path.read_bytes()
    return [parse_envelope_line(line) for line in data.split(b"\n")[:-1]] if data else []


def assert_no_sensitive_values(events_path, rows, additional=()):
    derived_text = events_path.read_text(encoding="utf-8")
    sqlite_text = "\n".join(row["payload"] for row in rows)
    for value in [*SENSITIVE_STRINGS, *additional]:
        assert value not in derived_text
        assert value not in sqlite_text


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize("converter", CONVERTERS)
def test_record_and_append_redact_every_category_without_changing_envelope(
    db, runtime_dir, converter
):
    raw_line = json.dumps(sensitive_record()).encode()
    appended = {
        "run_id": "run-1",
        "sequence": 2,
        "timestamp": RECEIVED_AT,
        "event_type": "agent.message",
        "payload": {
            "content": "Contact append@example.com",
            "api_key": "append-api-key-secret",
            "nested": {"password": "append-password-secret"},
        },
        "raw_artifact_ref": None,
    }
    original_appended = copy.deepcopy(appended)

    with EventRecorder(db, "run-1", converter=converter, runtime_dir=runtime_dir) as recorder:
        recorded = recorder.record_raw_line(raw_line, received_at=RECEIVED_AT)
        recorder.append_events([appended])
        recorder.append_events([appended])

        events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
        file_rows = event_file_rows(events_path)
        recorder.append_events([file_rows[1]])

    assert len(recorded) == 1
    assert recorded[0]["run_id"] == "run-1"
    assert recorded[0]["sequence"] == 1
    assert recorded[0]["timestamp"] == RECEIVED_AT
    assert recorded[0]["event_type"] == "agent.raw_event"
    assert recorded[0]["raw_artifact_ref"] == "runs/run-1/raw-events.jsonl#L1"

    data = recorded[0]["payload"]["data"]
    assert data["api_key"] == "[REDACTED:api_key]"
    assert data["authorization"] == "[REDACTED:bearer_token]"
    assert data["cookie"] == "[REDACTED:cookie]"
    assert data["password"] == "[REDACTED:secret]"
    assert data["contact"] == "Contact [REDACTED:email]"
    assert data["details"] == [
        "KIMI_API_KEY=[REDACTED:api_key]",
        "prefix [REDACTED:api_key]",
        "Bearer [REDACTED:bearer_token]",
        "Set-Cookie: [REDACTED:cookie]",
        "access_token=[REDACTED:secret]",
        "[REDACTED:secret]",
        "[REDACTED:secret]",
        "[REDACTED:secret]",
        "[REDACTED:secret]",
        "[REDACTED:secret]",
        "[REDACTED:secret]",
    ]
    assert data["safe"] == SAFE_VALUES
    assert file_rows[0] == recorded[0]
    assert file_rows[1]["payload"] == {
        "content": "Contact [REDACTED:email]",
        "api_key": "[REDACTED:api_key]",
        "nested": {"password": "[REDACTED:secret]"},
    }
    assert appended == original_appended

    rows = db.execute(
        "SELECT payload FROM event WHERE run_id = 'run-1' ORDER BY sequence"
    ).fetchall()
    assert [json.loads(row["payload"]) for row in rows] == [row["payload"] for row in file_rows]
    assert_no_sensitive_values(
        events_path,
        rows,
        ["append@example.com", "append-api-key-secret", "append-password-secret"],
    )


@pytest.mark.plan("A-16-AC2")
@pytest.mark.parametrize("converter", CONVERTERS)
def test_raw_bytes_permissions_regeneration_and_redaction_version(
    db, runtime_dir, converter
):
    raw_line = json.dumps(sensitive_record()).encode()
    with EventRecorder(db, "run-1", converter=converter, runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(raw_line, received_at=RECEIVED_AT)

    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    original_events = events_path.read_bytes()
    assert raw_path.read_bytes() == raw_line + b"\n"
    assert stat.S_IMODE(raw_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(events_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    raw_index = db.execute(
        "SELECT * FROM raw_event_line WHERE run_id = 'run-1' AND line_no = 1"
    ).fetchone()
    assert raw_index["received_at"] == RECEIVED_AT
    assert raw_index["byte_offset"] == 0
    assert raw_index["byte_length"] == len(raw_line)
    assert raw_index["sha256"] == hashlib.sha256(raw_line).hexdigest()

    conversion = db.execute(
        "SELECT redaction_version FROM event_conversion WHERE run_id = 'run-1'"
    ).fetchone()
    assert conversion["redaction_version"] == REDACTION_VERSION
    events_path.unlink()

    result = regenerate_events(db, "run-1", runtime_dir=runtime_dir)

    assert result.converter == converter
    assert result.converter_version == "1"
    assert result.redaction_version == REDACTION_VERSION
    assert result.event_count == 1
    assert result.sha256 == hashlib.sha256(original_events).hexdigest()
    assert events_path.read_bytes() == original_events
    assert raw_path.read_bytes() == raw_line + b"\n"
    assert stat.S_IMODE(raw_path.stat().st_mode) == 0o600
    conversion = db.execute(
        "SELECT redaction_version FROM event_conversion WHERE run_id = 'run-1'"
    ).fetchone()
    assert conversion["redaction_version"] == REDACTION_VERSION
