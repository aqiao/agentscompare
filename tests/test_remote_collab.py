import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/remote_collab.py"
SPEC = importlib.util.spec_from_file_location("remote_collab", SCRIPT)
remote_collab = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(remote_collab)


def test_parse_review_accepts_fenced_json():
    review = remote_collab.parse_review(
        '审查完成\n```json\n{"verdict":"APPROVE","summary":"通过","findings":[]}\n```',
        "abc123",
    )

    assert review["verdict"] == "APPROVE"
    assert review["head_commit"] == "abc123"
    assert review["reviewer"] == "kiro"


def test_parse_review_requires_findings_for_changes():
    with pytest.raises(remote_collab.FlowError, match="至少包含一项"):
        remote_collab.parse_review(
            json.dumps({"verdict": "REQUEST_CHANGES", "findings": []}),
            "abc123",
        )


def test_parse_review_rejects_unstructured_output():
    with pytest.raises(remote_collab.FlowError, match="结构化"):
        remote_collab.parse_review("看起来没问题", "abc123")


def test_parse_review_rejects_invalid_findings():
    with pytest.raises(remote_collab.FlowError, match="对象数组"):
        remote_collab.parse_review(
            '{"verdict":"APPROVE","findings":["不是对象"]}',
            "abc123",
        )


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        ([], "passed"),
        ([{"bucket": "pass"}, {"bucket": "skipping"}], "passed"),
        ([{"bucket": "pass"}, {"bucket": "pending"}], "pending"),
        ([{"bucket": "pass"}, {"bucket": "fail"}], "failed"),
        ([{"bucket": "cancel"}], "failed"),
    ],
)
def test_checks_outcome(checks, expected):
    assert remote_collab.checks_outcome(checks) == expected


def test_repository_validation_rejects_command_injection():
    with pytest.raises(remote_collab.FlowError, match="无效仓库"):
        remote_collab.validate_repository("owner/repo; rm -rf /")


def test_job_id_validation_rejects_path_traversal():
    with pytest.raises(remote_collab.FlowError, match="无效任务 ID"):
        remote_collab.validate_job_id("job-../../tmp")


def test_review_uses_fetched_base_and_binds_candidate():
    prompt = remote_collab.review_prompt(
        {
            "repository": "owner/repo",
            "base_branch": "main",
            "head_commit": "abc123",
            "pr_url": "https://github.com/owner/repo/pull/1",
            "task": "实现功能",
        }
    )

    assert "git diff origin/main...HEAD" in prompt
    assert "abc123" in prompt
    assert "不得修改候选代码、提交、push 或 merge" in prompt


def test_remote_script_path_uses_target_home():
    config = {"kimi": {"home": "/home/ec2-user"}}

    assert str(remote_collab.configured_script_path(config)) == (
        "/home/ec2-user/.local/lib/agentscompare/remote_collab.py"
    )


def test_parse_review_preserves_original_evidence_on_resume():
    original = {
        "verdict": "APPROVE",
        "summary": "通过",
        "findings": [],
        "created_at": "2026-12-22T09:13:47+00:00",
        "raw_output": '```json\n{"verdict":"APPROVE"}\n```',
        "agent_version": "kiro-cli 3.13.0",
    }

    review = remote_collab.parse_review(json.dumps(original), "abc123")

    assert review["created_at"] == original["created_at"]
    assert review["raw_output"] == original["raw_output"]
    assert review["agent_version"] == original["agent_version"]


def test_required_checks_ignore_optional_failures_and_report_missing():
    checks = [
        {"name": "Lint (ruff)", "bucket": "pass"},
        {"name": "Test (pytest)", "bucket": "pass"},
        {"name": "Preview", "bucket": "fail"},
    ]

    selected, missing = remote_collab.select_required_checks(
        checks, ["Lint (ruff)", "Test (pytest)"]
    )
    assert remote_collab.checks_outcome(selected) == "passed"
    assert missing == set()

    _, missing = remote_collab.select_required_checks(checks, ["Lint (ruff)", "Build"])
    assert missing == {"Build"}
