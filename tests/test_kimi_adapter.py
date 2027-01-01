import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare.adapters import build_kimi_run_config, detect_kimi_version
from agentscompare.adapters.kimi import KimiAdapter
from agentscompare.adapters.kimi_usage import KIMI_USAGE_PARSER_VERSION
from agentscompare.adapters.spi import (
    AgentProfile,
    ExecutionPolicy,
    PreparedRun,
    RunSpec,
    get_adapter,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.run_control import RunControlOptions, execute_run
from agentscompare.runs import create_run, get_run
from agentscompare.sandbox import create_sandbox
from agentscompare.store import connect, migrate

pytestmark = pytest.mark.plan("A-13-AC1")

PROFILE_ROOT = Path(__file__).resolve().parents[1] / "control" / "agent-profiles" / "kimi"
REPLAY_AGENT = Path(__file__).resolve().parent / "kimi_replay_agent.py"
MODEL = "kimi-code/k3.2-flash"
VERSION = "2.11.1"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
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
    for name in GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def source_repo(tmp_path):
    path = tmp_path / "source"
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    git(path, "config", "user.name", "Kimi Adapter Tests")
    git(path, "config", "user.email", "tests@example.invalid")
    (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "baseline")
    return path


@pytest.fixture
def sandbox(source_repo, tmp_path):
    base = git(source_repo, "rev-parse", "HEAD")
    return create_sandbox(source_repo, base, root=tmp_path / "sandboxes", run_id="kimi-test")


def make_adapter(scenario="success", **changes):
    values = {
        "kimi_version": VERSION,
        "default_model": MODEL,
        "profile_root": PROFILE_ROOT,
        "executable": (
            sys.executable,
            str(REPLAY_AGENT),
            "--scenario",
            scenario,
            "--",
        ),
        "cancel_grace_seconds": 0.1,
    }
    values.update(changes)
    return KimiAdapter(**values)


def make_run_spec(run_id="kimi-test", requested_model=None):
    return RunSpec(
        run_id=run_id,
        task_id="kimi-task",
        task_version=1,
        prompt="Replay the controlled Kimi scenario.",
        requested_model=requested_model,
        mode=None,
        timeout_seconds=5.0,
    )


def prepare(adapter, sandbox, spec=None):
    prepared = adapter.prepare(
        spec or make_run_spec(),
        sandbox,
        ExecutionPolicy(),
        AgentProfile("controlled-kimi"),
    )
    assert isinstance(prepared, PreparedRun)
    return prepared


def write_process(prepared):
    (prepared.control_dir / "process.json").write_text(
        json.dumps(
            {
                "pid": 123,
                "pgid": 123,
                "argv": list(prepared.argv),
                "started_at": "2027-01-01T00:00:00.000+00:00",
                "startup_ms": 2,
            }
        ),
        encoding="utf-8",
    )


def write_exit(prepared, **changes):
    data = {
        "exit_code": None,
        "signal": None,
        "ended_at": "2027-01-01T00:00:01.000+00:00",
        "cancelled": False,
        "cancel_reason": None,
        "start_failed": False,
        "start_error": None,
    }
    data.update(changes)
    (prepared.control_dir / "exit.json").write_text(json.dumps(data), encoding="utf-8")


def test_detect_kimi_version_returns_stripped_stdout(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="  2.11.1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    assert detect_kimi_version(("kimi", "wrapper"), env={"A": "B"}) == VERSION
    assert calls[0][0] == ["kimi", "wrapper", "--version"]
    assert calls[0][1]["env"] == {"A": "B"}


@pytest.mark.parametrize("failure", ["exit", "empty", "os_error"])
def test_detect_kimi_version_failures_use_stable_error(monkeypatch, failure):
    def run(*args, **kwargs):
        if failure == "os_error":
            raise FileNotFoundError("missing kimi")
        return SimpleNamespace(
            returncode=1 if failure == "exit" else 0,
            stdout="" if failure == "empty" else "unexpected",
            stderr="version failed",
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AgentsCompareError) as caught:
        detect_kimi_version()
    assert caught.value.code == "kimi_version_unavailable"


def test_prepare_pins_invocation_environment_and_config_hash(sandbox, monkeypatch):
    monkeypatch.setenv("GIT_DIR", "must-not-leak")
    adapter = make_adapter()

    prepared = prepare(adapter, sandbox)
    config = build_kimi_run_config(
        adapter,
        model=MODEL,
        comparison_group_id="comparison-1",
        run_order=2,
        lifecycle_stage="review_fix",
    )

    assert prepared.argv[:6] == (
        sys.executable,
        str(REPLAY_AGENT),
        "--scenario",
        "success",
        "--",
        "-m",
    )
    assert prepared.argv[6] == MODEL
    assert prepared.argv[7:9] == ("-p", prepared.run_spec.prompt)
    assert prepared.argv[9:11] == ("--output-format", "stream-json")
    assert "--agent-file" in prepared.argv
    assert "--skills-dir" in prepared.argv
    assert not {"--yolo", "--auto", "--plan"} & set(prepared.argv)
    assert prepared.cwd == sandbox.repo_dir
    assert prepared.control_dir == sandbox.path / "adapter"
    assert prepared.env["TMPDIR"] == str(sandbox.tmp_dir)
    assert prepared.env["KIMI_CODE_HOME"] == str(prepared.control_dir / "kimi-home")
    assert all(name not in prepared.env for name in GIT_ENV_VARS)
    assert prepared.converter_name == "kimi-stream-json"
    assert json.loads(json.dumps(prepared.state)) == dict(prepared.state)
    assert prepared.state == {
        "model": MODEL,
        "kimi_version": VERSION,
        "effective_config_hash": config.effective_config_hash,
        "kimi_home": str(prepared.control_dir / "kimi-home"),
        "profile_root": str(PROFILE_ROOT),
    }
    assert Path(prepared.state["kimi_home"]).is_dir()
    assert config.agent_type == "kimi"
    assert config.agent_version == VERSION
    assert config.adapter_version == "1"
    assert config.requested_model == MODEL
    assert config.comparison_group_id == "comparison-1"
    assert config.run_order == 2
    assert config.lifecycle_stage == "review_fix"


def test_requested_model_overrides_default_model(sandbox):
    requested = "kimi-code/another-model"
    adapter = make_adapter()

    prepared = prepare(adapter, sandbox, make_run_spec(requested_model=requested))
    config = build_kimi_run_config(adapter, model=requested)

    assert prepared.state["model"] == requested
    assert prepared.state["effective_config_hash"] == config.effective_config_hash
    assert prepared.argv[prepared.argv.index("-m") + 1] == requested


@pytest.mark.parametrize("model", [None, "", " "])
def test_prepare_requires_a_model(sandbox, model):
    adapter = make_adapter(default_model=model)

    with pytest.raises(AgentsCompareError) as caught:
        prepare(adapter, sandbox)

    assert caught.value.code == "kimi_model_required"


def test_lazy_adapter_registry_constructs_kimi_adapter():
    adapter = get_adapter("kimi", kimi_version=VERSION, default_model=MODEL)

    assert isinstance(adapter, KimiAdapter)
    assert adapter.kimi_version == VERSION
    assert adapter.default_model == MODEL


@pytest.mark.plan("A-15-AC1")
def test_success_replay_collects_session_id_and_preserves_session_file(sandbox):
    adapter = make_adapter("success")
    prepared = prepare(adapter, sandbox)
    process = adapter.start(prepared)
    try:
        events = list(adapter.stream_events(process))
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            adapter.cancel(process, "test cleanup")

    result = adapter.collect(prepared)

    assert len(events) == 5
    assert result.agent_session_id == SESSION_ID
    assert result.delivery == "confirmed"
    assert result.native_status == "completed"
    assert result.exit_code == 0
    assert result.native_error is None
    assert (sandbox.repo_dir / "A11_PROBE.txt").read_text(encoding="utf-8") == (
        "A-11\nwrite-file-ok\n"
    )
    wire = (
        Path(prepared.state["kimi_home"])
        / "sessions"
        / "wd_replay"
        / SESSION_ID
        / "agents"
        / "main"
        / "wire.jsonl"
    )
    assert wire.is_file()

    usage = adapter.collect_usage(prepared)
    assert [(record.kind, record.quantity) for record in usage.records] == [
        ("input", 1623),
        ("output", 224),
        ("cache_creation", 0),
        ("input", 282),
        ("output", 51),
        ("cache_read", 1623),
        ("cache_creation", 0),
    ]
    for record in usage.records:
        assert record.channel == "session_file"
        assert record.unit == "token"
        assert record.model == MODEL
        assert record.parser_version == KIMI_USAGE_PARSER_VERSION
    assert adapter.usage_source_files(prepared) == (
        ("kimi-session/agents/main/wire.jsonl", wire.resolve()),
    )


def test_collect_start_failure_is_not_sent_failed(sandbox):
    adapter = make_adapter()
    prepared = prepare(adapter, sandbox)
    write_exit(prepared, start_failed=True, start_error="executable not found")

    result = adapter.collect(prepared)

    assert result.delivery == "not_sent"
    assert result.native_status == "failed"
    assert result.native_error == "executable not found"


def test_collect_model_unavailable_uses_stderr_tail(sandbox):
    adapter = make_adapter("model_not_found")
    prepared = prepare(adapter, sandbox)
    write_process(prepared)
    write_exit(prepared, exit_code=1)
    (prepared.control_dir / "stdout.log").write_bytes(
        b"bad line\n" + b'{"role":"meta","type":"system.version","version":"2.11.1"}\n'
    )
    stderr = b"x" * 4100 + "model does not exist: \xe9".encode("latin-1")
    (prepared.control_dir / "stderr.log").write_bytes(stderr)

    result = adapter.collect(prepared)

    assert result.delivery == "not_sent"
    assert result.native_status == "failed"
    assert result.native_error == "model_unavailable: " + stderr[-4000:].decode(
        "utf-8", errors="replace"
    )


def test_collect_resume_hint_without_session_id_is_not_model_unavailable(sandbox):
    adapter = make_adapter("model_not_found")
    prepared = prepare(adapter, sandbox)
    write_process(prepared)
    write_exit(prepared, exit_code=1)
    (prepared.control_dir / "stdout.log").write_text(
        '{"role":"meta","type":"session.resume_hint"}\n', encoding="utf-8"
    )
    (prepared.control_dir / "stderr.log").write_text("agent failure", encoding="utf-8")

    result = adapter.collect(prepared)

    assert result.delivery == "confirmed"
    assert result.native_status == "failed"
    assert result.agent_session_id is None
    assert not result.native_error.startswith("model_unavailable: ")


def test_collect_midrun_nonzero_exit_is_confirmed_failed(sandbox):
    adapter = make_adapter("agent_error")
    prepared = prepare(adapter, sandbox)
    write_process(prepared)
    write_exit(prepared, exit_code=1)
    (prepared.control_dir / "stdout.log").write_text(
        '{"role":"assistant","content":"started"}\n', encoding="utf-8"
    )
    (prepared.control_dir / "stderr.log").write_text("midrun failure", encoding="utf-8")

    result = adapter.collect(prepared)

    assert result.delivery == "confirmed"
    assert result.native_status == "failed"
    assert result.native_error == "midrun failure"


@pytest.mark.parametrize(
    "exit_changes",
    [
        {"exit_code": None, "signal": 15},
        {"exit_code": 0, "cancelled": True, "cancel_reason": "user cancelled"},
    ],
    ids=["signal", "cancelled"],
)
def test_collect_cancel_or_signal_is_confirmed_interrupted(sandbox, exit_changes):
    adapter = make_adapter("hang")
    prepared = prepare(adapter, sandbox)
    write_process(prepared)
    write_exit(prepared, **exit_changes)

    result = adapter.collect(prepared)

    assert result.delivery == "confirmed"
    assert result.native_status == "interrupted"


def test_collect_without_exit_metadata_is_confirmed_unknown(sandbox):
    adapter = make_adapter()
    prepared = prepare(adapter, sandbox)
    write_process(prepared)

    result = adapter.collect(prepared)

    assert result.delivery == "confirmed"
    assert result.native_status == "unknown"


@pytest.fixture
def run_context(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "control").mkdir(parents=True)
    (workspace / "projects").mkdir()
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    repo = workspace / "projects" / "source"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.name", "Kimi Run Tests")
    git(repo, "config", "user.email", "tests@example.invalid")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    base_commit = git(repo, "rev-parse", "HEAD")

    conn = connect(tmp_path / "state.db")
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
        "VALUES ('kimi-task', 1, 'r1', 1, 'T', 'g', '[]', ?, '[]', '[]', '{}', "
        "'feature', 'S', 0, '{}', 'ready', '2027-01-01T00:00:00Z')",
        (base_commit,),
    )
    yield SimpleNamespace(
        conn=conn,
        task_id="kimi-task",
        runtime_dir=tmp_path / "runtime",
        sandbox_root=tmp_path / "run-sandboxes",
    )
    conn.close()


def control_options():
    return RunControlOptions(
        grace_seconds=0.05,
        heartbeat_interval=0.02,
        lease_ttl=2.0,
        poll_interval=0.01,
    )


@pytest.mark.plan("A-13-AC3")
def test_model_not_found_execute_run_preserves_error_and_artifacts(run_context):
    adapter = make_adapter("model_not_found")
    model = "kimi-code/missing-model"
    config = build_kimi_run_config(adapter, model=model)
    run = create_run(
        run_context.conn,
        run_context.task_id,
        config,
        runtime_dir=run_context.runtime_dir,
    )
    spec = make_run_spec(run.id, requested_model=model)

    outcome = execute_run(
        run_context.conn,
        run.id,
        adapter,
        spec,
        policy=ExecutionPolicy(),
        profile=AgentProfile("controlled-kimi"),
        options=control_options(),
        runtime_dir=run_context.runtime_dir,
        sandbox_root=run_context.sandbox_root,
    )

    stored = get_run(run_context.conn, run.id)
    assert outcome.status == stored.status == "failed"
    assert outcome.candidate.delivery == stored.delivery == "not_sent"
    assert outcome.candidate.native_status == stored.native_status == "failed"
    assert outcome.candidate.native_error is not None
    assert outcome.candidate.native_error.startswith("model_unavailable: ")
    assert "model 'missing-model' does not exist" in outcome.candidate.native_error
    artifact_paths = {
        row["path"]
        for row in run_context.conn.execute(
            "SELECT path FROM artifact WHERE run_id = ?", (run.id,)
        )
    }
    assert f"runs/{run.id}/stderr.log" in artifact_paths
    stderr = (run_context.runtime_dir / "runs" / run.id / "stderr.log").read_text(
        encoding="utf-8"
    )
    assert "model 'missing-model' does not exist" in stderr
