import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentscompare.adapters.kimi import KimiAdapter
from agentscompare.adapters.kimi_usage import KIMI_USAGE_PARSER_VERSION
from agentscompare.adapters.spi import (
    AgentProfile,
    Capability,
    ExecutionPolicy,
    RunSpec,
    Unsupported,
    UsageRecord,
    UsageRecords,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.metering import collect_run_usage
from agentscompare.pricebook import load_price_book, register_price_book
from agentscompare.run_control import RunControlOptions, execute_run, load_prepared
from agentscompare.runs import RunConfig, create_run, get_run, transition_run
from agentscompare.store import connect, migrate

ROOT = Path(__file__).resolve().parents[1]
PROFILE_ROOT = ROOT / "control" / "agent-profiles" / "kimi"
REPLAY_AGENT = ROOT / "tests" / "kimi_replay_agent.py"
PRICE_BOOK = ROOT / "tests" / "fixtures" / "pricing" / "test-price-book.yaml"
WIRE_FIXTURE = ROOT / "tests" / "fixtures" / "kimi" / "2.11.1" / "session-write-file.jsonl"
MODEL = "kimi-code/k3.2-flash"
VERSION = "2.11.1"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
EXPECTED_USAGE = [
    ("input", 1623, 15),
    ("output", 224, 15),
    ("cache_creation", 0, 15),
    ("input", 282, 22),
    ("output", 51, 22),
    ("cache_read", 1623, 22),
    ("cache_creation", 0, 22),
]


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def context(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "control" / "pricing").mkdir(parents=True)
    (workspace / "projects").mkdir()
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_DIR", str(runtime_dir))

    repo = workspace / "projects" / "source"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.name", "Metering Tests")
    git(repo, "config", "user.email", "tests@example.invalid")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    base_commit = git(repo, "rev-parse", "HEAD")

    conn = connect(runtime_dir / "state.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('p1', 'demo', 'projects/source', 'main', '2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) VALUES ('r1', 1, 'p1', 'R', 'r.yaml', 'h', '[]', 'draft', "
        "'2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, task_class, "
        "size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('metering-task', 1, 'r1', 1, 'T', 'g', '[]', ?, '[]', '[]', '{}', "
        "'feature', 'S', 0, '{}', 'ready', '2027-01-01T00:00:00Z')",
        (base_commit,),
    )
    yield SimpleNamespace(
        conn=conn,
        workspace=workspace,
        runtime_dir=runtime_dir,
        sandbox_root=tmp_path / "sandboxes",
        tmp_path=tmp_path,
    )
    conn.close()


def make_adapter(scenario="success"):
    return KimiAdapter(
        kimi_version=VERSION,
        default_model=MODEL,
        profile_root=PROFILE_ROOT,
        executable=(sys.executable, str(REPLAY_AGENT), "--scenario", scenario, "--"),
        cancel_grace_seconds=0.1,
    )


def execute_replay(context):
    adapter = make_adapter()
    run = create_run(
        context.conn,
        "metering-task",
        RunConfig(
            agent_type="kimi",
            requested_model=MODEL,
            mode=None,
            agent_version=VERSION,
            adapter_version="1",
        ),
        runtime_dir=context.runtime_dir,
    )
    spec = RunSpec(
        run_id=run.id,
        task_id="metering-task",
        task_version=1,
        prompt="Replay the controlled Kimi scenario.",
        requested_model=MODEL,
        mode=None,
        timeout_seconds=5.0,
    )
    outcome = execute_run(
        context.conn,
        run.id,
        adapter,
        spec,
        policy=ExecutionPolicy(),
        profile=AgentProfile("controlled-kimi"),
        options=RunControlOptions(
            grace_seconds=0.05,
            heartbeat_interval=0.02,
            lease_ttl=2.0,
            poll_interval=0.01,
        ),
        runtime_dir=context.runtime_dir,
        sandbox_root=context.sandbox_root,
    )
    assert outcome.status == "succeeded"
    return run


def run_cli(run_id: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "agentscompare",
            "--json",
            "usage",
            "collect",
            "--run",
            run_id,
            *args,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=15,
    )


class StaticAdapter:
    def __init__(self, result):
        self.result = result

    def collect_usage(self, prepared):
        return self.result


def static_usage(model=MODEL):
    return UsageRecords(
        (
            UsageRecord(
                channel="session_file",
                unit="token",
                kind="input",
                quantity=7,
                model=model,
                source_ref="runs/run/usage-source#L1",
                parser_version="static/1",
            ),
        )
    )


def create_static_run(context, **config_changes):
    values = {
        "agent_type": "kimi",
        "requested_model": MODEL,
        "mode": None,
        "agent_version": VERSION,
    }
    values.update(config_changes)
    run = create_run(
        context.conn,
        "metering-task",
        RunConfig(**values),
        runtime_dir=context.runtime_dir,
    )
    for status in ("preparing", "running", "collecting", "succeeded"):
        transition_run(context.conn, run.id, status)
    return get_run(context.conn, run.id)


def collect_static(context, run, result=None, **kwargs):
    return collect_run_usage(
        context.conn,
        run.id,
        adapter=StaticAdapter(result or static_usage()),
        prepared=SimpleNamespace(),
        runtime_dir=context.runtime_dir,
        **kwargs,
    )


@pytest.mark.plan("A-15-AC1")
def test_replay_run_collects_reported_usage_archives_and_is_idempotent(context):
    run = execute_replay(context)

    result = collect_run_usage(context.conn, run.id, runtime_dir=context.runtime_dir)

    rows = context.conn.execute(
        "SELECT * FROM usage WHERE run_id = ? ORDER BY sequence", (run.id,)
    ).fetchall()
    assert [(row["token_type"], row["quantity"]) for row in rows] == [
        (kind, quantity) for kind, quantity, _line in EXPECTED_USAGE
    ]
    assert [row["raw_ref"] for row in rows] == [
        f"runs/{run.id}/kimi-session/agents/main/wire.jsonl#L{line}"
        for _kind, _quantity, line in EXPECTED_USAGE
    ]
    for row in rows:
        assert row["channel"] == "session_file"
        assert row["unit"] == "token"
        assert row["source"] == "reported"
        assert row["model"] == MODEL
        assert row["parser_version"] == KIMI_USAGE_PARSER_VERSION
    assert result.usage_source == "reported"
    assert result.unavailable_reason is None

    artifact_dir = context.runtime_dir / "runs" / run.id
    wire_path = artifact_dir / "kimi-session" / "agents" / "main" / "wire.jsonl"
    usage_path = artifact_dir / "usage.jsonl"
    assert wire_path.read_bytes() == WIRE_FIXTURE.read_bytes()
    usage_bytes = usage_path.read_bytes()
    usage_lines = [json.loads(line) for line in usage_bytes.splitlines()]
    assert [(line["kind"], line["quantity"]) for line in usage_lines] == [
        (kind, quantity) for kind, quantity, _line in EXPECTED_USAGE
    ]
    artifacts = {
        row["path"]: row["kind"]
        for row in context.conn.execute(
            "SELECT path, kind FROM artifact WHERE run_id = ? AND path IN (?, ?)",
            (
                run.id,
                f"runs/{run.id}/kimi-session/agents/main/wire.jsonl",
                f"runs/{run.id}/usage.jsonl",
            ),
        )
    }
    assert artifacts == {
        f"runs/{run.id}/kimi-session/agents/main/wire.jsonl": "raw_log",
        f"runs/{run.id}/usage.jsonl": "usage",
    }
    costs = context.conn.execute(
        "SELECT * FROM cost_record WHERE run_id = ? ORDER BY rowid", (run.id,)
    ).fetchall()
    assert [(row["resource"], row["consumed_quantity"]) for row in costs] == [
        (MODEL, 1905),
        (MODEL, 275),
        (MODEL, 0),
        (MODEL, 1623),
    ]
    assert all(row["list_cost"] is None for row in costs)
    assert all(row["billed_cost"] is None and row["effective_cost"] is None for row in costs)
    artifact_ids_before = [
        row["id"]
        for row in context.conn.execute(
            "SELECT id FROM artifact WHERE run_id = ? ORDER BY id", (run.id,)
        )
    ]

    repeated = collect_run_usage(context.conn, run.id, runtime_dir=context.runtime_dir)

    assert repeated.usage == result.usage
    assert usage_path.read_bytes() == usage_bytes
    assert context.conn.execute(
        "SELECT COUNT(*) FROM usage WHERE run_id = ?", (run.id,)
    ).fetchone()[0] == len(EXPECTED_USAGE)
    assert context.conn.execute(
        "SELECT COUNT(*) FROM cost_record WHERE run_id = ?", (run.id,)
    ).fetchone()[0] == 4
    assert [
        row["id"]
        for row in context.conn.execute(
            "SELECT id FROM artifact WHERE run_id = ? ORDER BY id", (run.id,)
        )
    ] == artifact_ids_before


@pytest.mark.plan("A-15-AC2")
def test_missing_model_price_is_null_in_database_and_cli_json(context):
    run = execute_replay(context)

    proc = run_cli(run.id, "--price-book", str(PRICE_BOOK))

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)["data"]
    assert data["usage_source"] == "reported"
    assert data["price_book_version"] == "test-2026.01"
    assert len(data["cost_records"]) == 4
    assert all(record["list_cost"] is None for record in data["cost_records"])
    assert all(record["billed_cost"] is None for record in data["cost_records"])
    assert all(record["effective_cost"] is None for record in data["cost_records"])
    assert context.conn.execute(
        "SELECT COUNT(*) FROM cost_record WHERE run_id = ? AND list_cost IS NOT NULL", (run.id,)
    ).fetchone()[0] == 0


@pytest.mark.plan("A-15-AC2")
def test_matching_prices_use_exact_decimal_amounts(context):
    run = execute_replay(context)
    adapter = make_adapter()
    prepared = load_prepared(Path(get_run(context.conn, run.id).sandbox_path))
    wire = Path(adapter.usage_source_files(prepared)[0][1])
    lines = []
    for raw_line in wire.read_text(encoding="utf-8").splitlines():
        value = json.loads(raw_line)
        if value.get("type") == "usage.record":
            value["model"] = "kimi-for-testing"
        lines.append(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    wire.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = collect_run_usage(
        context.conn,
        run.id,
        adapter=adapter,
        prepared=prepared,
        price_book_path=PRICE_BOOK,
        runtime_dir=context.runtime_dir,
    )

    assert [record["list_cost"] for record in result.cost_records] == [
        "0.001905",
        "0.0006875",
        "0",
        "0.0001623",
    ]
    stored = context.conn.execute(
        "SELECT list_cost FROM cost_record WHERE run_id = ? ORDER BY rowid", (run.id,)
    ).fetchall()
    assert [row["list_cost"] for row in stored] == [
        "0.001905",
        "0.0006875",
        "0",
        "0.0001623",
    ]


@pytest.mark.plan("A-15-AC3")
def test_default_implementation_run_sets_cost_lifecycle_without_cli_option(context):
    run = create_static_run(context)

    result = collect_static(context, run)

    assert run.lifecycle_stage == "implementation"
    assert all(record["lifecycle_stage"] == "implementation" for record in result.cost_records)
    help_result = subprocess.run(
        [sys.executable, "-m", "agentscompare", "usage", "collect", "--help"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=10,
    )
    assert help_result.returncode == 0, help_result.stderr
    assert "--lifecycle-stage" not in help_result.stdout


def test_missing_session_file_records_unavailable_usage_and_cost(context):
    run = execute_replay(context)
    prepared = load_prepared(Path(get_run(context.conn, run.id).sandbox_path))
    wire = Path(make_adapter().usage_source_files(prepared)[0][1])
    wire.unlink()

    proc = run_cli(run.id)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)["data"]
    assert data["usage_source"] == "unavailable"
    assert data["unavailable_reason"] == "wire_missing"
    assert len(data["usage"]) == 1
    assert data["usage"][0]["source"] == "unavailable"
    assert data["usage"][0]["quantity"] is None
    assert data["usage"][0]["token_type"] is None
    assert len(data["cost_records"]) == 1
    assert data["cost_records"][0]["consumed_quantity"] is None
    assert data["cost_records"][0]["list_cost"] is None
    assert data["cost_records"][0]["billed_cost"] is None
    assert data["cost_records"][0]["effective_cost"] is None
    usage = context.conn.execute("SELECT * FROM usage WHERE run_id = ?", (run.id,)).fetchone()
    assert usage["source"] == "unavailable"
    assert usage["quantity"] is None
    assert usage["token_type"] is None


def test_unsupported_usage_writes_no_usage_row_and_one_unavailable_cost(context):
    run = create_static_run(context)
    unsupported = Unsupported(Capability.supports_usage_report, "adapter has no usage data")

    result = collect_static(context, run, unsupported)

    assert result.usage_source == "unavailable"
    assert result.unavailable_reason == "adapter has no usage data"
    assert result.usage == ()
    assert context.conn.execute(
        "SELECT COUNT(*) FROM usage WHERE run_id = ?", (run.id,)
    ).fetchone()[0] == 0
    assert len(result.cost_records) == 1
    assert result.cost_records[0]["list_cost"] is None
    usage_artifact = context.runtime_dir / "runs" / run.id / "usage.jsonl"
    assert json.loads(usage_artifact.read_text(encoding="utf-8")) == {
        "channel": None,
        "model": None,
        "parser_version": None,
        "quantity": None,
        "raw_ref": None,
        "reason": "adapter has no usage data",
        "source": "unavailable",
        "token_type": None,
        "unit": None,
    }


def test_unfinished_run_and_price_book_mismatch_use_stable_errors(context):
    unfinished = create_run(
        context.conn,
        "metering-task",
        RunConfig(agent_type="kimi", requested_model=MODEL, mode=None, agent_version=VERSION),
        runtime_dir=context.runtime_dir,
    )
    with pytest.raises(AgentsCompareError) as not_finished:
        collect_static(context, unfinished)
    assert not_finished.value.code == "run_not_finished"

    register_price_book(context.conn, load_price_book(PRICE_BOOK))
    run = create_static_run(context, price_book_version="test-2026.01")
    other_data = yaml.safe_load(PRICE_BOOK.read_text(encoding="utf-8"))
    other_data["version"] = "other-2026.01"
    other_path = context.workspace / "control" / "pricing" / "price-book-other.yaml"
    other_path.write_text(yaml.safe_dump(other_data, sort_keys=False), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as mismatch:
        collect_static(context, run, price_book_path=other_path)

    assert mismatch.value.code == "price_book_mismatch"
    assert mismatch.value.details == {
        "run_id": run.id,
        "run_price_book_version": "test-2026.01",
        "price_book_version": "other-2026.01",
    }
    assert context.conn.execute(
        "SELECT COUNT(*) FROM usage WHERE run_id = ?", (run.id,)
    ).fetchone()[0] == 0


def test_changed_frozen_price_book_makes_only_cost_unavailable(context):
    book_path = context.workspace / "control" / "pricing" / "price-book-frozen.yaml"
    book_path.write_bytes(PRICE_BOOK.read_bytes())
    register_price_book(context.conn, load_price_book(book_path))
    run = create_static_run(context, price_book_version="test-2026.01")
    book_path.write_text(book_path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

    result = collect_static(context, run)

    assert result.usage_source == "reported"
    assert result.unavailable_reason == "price_book_hash_mismatch"
    assert result.price_book_version is None
    assert result.cost_records[0]["list_cost"] is None
    assert result.cost_records[0]["currency"] is None
    assert result.cost_records[0]["price_book_version"] is None


def test_unknown_agent_cannot_auto_construct_usage_adapter(context):
    run = create_static_run(context, agent_type="other")

    with pytest.raises(AgentsCompareError) as caught:
        collect_run_usage(context.conn, run.id, runtime_dir=context.runtime_dir)

    assert caught.value.code == "usage_adapter_unavailable"
