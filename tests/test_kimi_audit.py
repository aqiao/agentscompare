import json
import shutil
from pathlib import Path

import pytest

from agentscompare.adapters.kimi_audit import audit_kimi_session

pytestmark = pytest.mark.plan("A-12-AC2")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kimi"
AUDIT_FIXTURES = FIXTURES / "audit"
ALLOWLIST = ("Read", "Write")


def audit_fixture(tmp_path, fixture_name, **kwargs):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    shutil.copyfile(AUDIT_FIXTURES / fixture_name, wire)
    return audit_kimi_session(session_dir, allowlist=ALLOWLIST, **kwargs)


def test_recorded_clean_session_allows_runtime_select_tools(tmp_path):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "2.11.1" / "session-write-file.jsonl", wire)

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is True
    assert result.files_checked == ("agents/main/wire.jsonl",)
    assert result.violations == ()
    assert result.to_dict() == {
        "clean": True,
        "files_checked": ["agents/main/wire.jsonl"],
        "violations": [],
    }
    json.dumps(result.to_dict())


@pytest.mark.parametrize(
    ("fixture_name", "expected_check"),
    [
        ("tools-settled-mcp.jsonl", "mcp_tool"),
        ("tools-snapshot-mcp.jsonl", "mcp_tool"),
        ("tool-not-allowed.jsonl", "tool_not_allowed"),
        ("tool-catalog-mcp.jsonl", "tool_catalog_mcp"),
        ("plugin-injected.jsonl", "plugin_injected"),
        ("skill-system-prompt.jsonl", "skill_injected"),
        ("skill-message.jsonl", "skill_injected"),
        ("tools-announcement.jsonl", "tools_announcement"),
        ("real-tools-announcements.jsonl", "tools_announcement"),
        ("agents-md.jsonl", "agents_md_present"),
        ("wire-unparsable.txt", "wire_unparsable"),
        ("profile-tools-mismatch.jsonl", "profile_tools_mismatch"),
    ],
)
def test_polluted_sessions_are_rejected(tmp_path, fixture_name, expected_check):
    result = audit_fixture(tmp_path, fixture_name)

    assert result.clean is False
    assert expected_check in {violation.check for violation in result.violations}
    assert all(violation.file == "agents/main/wire.jsonl" for violation in result.violations)
    assert all(violation.line >= 1 for violation in result.violations)


def test_tool_announcement_violation_survives_later_removal(tmp_path):
    result = audit_fixture(tmp_path, "tools-announcement.jsonl")

    announcements = [
        violation for violation in result.violations if violation.check == "tools_announcement"
    ]
    assert [violation.line for violation in announcements] == [1, 2]
    assert all("mcp__a12_control__ping" in violation.detail for violation in announcements)


def test_real_tool_announcement_format_adds_then_removes_mcp_tool(tmp_path):
    result = audit_fixture(tmp_path, "real-tools-announcements.jsonl")

    announcements = [
        violation for violation in result.violations if violation.check == "tools_announcement"
    ]
    assert [violation.line for violation in announcements] == [1, 2]
    assert "tools_added" in announcements[0].detail
    assert "tools_removed" in announcements[1].detail


def test_allowed_tool_announcements_fold_in_wire_order(tmp_path):
    result = audit_fixture(tmp_path, "tools-announcement-fold-clean.jsonl")

    assert result.clean is True


def test_unique_marker_is_found_in_on_demand_tool_catalog(tmp_path):
    marker = "A12_MCP_CONTROL_6P2LM"

    result = audit_fixture(tmp_path, "marker-catalog.jsonl", markers=(marker,))

    assert result.clean is False
    assert [(violation.check, violation.line) for violation in result.violations] == [
        ("marker_found", 1)
    ]


def test_missing_wire_is_a_violation(tmp_path):
    result = audit_kimi_session(tmp_path / "missing-session", allowlist=ALLOWLIST)

    assert result.clean is False
    assert result.files_checked == ()
    assert [(violation.check, violation.line) for violation in result.violations] == [
        ("wire_missing", 1)
    ]


def test_audit_covers_every_agent_wire(tmp_path):
    session_dir = tmp_path / "session"
    main_wire = session_dir / "agents" / "main" / "wire.jsonl"
    worker_wire = session_dir / "agents" / "worker" / "wire.jsonl"
    main_wire.parent.mkdir(parents=True)
    worker_wire.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "2.11.1" / "session-write-file.jsonl", main_wire)
    shutil.copyfile(AUDIT_FIXTURES / "plugin-injected.jsonl", worker_wire)

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is False
    assert result.files_checked == ("agents/main/wire.jsonl", "agents/worker/wire.jsonl")
    assert [(violation.file, violation.check) for violation in result.violations] == [
        ("agents/worker/wire.jsonl", "plugin_injected")
    ]
