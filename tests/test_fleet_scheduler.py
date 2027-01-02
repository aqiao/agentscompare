import base64
import importlib.util
import io
import json
import os
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/fleet_scheduler.py"
SPEC = importlib.util.spec_from_file_location("fleet_scheduler", SCRIPT)
fleet = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(fleet)


def sample_plan():
    return {
        "summary": "先接口后页面",
        "shared_context": "POST /login 使用 email/password，错误码 AUTH_FAILED",
        "tasks": [
            {
                "id": "api",
                "role": "backend",
                "title": "登录 API",
                "goal": "实现并验证登录接口",
                "depends_on": [],
            },
            {
                "id": "page",
                "role": "frontend",
                "title": "登录页面",
                "goal": "接入登录 API",
                "depends_on": ["api"],
            },
        ],
    }


def test_extract_json_handles_nested_findings():
    payload = {
        "verdict": "REQUEST_CHANGES",
        "summary": "错误码不一致",
        "findings": [{"severity": "major", "file": "src/api.py", "line": 4}],
    }
    text = f"前言\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```\n结束"

    parsed = fleet.extract_json(text, "verdict")

    assert parsed["findings"][0]["file"] == "src/api.py"


def test_validate_plan_normalizes_dependencies_and_context():
    plan = fleet.validate_plan(sample_plan())

    assert [task["id"] for task in plan["tasks"]] == ["api", "page"]
    assert plan["tasks"][1]["depends_on"] == ["api"]
    assert plan["shared_context"].startswith("POST /login")


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda plan: plan["tasks"][0].update(role="controller"), "frontend 或 backend"),
        (lambda plan: plan["tasks"][0].update(depends_on=["missing"]), "不存在的任务"),
        (lambda plan: plan["tasks"][0].update(depends_on=["api"]), "依赖自己"),
        (
            lambda plan: plan["tasks"][0].update(depends_on=["page"]),
            "依赖存在环",
        ),
    ],
)
def test_validate_plan_rejects_invalid_dag(mutate, message):
    plan = sample_plan()
    mutate(plan)

    with pytest.raises(fleet.FleetError, match=message):
        fleet.validate_plan(plan)


def test_parse_review_requires_findings_for_changes():
    with pytest.raises(fleet.FleetError, match="至少一个 finding"):
        fleet.parse_review(
            '{"verdict":"REQUEST_CHANGES","findings":[]}',
            "abc",
        )


def test_select_checks_ignores_optional_failures():
    checks = [
        {"name": "Lint", "bucket": "pass"},
        {"name": "Preview", "bucket": "fail"},
    ]

    selected, missing = fleet.select_checks(checks, ["Lint", "Test"])

    assert selected == checks[:1]
    assert missing == {"Test"}


def test_store_persists_plan_and_tasks(tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    plan = fleet.validate_plan(sample_plan())
    save_context = {"base_commit": "abc", "shared_context": plan["shared_context"]}

    fleet.save_plan(store, 12, plan, save_context)

    reloaded = fleet.Store(tmp_path / "state.db")
    assert reloaded.issue(12)["status"] == "queued"
    assert [row["task_id"] for row in reloaded.tasks(12)] == ["api", "page"]


def test_verify_review_requires_native_state_and_matching_head(monkeypatch):
    config = {"repository": "owner/repo", "roles": {"reviewer": {"github_user": "reviewer"}}}
    review = {
        "head_commit": "abc",
        "native_state": "APPROVED",
    }
    reviews = [
        {
            "user": {"login": "reviewer"},
            "commit_id": "old",
            "state": "APPROVED",
        }
    ]
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(reviews)),
    )

    with pytest.raises(fleet.FleetError, match="原生审查"):
        fleet.verify_review(config, review, "https://github.com/owner/repo/pull/1")


def test_reviewer_login_prefers_approval_github_user():
    config = {
        "roles": {
            "reviewer": {
                "github_user": "dwlle-ac-reviewer[bot]",
                "approval_github_user": "jjhe369",
            }
        }
    }

    assert fleet.reviewer_login(config) == "jjhe369"


def test_submit_github_review_uses_approval_token_via_rest(monkeypatch, tmp_path):
    token_file = tmp_path / "reviewer.pat"
    token_file.write_text("ghp_test_token\n")
    config = {
        "repository": "owner/repo",
        "roles": {
            "reviewer": {
                "github_user": "dwlle-ac-reviewer[bot]",
                "approval_github_user": "jjhe369",
                "approval_token_file": str(token_file),
            }
        },
    }
    calls = []

    def fake_run_checked(arguments, **kwargs):
        calls.append((arguments, kwargs))
        return SimpleNamespace(stdout="{}")

    monkeypatch.setattr(fleet, "run_checked", fake_run_checked)
    review = {"verdict": "APPROVE", "summary": "ok", "findings": [], "head_commit": "abc"}

    result = fleet.submit_github_review(config, review, "https://github.com/owner/repo/pull/9")

    assert result["native_state"] == "APPROVED"
    assert result["github_user"] == "jjhe369"
    arguments, kwargs = calls[0]
    assert arguments[1] == "api"
    assert arguments[2] == "repos/owner/repo/pulls/9/reviews"
    assert "event=APPROVE" in arguments
    assert kwargs["env"]["GH_TOKEN"] == "ghp_test_token"


def test_verify_review_uses_approval_token_for_hidden_reviewer(monkeypatch, tmp_path):
    token_file = tmp_path / "reviewer.pat"
    token_file.write_text("ghp_test_token")
    config = {
        "repository": "owner/repo",
        "roles": {
            "reviewer": {
                "github_user": "dwlle-ac-reviewer[bot]",
                "approval_github_user": "jjhe369",
                "approval_token_file": str(token_file),
            }
        },
    }
    reviews = [{"user": {"login": "jjhe369"}, "commit_id": "abc", "state": "APPROVED"}]
    calls = []

    def fake_run_checked(arguments, **kwargs):
        calls.append((arguments, kwargs))
        return SimpleNamespace(stdout=json.dumps(reviews))

    monkeypatch.setattr(fleet, "run_checked", fake_run_checked)

    fleet.verify_review(
        config,
        {"head_commit": "abc", "native_state": "APPROVED"},
        "https://github.com/owner/repo/pull/29",
    )

    assert calls[0][1]["env"]["GH_TOKEN"] == "ghp_test_token"


def test_plan_metadata_extracts_item_and_acceptance_ids():
    body = "**Plan-Item**: A-02\n- A-02-AC1 测试\n- A-02-AC2、A-02-AC1"

    assert fleet.plan_metadata(body) == ("A-02", ["A-02-AC1", "A-02-AC2"])


def test_execute_issue_completes_persisted_dag(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    plan = fleet.validate_plan(sample_plan())
    context = {"base_commit": "abc", "shared_context": plan["shared_context"]}
    fleet.save_plan(store, 12, plan, context)
    monkeypatch.setattr(fleet, "Store", lambda *args, **kwargs: store)
    monkeypatch.setattr(fleet, "prepare_context_repo", lambda *args: tmp_path)
    monkeypatch.setattr(
        fleet,
        "verify_main_checks",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(fleet, "comment_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda *args, **kwargs: SimpleNamespace(stdout=""),
    )
    completed_order = []

    def fake_task(config, current_store, issue_number, task_row, repo_dir):
        completed_order.append(task_row["task_id"])
        current_store.update_task(issue_number, task_row["task_id"], status="merged")

    monkeypatch.setattr(fleet, "run_task", fake_task)

    fleet.execute_issue(
        {"max_parallel_tasks": 2, "repository": "owner/repo", "done_label": "done"},
        12,
    )

    assert completed_order == ["api", "page"]
    assert store.issue(12)["status"] == "done", store.issue(12)["error"]
    assert all(row["status"] == "merged" for row in store.tasks(12))


def test_remote_script_uses_target_home():
    config = {"roles": {"frontend": {"home": "/home/ec2-user"}}}

    assert str(fleet.remote_script(config, "frontend")) == (
        "/home/ec2-user/.local/lib/agentscompare/fleet_scheduler.py"
    )


def test_create_local_release_preserves_previous_version(tmp_path):
    release_root = tmp_path / "releases"
    first_files = {
        "fleet_scheduler.py": b"print('R1')\n",
        "fleet-operating-rules.md": b"first rules\n",
    }
    first_dir = fleet.create_local_release(release_root, first_files, "R1")
    first_bytes = {name: (first_dir / name).read_bytes() for name in first_files}
    first_modes = {name: (first_dir / name).stat().st_mode for name in first_files}

    second_dir = fleet.create_local_release(
        release_root,
        {"fleet_scheduler.py": b"print('R2')\n"},
        "R2",
    )

    assert second_dir == release_root / "R2"
    assert (release_root / "current").is_symlink()
    assert os.readlink(release_root / "current") == "R2"
    assert {name: (first_dir / name).read_bytes() for name in first_files} == first_bytes
    assert {name: (first_dir / name).stat().st_mode for name in first_files} == first_modes


def test_create_local_release_syntax_error_keeps_current_and_cleans_tmp(tmp_path):
    release_root = tmp_path / "releases"
    fleet.create_local_release(release_root, {"fleet_scheduler.py": b"print('R1')\n"}, "R1")

    with pytest.raises(SyntaxError):
        fleet.create_local_release(
            release_root,
            {"fleet_scheduler.py": b"def broken(:\n"},
            "R2",
        )

    assert os.readlink(release_root / "current") == "R1"
    assert not (release_root / "R2").exists()
    assert not list(release_root.glob(".tmp-*"))


def test_create_local_release_prunes_oldest_versions(tmp_path):
    release_root = tmp_path / "releases"
    for index in range(5):
        release_id = f"R{index}"
        release_dir = fleet.create_local_release(
            release_root,
            {"fleet_scheduler.py": f"print('{release_id}')\n".encode()},
            release_id,
            keep=3,
        )
        os.utime(release_dir, (index, index))

    release_dirs = [
        path for path in release_root.iterdir() if path.is_dir() and not path.is_symlink()
    ]
    assert len(release_dirs) <= 3
    assert not (release_root / "R0").exists()
    assert not (release_root / "R1").exists()
    assert (release_root / "current").resolve().is_dir()


def test_create_local_release_cleanup_preserves_rolled_back_current(tmp_path, monkeypatch):
    release_root = tmp_path / "releases"
    for index in range(3):
        release_id = f"R{index}"
        release_dir = fleet.create_local_release(
            release_root,
            {"fleet_scheduler.py": f"print('{release_id}')\n".encode()},
            release_id,
            keep=3,
        )
        os.utime(release_dir, (index, index))

    real_replace = os.replace

    def rollback_after_activation(source, target):
        real_replace(source, target)
        if Path(source).name == ".current-R3.tmp":
            rollback_link = release_root / ".rollback.tmp"
            os.symlink("R0", rollback_link)
            real_replace(rollback_link, release_root / "current")

    monkeypatch.setattr(fleet.os, "replace", rollback_after_activation)

    fleet.create_local_release(release_root, {"fleet_scheduler.py": b"print('R3')\n"}, "R3", keep=3)

    assert os.readlink(release_root / "current") == "R0"
    assert (release_root / "R0").is_dir()
    release_dirs = [
        path for path in release_root.iterdir() if path.is_dir() and not path.is_symlink()
    ]
    assert len(release_dirs) <= 3


def test_create_local_release_sets_file_permissions(tmp_path):
    release_dir = fleet.create_local_release(
        tmp_path / "releases",
        {
            "fleet_scheduler.py": b"print('ok')\n",
            "fleet_recovery.py": b"VALUE = 1\n",
            "fleet-operating-rules.md": b"rules\n",
        },
        "R1",
    )

    assert release_dir.joinpath("fleet_scheduler.py").stat().st_mode & 0o777 == 0o755
    assert release_dir.joinpath("fleet_recovery.py").stat().st_mode & 0o777 == 0o755
    assert release_dir.joinpath("fleet-operating-rules.md").stat().st_mode & 0o777 == 0o644


def test_link_legacy_paths_replaces_regular_files_with_absolute_symlinks(tmp_path):
    legacy_dir = tmp_path / "legacy"
    release_dir = tmp_path / "releases" / "R1"
    legacy_dir.mkdir(parents=True)
    release_dir.mkdir(parents=True)
    names = ["fleet_scheduler.py", "fleet_recovery.py", "fleet-operating-rules.md"]
    for name in names:
        (legacy_dir / name).write_bytes(b"old")
        (release_dir / name).write_bytes(f"new {name}".encode())

    fleet.link_legacy_paths(legacy_dir, release_dir, names)

    for name in names:
        legacy_path = legacy_dir / name
        assert legacy_path.is_symlink()
        assert os.readlink(legacy_path) == str(release_dir / name)
        assert legacy_path.read_bytes() == f"new {name}".encode()
        assert not (legacy_dir / f".{name}.link-tmp").exists()


def test_release_id_for_is_stable_and_content_sensitive():
    files = {"fleet_scheduler.py": b"print('ok')\n", "rules.md": b"rules\n"}

    release_id = fleet.release_id_for(files)

    assert release_id == fleet.release_id_for(dict(reversed(list(files.items()))))
    assert len(release_id) == 12
    assert release_id != fleet.release_id_for({**files, "rules.md": b"changed\n"})


def test_runtime_script_command_uses_resolved_module_path():
    assert fleet.SELF_SCRIPT_FILE == Path(fleet.__file__).resolve()
    assert fleet.runtime_script_command() == str(Path(fleet.__file__).resolve())


def test_runtime_script_command_stays_on_version_loaded_through_symlink(tmp_path, monkeypatch):
    first_dir = tmp_path / "R1"
    second_dir = tmp_path / "R2"
    for release_dir in (first_dir, second_dir):
        release_dir.mkdir()
        (release_dir / "fleet_scheduler.py").write_bytes(SCRIPT.read_bytes())
        (release_dir / "fleet_recovery.py").write_bytes(
            SCRIPT.with_name("fleet_recovery.py").read_bytes()
        )

    legacy_script = tmp_path / "fleet_scheduler.py"
    os.symlink(first_dir / "fleet_scheduler.py", legacy_script)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec = importlib.util.spec_from_file_location("fleet_release_r1", legacy_script)
    loaded = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(loaded)
    expected = str(first_dir / "fleet_scheduler.py")
    assert loaded.runtime_script_command() == expected

    next_link = tmp_path / ".fleet_scheduler.next"
    os.symlink(second_dir / "fleet_scheduler.py", next_link)
    os.replace(next_link, legacy_script)

    assert legacy_script.resolve() == second_dir / "fleet_scheduler.py"
    assert loaded.SELF_SCRIPT_FILE == first_dir / "fleet_scheduler.py"
    assert loaded.runtime_script_command() == expected


def test_run_daemon_uses_runtime_script_for_systemd_run(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    config = {
        "repository": "owner/repo",
        "issue_label": "queued",
        "max_parallel_issues": 1,
        "poll_seconds": 1,
    }
    mutable_script = Path("/mutable/current/fleet_scheduler.py")
    calls = []
    monkeypatch.setattr(fleet, "Store", lambda: store)
    monkeypatch.setattr(fleet, "ensure_labels", lambda current_config: None)
    monkeypatch.setattr(fleet, "active_issue_recovery", lambda *args: None)
    monkeypatch.setattr(fleet, "remote_script", lambda *args: mutable_script)

    def fake_run_checked(arguments, **kwargs):
        calls.append(arguments)
        if arguments[:3] == ["gh", "issue", "list"]:
            return SimpleNamespace(
                stdout=json.dumps([{"number": 7, "title": "task", "body": "body"}])
            )
        return SimpleNamespace(stdout="")

    def stop_daemon(seconds):
        raise RuntimeError("stop daemon")

    monkeypatch.setattr(fleet, "run_checked", fake_run_checked)
    monkeypatch.setattr(fleet.time, "sleep", stop_daemon)

    with pytest.raises(RuntimeError, match="stop daemon"):
        fleet.run_daemon(config)

    systemd_arguments = next(arguments for arguments in calls if arguments[0] == "systemd-run")
    assert fleet.runtime_script_command() in systemd_arguments
    assert str(mutable_script) not in systemd_arguments


class RunTaskStore:
    def issue(self, issue_number):
        return {"context_json": json.dumps({"issue_body": "implement task"})}

    def update_task(self, *args, **kwargs):
        pass

    def event(self, *args, **kwargs):
        pass

    def record_budget(self, *args, **kwargs):
        pass


def run_task_config():
    return {
        "repository": "owner/repo",
        "base_branch": "main",
        "review_rounds": 1,
        "agent_timeout_seconds": 1,
    }


def run_task_row():
    return {
        "task_id": "api",
        "role": "backend",
        "spec_json": json.dumps({"id": "api", "title": "API", "goal": "Implement API"}),
        "round": 0,
    }


def prepare_run_task_test(monkeypatch):
    mutable_script = Path("/mutable/current/fleet_scheduler.py")
    monkeypatch.setattr(fleet, "check_issue_budget", lambda *args: None)
    monkeypatch.setattr(fleet, "ssh_to_role", lambda config, role: ["ssh", role])
    monkeypatch.setattr(fleet, "remote_script", lambda *args: mutable_script)
    monkeypatch.setattr(fleet, "run_program_stage", lambda stage, function, on_incident: function())
    return mutable_script


def test_run_task_implement_uses_runtime_script(monkeypatch, tmp_path):
    mutable_script = prepare_run_task_test(monkeypatch)
    calls = []

    def stop_after_command(arguments, **kwargs):
        calls.append(arguments)
        raise RuntimeError("stop after implement command")

    monkeypatch.setattr(fleet, "run_checked", stop_after_command)

    with pytest.raises(RuntimeError, match="stop after implement command"):
        fleet.run_task(run_task_config(), RunTaskStore(), 12, run_task_row(), tmp_path)

    expected = f"python3.12 {shlex.quote(fleet.runtime_script_command())} remote-implement"
    assert calls[0][-1] == expected
    assert str(mutable_script) not in calls[0][-1]


def test_run_task_review_uses_runtime_script(monkeypatch, tmp_path):
    mutable_script = prepare_run_task_test(monkeypatch)
    calls = []

    def fake_run_checked(arguments, **kwargs):
        calls.append(arguments)
        command = arguments[-1]
        if command.endswith("remote-implement"):
            return SimpleNamespace(stdout=json.dumps({"head_commit": "abc", "usage": {}}))
        if arguments[:3] == ["gh", "pr", "list"]:
            return SimpleNamespace(stdout="https://github.com/owner/repo/pull/12\n")
        if command.endswith("remote-review"):
            raise RuntimeError("stop after review command")
        raise AssertionError(f"unexpected command: {arguments}")

    monkeypatch.setattr(fleet, "run_checked", fake_run_checked)

    with pytest.raises(RuntimeError, match="stop after review command"):
        fleet.run_task(run_task_config(), RunTaskStore(), 12, run_task_row(), tmp_path)

    review_command = next(arguments[-1] for arguments in calls if "remote-review" in arguments[-1])
    expected = f"python3.12 {shlex.quote(fleet.runtime_script_command())} remote-review"
    assert review_command == expected
    assert str(mutable_script) not in review_command


def prepare_deploy_test(monkeypatch, tmp_path, returncode=0):
    config = fleet.load_config(str(SCRIPT.parents[1] / "control/fleet-agents.json"))
    config_path = tmp_path / "fleet.json"
    config_path.write_text(json.dumps(config))
    calls = []

    def fake_run(arguments, **kwargs):
        calls.append({"arguments": arguments, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=returncode,
            stdout=b"",
            stderr=b"remote release failed" if returncode else b"",
        )

    monkeypatch.setattr(fleet.subprocess, "run", fake_run)
    return config, config_path, calls


def release_bootstrap(command):
    prefix = "python3.12 -c \"import base64;exec(base64.b64decode('"
    suffix = "'))\""
    assert command.startswith(prefix)
    assert command.endswith(suffix)
    return base64.b64decode(command[len(prefix) : -len(suffix)]).decode()


def test_deploy_publishes_release_payload_without_overwriting_legacy_scripts(
    monkeypatch, tmp_path, capsys
):
    config, config_path, calls = prepare_deploy_test(monkeypatch, tmp_path)

    fleet.deploy(config, str(config_path), roles=["backend"])

    assert len(calls) == 2
    release_call, config_call = calls
    assert release_call["arguments"][-1].startswith("python3.12 -c ")
    payload = json.loads(release_call["input"])
    expected_files = {
        "fleet_scheduler.py": SCRIPT.read_bytes(),
        "fleet_recovery.py": SCRIPT.with_name("fleet_recovery.py").read_bytes(),
        "fleet_credit_monitor.py": SCRIPT.with_name("fleet_credit_monitor.py").read_bytes(),
        "fleet_alert_delivery.py": SCRIPT.with_name("fleet_alert_delivery.py").read_bytes(),
    }
    rules_path = SCRIPT.with_name("fleet-operating-rules.md")
    if rules_path.exists():
        expected_files[rules_path.name] = rules_path.read_bytes()
    assert payload["release_id"] == fleet.release_id_for(expected_files)
    assert payload["keep"] == fleet.RELEASE_KEEP
    assert payload["legacy_names"] == list(expected_files)
    assert base64.b64decode(payload["files"]["fleet_scheduler.py"]) == SCRIPT.read_bytes()
    assert set(payload["files"]) == set(expected_files)
    commands = [call["arguments"][-1] for call in calls]
    assert not any(
        "install -D" in command
        and ("fleet_scheduler.py" in command or "fleet_recovery.py" in command)
        for command in commands
    )
    assert "install -D -m 0600 /dev/stdin" in config_call["arguments"][-1]
    assert config_call["input"] == config_path.read_bytes()
    assert capsys.readouterr().out.strip() == f"deployed backend {payload['release_id']}"


def test_deploy_bootstrap_installs_release_and_replaces_legacy_files(monkeypatch, tmp_path):
    config, config_path, calls = prepare_deploy_test(monkeypatch, tmp_path)
    fleet.deploy(config, str(config_path), roles=["backend"])
    release_call = calls[0]
    payload = json.loads(release_call["input"])
    bootstrap = release_bootstrap(release_call["arguments"][-1])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    legacy_dir = tmp_path / ".local/lib/agentscompare"
    legacy_dir.mkdir(parents=True)
    legacy_script = legacy_dir / "fleet_scheduler.py"
    original_content = b"original legacy inode\n"
    legacy_script.write_bytes(original_content)

    with legacy_script.open("rb") as original_script:
        monkeypatch.setattr(sys, "stdin", io.StringIO(release_call["input"].decode()))
        exec(bootstrap, {"__name__": "release_bootstrap"})
        original_script.seek(0)
        assert original_script.read() == original_content

    release_root = tmp_path / ".local/share/agentscompare-fleet/releases"
    release_dir = release_root / payload["release_id"]
    assert os.readlink(release_root / "current") == payload["release_id"]
    for name in payload["legacy_names"]:
        legacy_path = legacy_dir / name
        assert legacy_path.is_symlink()
        assert legacy_path.resolve() == release_dir / name
        assert legacy_path.read_bytes() == base64.b64decode(payload["files"][name])


def test_deploy_raises_remote_stderr(monkeypatch, tmp_path):
    config, config_path, calls = prepare_deploy_test(monkeypatch, tmp_path, returncode=1)

    with pytest.raises(fleet.FleetError, match="remote release failed"):
        fleet.deploy(config, str(config_path), roles=["backend"])

    assert len(calls) == 1


def test_extract_json_finds_embedded_object_before_non_json_block():
    body = {"tasks": [{"id": "x", "role": "backend"}], "note": "第一行\n第二行"}
    raw_json = json.dumps(body, ensure_ascii=False).replace("\\n", "\n")
    text = f"前言\n```json\n{raw_json}\n```\n补充说明：\n```text\n这里只是示例输出而非 JSON\n```\n"

    parsed = fleet.extract_json(text, "tasks")

    assert parsed["tasks"][0]["id"] == "x"


def test_read_kimi_session_usage_reads_wire_jsonl_without_double_count(tmp_path):
    session_id = "11111111-2222-4333-8444-555555555555"
    sessions_root = tmp_path / "sessions"
    wire_dir = sessions_root / "ws123" / session_id / "agents" / "main"
    wire_dir.mkdir(parents=True)
    fixture = Path("tests/fixtures/kimi/2.11.1/session-write-file.jsonl").read_text()
    (wire_dir / "wire.jsonl").write_text(fixture)
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "implementation.jsonl").write_text(
        f'{{"role":"meta","type":"session.resume_hint","session_id":"{session_id}"}}\n'
    )

    usage = fleet.read_kimi_session_usage(workspace, sessions_root=sessions_root)

    assert usage["records_count"] == 2
    assert usage["input_tokens"] > 0
    assert usage["output_tokens"] > 0
    assert usage["session_id"] == session_id


def test_parse_pat_expiration_header_formats():
    headers = (
        "HTTP/2.0 200 OK\r\nGithub-Authentication-Token-Expiration: 2027-01-30 09:33:11 UTC\r\n"
    )
    assert fleet.parse_pat_expiration_header(headers) == "2027-01-30T09:33:11+00:00"
    assert fleet.parse_pat_expiration_header("HTTP/2.0 200 OK\r\n") is None


def test_emit_credit_alerts_end_to_end_with_mock_github(tmp_path, monkeypatch):
    calls = []

    def fake_gh_runner(arguments, input_json=None):
        calls.append((arguments, input_json))
        joined = " ".join(arguments)
        if arguments[:1] == ["api"] and joined.count("-X") == 0:
            return 0, '[{"number": 999, "title": "[Bot Alerts] 模型与运行告警"}]'
        return 0, '{"id": 1}'

    monkeypatch.setattr(fleet, "_alert_gh_runner", fake_gh_runner)
    config = {
        "repository": "owner/repo",
        "alerts_db_path": str(tmp_path / "alerts.db"),
        "credit_alerts": {
            "enabled": True,
            "kiro_credits_per_session": 5.0,
            "cooldown_seconds": 1800,
        },
    }

    high_usage = {"credits": 10.55, "elapsed_seconds": 186}
    result = fleet.emit_credit_alerts(
        config, high_usage, "controller", "decompose", issue_number=7, task_id="t1"
    )
    assert result["processed"] == 1
    comment_calls = [c for c in calls if "comments" in " ".join(c[0])]
    assert len(comment_calls) == 1
    body_sent = json.loads(comment_calls[0][1])["body"]
    assert "10.55" in body_sent
    assert "Issue #7" in body_sent

    import sqlite3

    conn = sqlite3.connect(tmp_path / "alerts.db")
    rows = conn.execute(
        "SELECT issue_number, task_id, delivery_status, body FROM alerts"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][0] == 7 and rows[0][1] == "t1"
    assert rows[0][2] == "delivered"

    # Same dedupe key inside cooldown must be suppressed.
    repeat = fleet.emit_credit_alerts(
        config, high_usage, "controller", "decompose", issue_number=7, task_id="t1"
    )
    assert repeat.get("processed") == 0

    # Below threshold never alerts.
    low = fleet.emit_credit_alerts(config, {"credits": 3.2}, "reviewer", "review", issue_number=7)
    assert low.get("processed") == 0


def test_fallback_test_command_and_usage_markers():
    assert (
        fleet.fallback_test_command("python -m pytest tests/test_calc.py")
        == "uv run pytest tests/test_calc.py"
    )
    assert fleet.fallback_test_command("foo-bar") == "uv run pytest -q"

    out = (
        "some line\n"
        + fleet.USAGE_MARKER
        + '{"usage": {"credits": 1.5, "input_tokens": 10, "output_tokens": 2}}\n'
        "another line\n" + fleet.USAGE_MARKER + "not-json\n"
    )
    markers = fleet.extract_usage_markers(out)
    assert markers == [{"credits": 1.5, "input_tokens": 10, "output_tokens": 2}]


def test_submit_github_review_request_changes_uses_rest_event(monkeypatch, tmp_path):
    token_file = tmp_path / "pat"
    token_file.write_text("ghp_fake")
    config = {
        "repository": "owner/repo",
        "roles": {
            "reviewer": {
                "github_user": "bot",
                "approval_github_user": "jjhe369",
                "approval_token_file": str(token_file),
            }
        },
    }
    calls = []
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda args, **kw: calls.append(args) or SimpleNamespace(stdout="{}"),
    )
    review = {
        "verdict": "REQUEST_CHANGES",
        "summary": "fix",
        "findings": [{"file": "src/a.py"}],
        "head_commit": "abc",
    }
    res = fleet.submit_github_review(config, review, "https://github.com/owner/repo/pull/3")
    assert res["native_state"] == "CHANGES_REQUESTED"
    assert "event=REQUEST_CHANGES" in calls[0]


def test_run_checked_allow_failure_returns_nonzero_completed(monkeypatch):
    fake_proc = __import__("subprocess").CompletedProcess(["x"], 1, stdout="out", stderr="err")
    monkeypatch.setattr(fleet.subprocess, "run", lambda *a, **kw: fake_proc)
    got = fleet.run_checked(["x"], allow_failure=True)
    assert got.returncode == 1 and got.stdout == "out"
    try:
        fleet.run_checked(["x"])
        raise AssertionError("expected FleetError")
    except fleet.FleetError:
        pass
