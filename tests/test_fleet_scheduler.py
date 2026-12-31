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
