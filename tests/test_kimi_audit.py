import json
import runpy
import shutil
from pathlib import Path

import pytest

from agentscompare.adapters.kimi_audit import audit_kimi_session

pytestmark = pytest.mark.plan("A-12-AC2")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kimi"
AUDIT_FIXTURES = FIXTURES / "audit"
ALLOWLIST = ("Read", "Write")
_check_script = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "kimi_clean_profile_check.py")
)
_redact = _check_script["_redact"]
_wire_records = _check_script["_wire_records"]
_control_audit_ok = _check_script["_control_audit_ok"]


def audit_fixture(tmp_path, fixture_name, **kwargs):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    shutil.copyfile(AUDIT_FIXTURES / fixture_name, wire)
    return audit_kimi_session(session_dir, allowlist=ALLOWLIST, **kwargs)


def evidence_records():
    return [
        {
            "type": "profile.bind",
            "agentId": "main",
            "activeToolNames": ["Read", "Write"],
            "systemPrompt": "synthetic audit evidence",
        },
        {"type": "plugin.session_start", "agentId": "main", "content": None},
        {
            "type": "tools.settled",
            "agentId": "main",
            "tools": [{"name": "Read"}, {"name": "Write"}],
        },
    ]


def audit_records(tmp_path, records, **kwargs):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return audit_kimi_session(session_dir, allowlist=ALLOWLIST, **kwargs)


def announcement_record(text, *, meta=None):
    content = {"type": "text", "text": text}
    if meta is not None:
        content["meta"] = meta
    return {
        "type": "context.append_message",
        "agentId": "main",
        "message": {
            "role": "user",
            "content": [content],
            "origin": {"kind": "injection", "variant": "loadable-tools"},
        },
    }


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


def test_default_skill_instructions_do_not_validate_skill_control(tmp_path):
    marker = "A12_SKILL_CONTROL_4N8VX"
    records = evidence_records()
    records[0] = {
        **records[0],
        "systemPrompt": (
            "Each skill is a directory with a SKILL.md file.\n\n"
            "## Available skills\n\n"
            "### Built-in\n"
            "- write-goal: Help write a goal\n\n"
            f"Unrelated run marker: {marker}"
        ),
    }

    result = audit_records(tmp_path, records)

    assert result.clean is False
    assert [
        (violation.line, violation.detail)
        for violation in result.violations
        if violation.check == "skill_injected"
    ] == [(1, "profile.bind.systemPrompt 含技能内容标记：SKILL.md")]
    assert _control_audit_ok("skill", result, tmp_path / "session", marker) is False


@pytest.mark.parametrize("channel", ["system_prompt", "message"])
@pytest.mark.parametrize("scope", ["User", "Project", "Extra"])
def test_external_skill_catalog_entries_are_rejected(tmp_path, channel, scope):
    marker = "A12_SKILL_CONTROL_4N8VX"
    text = (
        "## Available skills\n\n"
        f"### {scope}\n"
        f"- a12-clean-control: Positive control {marker}\n"
        "  When to use: For the A-12 control\n"
        "### Built-in\n"
        "- write-goal: Help write a goal"
    )
    records = evidence_records()
    if channel == "system_prompt":
        records[0] = {**records[0], "systemPrompt": text}
        expected_line = 1
    else:
        records.append(
            {
                "type": "context.append_message",
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        )
        expected_line = 4

    result = audit_records(tmp_path, records)

    assert result.clean is False
    source = (
        "profile.bind.systemPrompt" if channel == "system_prompt" else "context.append_message"
    )
    assert [
        (violation.line, violation.detail)
        for violation in result.violations
        if violation.check == "skill_injected"
    ] == [
        (
            expected_line,
            f"{source} 含用户技能清单条目：a12-clean-control",
        )
    ]
    assert _control_audit_ok("skill", result, tmp_path / "session", marker) is True


def test_real_skill_catalog_and_loaded_content_are_detected_on_specific_lines(tmp_path):
    result = audit_fixture(tmp_path, "real-skill-injection.jsonl")

    assert result.clean is False
    skill_violations = [
        violation for violation in result.violations if violation.check == "skill_injected"
    ]
    assert [
        (violation.line, violation.detail)
        for violation in skill_violations
        if "用户技能清单条目" in violation.detail
    ] == [(1, "profile.bind.systemPrompt 含用户技能清单条目：a12-clean-control")]
    assert [
        violation.line for violation in skill_violations if "<skill-loaded>" in violation.detail
    ] == [2]
    assert (
        _control_audit_ok(
            "skill",
            result,
            tmp_path / "session",
            "A12_SKILL_CONTROL_4N8VX",
        )
        is True
    )


@pytest.mark.parametrize("channel", ["system_prompt", "message"])
@pytest.mark.parametrize(
    "text",
    [
        '<skill-loaded name="a">body</skill-loaded>',
        '<kimi-skill-loaded name="a">body</kimi-skill-loaded>',
        '<SKILL-LOADED data-kind="skill">body</SKILL-LOADED>',
    ],
)
def test_skill_start_tags_with_attributes_are_rejected(tmp_path, channel, text):
    records = evidence_records()
    if channel == "system_prompt":
        records[0] = {**records[0], "systemPrompt": text}
    else:
        records.append(
            {
                "type": "context.append_message",
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        )

    result = audit_records(tmp_path, records)

    assert result.clean is False
    assert "skill_injected" in {violation.check for violation in result.violations}


@pytest.mark.parametrize("channel", ["system_prompt", "message"])
@pytest.mark.parametrize(
    "text",
    [
        "# Plugin Instructions\n\nContributed plugin text",
        '<!-- From: plugin a12-clean-control -->\nContributed plugin text',
        '<plugin_session_start plugin="a12-clean-control">text</plugin_session_start>',
    ],
)
def test_plugin_sections_are_rejected_in_system_prompt_and_messages(
    tmp_path, channel, text
):
    records = evidence_records()
    if channel == "system_prompt":
        records[0] = {**records[0], "systemPrompt": text}
    else:
        records.append(
            {
                "type": "context.append_message",
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        )

    result = audit_records(tmp_path, records)

    assert result.clean is False
    assert "plugin_injected" in {violation.check for violation in result.violations}


def test_real_plugin_system_prompt_is_detected_without_session_start_content(tmp_path):
    profile = json.loads(
        (AUDIT_FIXTURES / "real-plugin-injection.jsonl").read_text(encoding="utf-8").split(
            "\n"
        )[0]
    )

    result = audit_records(tmp_path, [profile, *evidence_records()[1:]])

    assert result.clean is False
    plugin_violations = [
        violation for violation in result.violations if violation.check == "plugin_injected"
    ]
    assert [(violation.line, violation.detail) for violation in plugin_violations] == [
        (1, "profile.bind.systemPrompt 含插件 section")
    ]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_unicode_line_separators_inside_json_strings_are_not_wire_boundaries(
    tmp_path, separator
):
    text = f"clean text before{separator}clean text after"
    records = [
        *evidence_records(),
        {
            "type": "context.append_message",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        },
    ]

    result = audit_records(tmp_path, records)

    assert result.clean is True
    session_dir = tmp_path / "session"
    observed = list(_wire_records(session_dir))
    assert len(observed) == len(records)
    assert observed[-1][2]["message"]["content"][0]["text"] == text


def test_crlf_wire_records_are_supported(tmp_path):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_bytes(
        b"\r\n".join(
            json.dumps(record, ensure_ascii=False).encode("utf-8")
            for record in evidence_records()
        )
        + b"\r\n"
    )

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is True


@pytest.mark.parametrize(
    ("fixture_name", "expected_check"),
    [
        ("tools-settled-mcp.jsonl", "mcp_tool"),
        ("tools-snapshot-mcp.jsonl", "mcp_tool"),
        ("tool-not-allowed.jsonl", "tool_not_allowed"),
        ("tool-catalog-mcp.jsonl", "tool_catalog_mcp"),
        ("plugin-injected.jsonl", "plugin_injected"),
        ("real-plugin-injection.jsonl", "plugin_injected"),
        ("skill-system-prompt.jsonl", "skill_injected"),
        ("skill-message.jsonl", "skill_injected"),
        ("real-skill-injection.jsonl", "skill_injected"),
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
        ("agents/worker/wire.jsonl", "plugin_injected"),
        ("agents/worker/wire.jsonl", "profile_tools_mismatch"),
        ("agents/worker/wire.jsonl", "tool_not_allowed"),
    ]


def test_empty_wire_is_rejected(tmp_path):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text("\n", encoding="utf-8")

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is False
    assert {violation.check for violation in result.violations} == {
        "wire_unparsable",
        "profile_tools_mismatch",
        "tool_not_allowed",
        "plugin_injected",
    }


def test_metadata_only_wire_lacks_required_evidence(tmp_path):
    result = audit_records(tmp_path, [{"type": "metadata", "protocol_version": "1.5"}])

    assert result.clean is False
    assert [(violation.check, violation.line) for violation in result.violations] == [
        ("profile_tools_mismatch", 1),
        ("tool_not_allowed", 1),
        ("plugin_injected", 1),
    ]


def test_truncated_wire_is_rejected(tmp_path):
    session_dir = tmp_path / "session"
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    recorded = (FIXTURES / "2.11.1" / "session-write-file.jsonl").read_text(encoding="utf-8")
    wire.write_text(recorded[:-20], encoding="utf-8")

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is False
    assert "wire_unparsable" in {violation.check for violation in result.violations}


def test_missing_main_wire_is_rejected_when_only_subagent_has_wire(tmp_path):
    session_dir = tmp_path / "session"
    worker_wire = session_dir / "agents" / "worker" / "wire.jsonl"
    worker_wire.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "2.11.1" / "session-write-file.jsonl", worker_wire)

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is False
    assert (result.violations[0].file, result.violations[0].check) == (
        "agents/main/wire.jsonl",
        "wire_missing",
    )
    assert result.files_checked == ("agents/worker/wire.jsonl",)


def test_agent_directory_without_wire_is_rejected(tmp_path):
    session_dir = tmp_path / "session"
    main_wire = session_dir / "agents" / "main" / "wire.jsonl"
    main_wire.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "2.11.1" / "session-write-file.jsonl", main_wire)
    (session_dir / "agents" / "worker").mkdir()

    result = audit_kimi_session(session_dir, allowlist=ALLOWLIST)

    assert result.clean is False
    assert [(violation.file, violation.check) for violation in result.violations] == [
        ("agents/worker/wire.jsonl", "wire_missing")
    ]


@pytest.mark.parametrize(
    "record",
    [
        {"type": {"unexpected": "object"}},
        {"type": "tools.settled", "tools": None},
        {"type": "llm.tools_snapshot", "tools": 5},
        {"type": "tool_select.initialized", "tools": None},
        {"type": "tools.settled", "tools": "mcp__x"},
        {"type": "tools.settled", "tools": ["mcp__x"]},
        {"type": "tools.settled", "tools": [{"description": "missing name"}]},
    ],
)
def test_structurally_invalid_records_are_unparsable(tmp_path, record):
    result = audit_records(tmp_path, [record, *evidence_records()])

    assert result.clean is False
    assert "wire_unparsable" in {violation.check for violation in result.violations}


def test_audit_continues_after_structurally_invalid_record(tmp_path):
    result = audit_records(
        tmp_path,
        [
            {"type": "tools.settled", "tools": None},
            {"type": "llm.tools_snapshot", "tools": [{"name": "mcp__later"}]},
            *evidence_records(),
        ],
    )

    assert result.clean is False
    assert {violation.check for violation in result.violations} >= {
        "wire_unparsable",
        "mcp_tool",
    }


@pytest.mark.parametrize(
    "text",
    [
        "<tools_added>\nmcp__a__b (server a)\n</tools_added>",
        "<tools_added>\nmcp__a__b: does ping\n</tools_added>",
        "<tools_added>\nmcp__a/b\n</tools_added>",
        "<tools_added>\nRead, mcp__a__b: does ping\n</tools_added>",
        "<tools_added>\nmcp__a__b\n",
        "<tools_added>mcp__a__b",
        '<tools_added>\n{"tools": null}\n</tools_added>',
    ],
)
def test_unrecognized_announcements_are_rejected(tmp_path, text):
    result = audit_records(tmp_path, [announcement_record(text), *evidence_records()])

    assert result.clean is False
    assert "tools_announcement" in {violation.check for violation in result.violations}


def test_loadable_tools_metadata_is_checked(tmp_path):
    record = announcement_record(
        "dynamic tools changed",
        meta={"kind": "tool_lifecycle", "added": ["mcp__metadata_only"], "removed": []},
    )

    result = audit_records(tmp_path, [record, *evidence_records()])

    assert result.clean is False
    announcements = [
        violation for violation in result.violations if violation.check == "tools_announcement"
    ]
    assert len(announcements) == 1
    assert "meta.added" in announcements[0].detail
    assert "mcp__metadata_only" in announcements[0].detail


def test_tool_removal_before_addition_is_rejected(tmp_path):
    result = audit_records(
        tmp_path,
        [announcement_record("<tools_removed>\nRead\n</tools_removed>"), *evidence_records()],
    )

    assert result.clean is False
    announcements = [
        violation for violation in result.violations if violation.check == "tools_announcement"
    ]
    assert len(announcements) == 1
    assert "当前不可加载" in announcements[0].detail


def test_folded_loadable_set_is_rechecked_on_later_announcement(tmp_path):
    result = audit_records(
        tmp_path,
        [
            announcement_record("<tools_added>\nmcp__retained\n</tools_added>"),
            announcement_record("<tools_added>\nRead\n</tools_added>"),
            *evidence_records(),
        ],
    )

    assert result.clean is False
    announcements = [
        violation for violation in result.violations if violation.check == "tools_announcement"
    ]
    assert [violation.line for violation in announcements] == [1, 2]
    assert "折叠后的可加载集合" in announcements[1].detail
    assert "mcp__retained" in announcements[1].detail


def test_redaction_covers_credentials_and_account_identifiers(tmp_path):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1Xzk5ODg3NyJ9.c2lnbmF0dXJl"
    value = {
        "text": (
            f"{jwt}\nCookie: sid=abc123\nuser_id=u_998877\n"
            "phone=13800138000\ndevice_id=device-123\naccount_name=alice\n"
            "api_key=super-secret-value"
        ),
        "user_id": "u_998877",
        "path": str(tmp_path / "output.jsonl"),
    }

    redacted = _redact(value, (tmp_path,))

    assert redacted["user_id"] == "<REDACTED_ACCOUNT>"
    assert redacted["path"] == "<SANDBOX>/output.jsonl"
    for secret in (
        jwt,
        "abc123",
        "u_998877",
        "13800138000",
        "device-123",
        "alice",
        "super-secret-value",
    ):
        assert secret not in redacted["text"]
    assert "<REDACTED_KEY>" in redacted["text"]
    assert "<REDACTED_ACCOUNT>" in redacted["text"]
