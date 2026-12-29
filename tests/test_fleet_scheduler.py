import importlib.util
import json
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


def scheduler_config():
    return {
        "repository": "owner/repo",
        "base_branch": "main",
        "controller_ssh_key": "/tmp/test-key",
        "review_rounds": 3,
        "agent_timeout_seconds": 1,
        "checks_timeout_seconds": 0,
        "checks_poll_seconds": 0,
        "required_checks": ["Test"],
        "poll_seconds": 1,
        "roles": {
            "controller": {
                "target": "controller@example.test",
                "home": "/home/controller",
                "cli": "kiro",
                "model": "controller-model",
                "github_user": "controller",
            },
            "backend": {
                "target": "backend@example.test",
                "home": "/home/backend",
                "cli": "kimi",
                "model": "backend-model",
                "github_user": "backend",
            },
            "frontend": {
                "target": "frontend@example.test",
                "home": "/home/frontend",
                "cli": "kimi",
                "model": "frontend-model",
                "github_user": "frontend",
            },
            "reviewer": {
                "target": "reviewer@example.test",
                "home": "/home/reviewer",
                "cli": "kiro",
                "model": "reviewer-model",
                "github_user": "reviewer",
            },
        },
    }


def task_request(**changes):
    request = {
        "repository": "owner/repo",
        "base_branch": "main",
        "issue_number": 12,
        "task_id": "api",
        "role": "backend",
        "branch": "agent/i12-api",
        "round": 1,
        "task": {
            "id": "api",
            "title": "登录 API",
            "goal": "实现并验证登录接口",
            "context": "保持现有响应契约",
        },
        "context": {
            "base_commit": "base-sha",
            "issue_body": "实现登录并保护密码",
            "shared_context": "POST /login 使用 email/password",
        },
        "test_command": "uv run pytest",
        "agent_timeout_seconds": 1,
        "head_commit": "candidate-sha",
        "pr_url": "https://github.com/owner/repo/pull/1",
        "attempt_id": "attempt-one",
    }
    request.update(changes)
    return request


def persisted_task(store, **changes):
    plan = fleet.validate_plan(
        {"summary": "s", "shared_context": "c", "tasks": [sample_plan()["tasks"][0]]}
    )
    context = {"base_commit": "base", "shared_context": "c", "issue_body": "requirement"}
    fleet.save_plan(store, 12, plan, context)
    store.update_task(12, "api", **changes)
    return store.tasks(12)[0]


def test_attempt_workspace_never_reuses_retry_clone(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    first = task_request(attempt_id="first-attempt", round=0)
    second = task_request(attempt_id="second-attempt", round=0)

    first_workspace = fleet.attempt_workspace(first)
    second_workspace = fleet.attempt_workspace(second)
    (first_workspace / "repo").mkdir(parents=True)
    (first_workspace / "repo" / "existing").write_text("non-empty")

    assert first_workspace != second_workspace
    assert not second_workspace.exists()
    assert "round-0" not in str(second_workspace)


def test_run_implement_resumes_already_pushed_head(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    monkeypatch.setattr(fleet, "load_config", lambda: pytest.fail("不应重新启动 Agent"))
    commands = []

    def fake_run(arguments, **kwargs):
        commands.append(arguments)
        if arguments[:3] == ["git", "ls-remote", "--heads"]:
            return SimpleNamespace(stdout="candidate-sha\trefs/heads/agent/i12-api\n")
        if arguments[:2] == ["git", "rev-parse"] and arguments[2] == "HEAD":
            return SimpleNamespace(stdout="candidate-sha\n")
        if arguments[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(stdout="base-sha\n")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(fleet, "run_checked", fake_run)
    monkeypatch.setattr(
        fleet, "run_logged", lambda *args, **kwargs: pytest.fail("push 后不应重新实现")
    )
    request = task_request(resume=True, previous_head_commit="old-sha")

    result = fleet.run_implement(request)

    assert result["head_commit"] == "candidate-sha"
    assert not any(argument[:2] == ["git", "push"] for argument in commands)
    assert "attempt-attempt-one" in result["workspace"]


def test_run_task_resumes_last_round_checks_without_new_implementation(
    monkeypatch, tmp_path
):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    row = persisted_task(
        store,
        status="pending",
        round=3,
        phase="checks",
        pr_url="https://github.com/owner/repo/pull/1",
        head_commit="candidate-sha",
    )
    config = scheduler_config()
    monkeypatch.setattr(fleet, "get_pull_request", lambda *args: {"state": "OPEN"})
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda *args, **kwargs: pytest.fail("checks 恢复不应重新实现或审查"),
    )
    checked = []
    monkeypatch.setattr(
        fleet,
        "ci_feedback",
        lambda config, url, repo, head: checked.append(head),
    )
    monkeypatch.setattr(fleet, "merge_pull_request", lambda *args: "merge-sha")
    monkeypatch.setattr(fleet, "comment_issue", lambda *args: None)

    fleet.run_task(config, store, 12, row, tmp_path)

    task = store.tasks(12)[0]
    assert task["status"] == "merged"
    assert task["round"] == 3
    assert checked == ["candidate-sha"]


def test_run_task_pushed_stage_reuses_pr_and_skips_implementation(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    row = persisted_task(
        store,
        status="pending",
        round=1,
        phase="pushed",
        head_commit="candidate-sha",
    )
    config = scheduler_config()
    calls = []
    monkeypatch.setattr(
        fleet,
        "ensure_pr",
        lambda *args: {
            "url": "https://github.com/owner/repo/pull/1",
            "state": "OPEN",
        },
    )
    monkeypatch.setattr(fleet, "get_pull_request", lambda *args: {"state": "OPEN"})
    monkeypatch.setattr(fleet, "verify_review", lambda *args: None)
    monkeypatch.setattr(fleet, "ci_feedback", lambda *args: None)
    monkeypatch.setattr(fleet, "merge_pull_request", lambda *args: "merge-sha")
    monkeypatch.setattr(fleet, "comment_issue", lambda *args: None)
    review = {
        "verdict": "APPROVE",
        "summary": "ok",
        "findings": [],
        "native_state": "APPROVED",
    }

    def fake_run(arguments, **kwargs):
        calls.append(arguments[-1])
        assert "remote-review" in arguments[-1]
        return SimpleNamespace(stdout=json.dumps(review))

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    fleet.run_task(config, store, 12, row, tmp_path)

    assert store.tasks(12)[0]["status"] == "merged"
    assert len(calls) == 1
    assert "remote-review" in calls[0]


def test_ensure_pr_reuses_remote_pr_without_create(monkeypatch, tmp_path):
    existing = {"url": "https://github.com/owner/repo/pull/9", "state": "OPEN"}
    monkeypatch.setattr(fleet, "find_pull_request", lambda *args: existing)
    monkeypatch.setattr(
        fleet, "create_pr", lambda *args: pytest.fail("不得重复执行 gh pr create")
    )

    assert fleet.ensure_pr(scheduler_config(), tmp_path, task_request()) == existing


def test_merge_recovers_already_merged_pr(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    monkeypatch.setattr(
        fleet,
        "get_pull_request",
        lambda *args: {"state": "MERGED", "mergeCommit": {"oid": "merge-sha"}},
    )
    monkeypatch.setattr(
        fleet, "run_checked", lambda *args, **kwargs: pytest.fail("已合并 PR 不应再次 merge")
    )

    merge_commit = fleet.merge_pull_request(
        scheduler_config(), tmp_path, task_request()["pr_url"], "sha"
    )
    assert merge_commit == "merge-sha"


def test_handle_remote_retry_resets_budget_but_preserves_pr(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    persisted_task(
        store,
        status="failed",
        round=3,
        phase="checks",
        attempt_id="old-attempt",
        pr_url="https://github.com/owner/repo/pull/1",
    )
    monkeypatch.setattr(fleet, "Store", lambda: store)

    fleet.handle_remote_retry(12)

    task = store.tasks(12)[0]
    assert task["round"] == 0
    assert task["phase"] == "pending"
    assert task["attempt_id"] is None
    assert task["pr_url"] == "https://github.com/owner/repo/pull/1"


def test_merge_uses_reviewed_head_constraint(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    states = iter(
        [
            {
                "state": "OPEN",
                "headRefOid": "candidate-sha",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
            },
            {"state": "MERGED", "mergeCommit": {"oid": "merge-sha"}},
        ]
    )
    monkeypatch.setattr(fleet, "get_pull_request", lambda *args: next(states))
    commands = []

    def fake_run(arguments, **kwargs):
        commands.append(arguments)
        return SimpleNamespace(stdout=json.dumps({"behind_by": 0}))

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    result = fleet.merge_pull_request(
        scheduler_config(), tmp_path, task_request()["pr_url"], "candidate-sha"
    )

    assert result == "merge-sha"
    merge = next(command for command in commands if command[:3] == ["gh", "pr", "merge"])
    assert merge[-2:] == ["--match-head-commit", "candidate-sha"]


@pytest.mark.parametrize(
    ("pull", "comparison"),
    [
        (
            {
                "state": "OPEN",
                "headRefOid": "candidate-sha",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "BEHIND",
            },
            {"behind_by": 1},
        ),
        (
            {
                "state": "OPEN",
                "headRefOid": "candidate-sha",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
            },
            {"behind_by": 0},
        ),
    ],
)
def test_merge_behind_or_conflict_requests_integration(
    monkeypatch, tmp_path, pull, comparison
):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    monkeypatch.setattr(fleet, "get_pull_request", lambda *args: pull)
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(comparison)),
    )

    with pytest.raises(fleet.IntegrationRequired):
        fleet.merge_pull_request(
            scheduler_config(), tmp_path, task_request()["pr_url"], "candidate-sha"
        )


def test_run_task_turns_integration_failure_into_next_review_round(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    row = persisted_task(
        store,
        status="pending",
        round=1,
        phase="merging",
        pr_url="https://github.com/owner/repo/pull/1",
        head_commit="candidate-sha",
    )
    config = scheduler_config()
    monkeypatch.setattr(fleet, "get_pull_request", lambda *args: {"state": "OPEN"})
    monkeypatch.setattr(
        fleet,
        "ensure_pr",
        lambda *args: {"url": task_request()["pr_url"], "state": "OPEN"},
    )
    monkeypatch.setattr(fleet, "verify_review", lambda *args: None)
    monkeypatch.setattr(fleet, "ci_feedback", lambda *args: None)
    monkeypatch.setattr(fleet, "comment_issue", lambda *args: None)
    merges = iter([fleet.IntegrationRequired("主线已更新"), "merge-sha"])

    def fake_merge(*args):
        result = next(merges)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(fleet, "merge_pull_request", fake_merge)
    requests = []
    review = {
        "verdict": "APPROVE",
        "summary": "ok",
        "findings": [],
        "native_state": "APPROVED",
    }

    def fake_run(arguments, **kwargs):
        payload = json.loads(kwargs["input_text"])
        requests.append(payload)
        if "remote-implement" in arguments[-1]:
            return SimpleNamespace(stdout=json.dumps({"head_commit": "new-sha"}))
        return SimpleNamespace(stdout=json.dumps(review))

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    fleet.run_task(config, store, 12, row, tmp_path)

    task = store.tasks(12)[0]
    assert task["status"] == "merged"
    assert task["round"] == 2
    assert "主线已更新" in requests[0]["feedback"]


def test_ci_checks_are_bound_to_candidate_sha(monkeypatch, tmp_path):
    commands = []
    payload = {
        "check_runs": [
            {"name": "Test", "status": "completed", "conclusion": "success"}
        ]
    }

    def fake_run(arguments, **kwargs):
        commands.append(arguments)
        return SimpleNamespace(stdout=json.dumps(payload))

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    assert fleet.ci_feedback(
        scheduler_config(), task_request()["pr_url"], tmp_path, "candidate-sha"
    ) is None
    assert commands[0][:3] == ["gh", "api", "repos/owner/repo/commits/candidate-sha/check-runs"]


def test_shared_context_is_identical_for_implement_and_review():
    request = task_request()

    shared = fleet.render_shared_context(request)

    assert shared in fleet.implement_prompt(request)
    assert shared in fleet.review_prompt(request)
    for expected in (
        "base-sha",
        "实现登录并保护密码",
        "POST /login 使用 email/password",
        "实现并验证登录接口",
        "保持现有响应契约",
        "uv run pytest",
    ):
        assert expected in shared


def test_review_runs_tests_outside_model_with_no_trusted_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet, "remote_root", lambda: tmp_path)
    monkeypatch.setattr(fleet, "find_native_review", lambda *args: None)
    monkeypatch.setattr(fleet, "assert_candidate_unchanged", lambda *args: None)
    logged = []
    github = []

    def fake_run(arguments, **kwargs):
        if arguments[:3] == ["gh", "api", "user"]:
            return SimpleNamespace(stdout="reviewer\n")
        if arguments[:3] == ["gh", "pr", "review"]:
            github.append(arguments)
            return SimpleNamespace(stdout="")
        if arguments[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(stdout="candidate-sha\n")
        if arguments[:2] == ["git", "diff"]:
            return SimpleNamespace(stdout="diff --git a/a.py b/a.py\n")
        return SimpleNamespace(stdout="")

    def fake_logged(arguments, **kwargs):
        logged.append((arguments, kwargs))
        if arguments[0] == "kiro-cli":
            kwargs["stdout_path"].write_text(
                json.dumps({"verdict": "APPROVE", "summary": "ok", "findings": []})
            )

    monkeypatch.setattr(fleet, "run_checked", fake_run)
    monkeypatch.setattr(fleet, "run_logged", fake_logged)

    review = fleet.run_review(task_request(), scheduler_config())

    assert review["verdict"] == "APPROVE"
    assert [call[0][0] for call in logged] == ["bash", "kiro-cli"]
    assert all(call[1]["untrusted"] for call in logged)
    reviewer_arguments = logged[1][0]
    assert "--trust-tools=" in reviewer_arguments
    assert not any("execute_bash" in argument for argument in reviewer_arguments)
    assert github and "--approve" in github[0]
    workspace = tmp_path / "reviews" / "i12-api" / "attempt-attempt-one"
    assert (workspace / "candidate.diff").is_file()
    assert json.loads((workspace / "test-result.json").read_text())["status"] == "passed"


def test_untrusted_environment_removes_github_credentials(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "gh-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "enterprise-secret")

    environment = fleet.untrusted_environment()

    assert "GH_TOKEN" not in environment
    assert "GITHUB_TOKEN" not in environment
    assert "GH_ENTERPRISE_TOKEN" not in environment
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_CONFIG_VALUE_0"] == "false"
    assert environment["GIT_CONFIG_VALUE_1"] == ""


def test_run_logged_uses_empty_isolated_gh_config(monkeypatch, tmp_path):
    captured = {}

    def fake_popen(arguments, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(wait=lambda timeout: 0)

    monkeypatch.setattr(fleet.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("GH_CONFIG_DIR", "/home/reviewer/.config/gh")

    fleet.run_logged(
        ["bash", "-lc", "true"],
        cwd=tmp_path,
        stdout_path=tmp_path / "stdout.log",
        stderr_path=tmp_path / "stderr.log",
        timeout=1,
        untrusted=True,
    )

    environment = captured["env"]
    assert environment["GH_CONFIG_DIR"] != "/home/reviewer/.config/gh"
    assert not Path(environment["GH_CONFIG_DIR"]).exists()
    assert environment["GIT_CONFIG_VALUE_1"] == ""
    assert environment["GH_PROMPT_DISABLED"] == "1"


def test_review_rejects_changed_remote_head(monkeypatch, tmp_path):
    def fake_run(arguments, **kwargs):
        if arguments[:2] == ["git", "status"]:
            return SimpleNamespace(stdout="")
        if arguments[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(stdout="candidate-sha\n")
        if arguments[:3] == ["git", "ls-remote", "--heads"]:
            return SimpleNamespace(stdout="other-sha\trefs/heads/agent/i12-api\n")
        raise AssertionError(arguments)

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    with pytest.raises(fleet.FleetError, match="远端候选提交已变化"):
        fleet.assert_candidate_unchanged(task_request(), tmp_path)


def test_run_review_reuses_existing_native_review(monkeypatch):
    existing = {"verdict": "APPROVE", "native_state": "APPROVED"}
    monkeypatch.setattr(fleet, "find_native_review", lambda *args: existing)
    monkeypatch.setattr(
        fleet, "run_checked", lambda *args, **kwargs: pytest.fail("不得重复提交 Review")
    )

    assert fleet.run_review(task_request(), scheduler_config()) == existing


def test_issue_recovery_preserves_phase_and_enforces_limit(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    persisted_task(store, status="running", phase="checks", round=3)
    store.update_issue(
        12,
        status="running",
        dispatched_at="2000-01-01T00:00:00+00:00",
        recovery_count=0,
    )
    monkeypatch.setattr(
        fleet.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="inactive\n"),
    )
    config = {**scheduler_config(), "max_issue_recoveries": 1}

    fleet.active_issue_recovery(store, config)

    assert store.issue(12)["status"] == "queued"
    assert store.issue(12)["recovery_count"] == 1
    task = store.tasks(12)[0]
    assert task["status"] == "pending"
    assert task["phase"] == "checks"
    assert task["round"] == 3
    store.update_issue(12, status="running")
    fleet.active_issue_recovery(store, config)
    assert store.issue(12)["status"] == "failed"
    assert store.issue(12)["recovery_count"] == 1


def test_issue_recovery_honors_dispatch_grace(monkeypatch, tmp_path):
    store = fleet.Store(tmp_path / "state.db")
    store.upsert_issue(12, "登录", "实现登录")
    store.update_issue(12, status="dispatching", dispatched_at=fleet.utc_now())
    monkeypatch.setattr(
        fleet.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="inactive\n"),
    )

    fleet.active_issue_recovery(store, scheduler_config())

    assert store.issue(12)["status"] == "dispatching"
    assert store.issue(12)["recovery_count"] == 0


def test_install_service_enables_verifies_linger_and_has_rollback(monkeypatch):
    calls = []
    monkeypatch.setattr(fleet, "controller_ssh", lambda config: ["ssh", "controller"])

    def fake_run(arguments, **kwargs):
        calls.append((arguments, kwargs))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    fleet.install_service(scheduler_config())

    script = calls[0][1]["input_text"]
    assert 'loginctl enable-linger "$user"' in script
    assert 'loginctl show-user "$user" -p Linger --value' in script
    assert 'systemctl --user enable --now agentscompare-fleet.service' in script
    assert "rollback()" in script


def test_install_service_reports_linger_failure(monkeypatch):
    monkeypatch.setattr(fleet, "controller_ssh", lambda config: ["ssh", "controller"])
    monkeypatch.setattr(
        fleet,
        "run_checked",
        lambda *args, **kwargs: (_ for _ in ()).throw(fleet.FleetError("linger denied")),
    )

    with pytest.raises(fleet.FleetError, match="linger denied"):
        fleet.install_service(scheduler_config())


def test_doctor_checks_controller_linger(monkeypatch):
    commands = []
    monkeypatch.setattr(fleet, "local_ssh", lambda config, role: ["ssh", role])

    def fake_run(arguments, **kwargs):
        commands.append(arguments[-1])
        return SimpleNamespace(stdout="ok")

    monkeypatch.setattr(fleet, "run_checked", fake_run)

    fleet.doctor(scheduler_config())

    assert any("loginctl show-user" in command for command in commands)
    assert sum("loginctl show-user" in command for command in commands) == 1


def test_issue_failure_comment_omits_exception_details():
    secret = "token=gh-secret /home/private/agent stderr"
    comment = fleet.issue_failure_comment(12, fleet.FleetError(secret))

    assert "gh-secret" not in comment
    assert "/home/private" not in comment
    assert "stderr" not in comment
    assert "journalctl --user -u agentscompare-fleet-issue-12" in comment
    assert "FleetError" in comment
