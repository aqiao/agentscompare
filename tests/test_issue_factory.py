import copy
import importlib.util
import sys
from pathlib import Path

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "fleet_issue_factory.py"
)
SPEC = importlib.util.spec_from_file_location("fleet_issue_factory", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
fleet_issue_factory = importlib.util.module_from_spec(SPEC)
sys.modules["fleet_issue_factory"] = fleet_issue_factory
SPEC.loader.exec_module(fleet_issue_factory)

NOW = 10_000.0
FINGERPRINT = "0123456789abcdef"
OTHER_FINGERPRINT = "fedcba9876543210"
FAKE_PEM = (
    "-----BEGIN FAKE PRIVATE KEY-----\n"
    "ZmFrZS1ub3QtYS1yZWFsLWtleQ==\n"
    "-----END FAKE PRIVATE KEY-----"
)
FIXED_FOOTER = "本 Issue 由线上异常自动汇总生成；合并到 main 不会自动部署到生产环境。"


def make_issue(
    number: int,
    fingerprint: str = "",
    labels: list | None = None,
) -> dict:
    body = ""
    if fingerprint:
        body = fleet_issue_factory.FINGERPRINT_MARKER.format(fingerprint=fingerprint)
    return {"number": number, "body": body, "labels": labels or []}


@pytest.mark.parametrize("prefix", ["ghp_", "github_pat_", "gho_", "ghs_"])
def test_redact_secrets_replaces_supported_tokens(prefix):
    token = prefix + "A1" * 18

    redacted = fleet_issue_factory.redact_secrets(f"before {token} after")

    assert redacted == "before <REDACTED_TOKEN> after"


@pytest.mark.parametrize("prefix", ["ghp_", "github_pat_", "gho_", "ghs_"])
def test_redact_secrets_keeps_tokens_with_short_suffixes(prefix):
    token = prefix + "A" * 19
    text = f"before {token} after"

    assert fleet_issue_factory.redact_secrets(text) == text


def test_redact_secrets_supports_underscores_in_fine_grained_tokens():
    token = "github_pat_" + "A_" * 10

    assert fleet_issue_factory.redact_secrets(token) == "<REDACTED_TOKEN>"


def test_redact_secrets_replaces_entire_multiline_pem_and_preserves_other_text():
    text = f"failure before\n{FAKE_PEM}\nfailure after"

    redacted = fleet_issue_factory.redact_secrets(text)

    assert redacted == "failure before\n<REDACTED_KEY>\nfailure after"
    assert "ZmFrZS1ub3QtYS1yZWFsLWtleQ" not in redacted


def test_redact_secrets_replaces_multiple_pem_blocks_independently():
    text = f"{FAKE_PEM}\nkeep this\n{FAKE_PEM}"

    assert fleet_issue_factory.redact_secrets(text) == (
        "<REDACTED_KEY>\nkeep this\n<REDACTED_KEY>"
    )


def test_redact_secrets_preserves_ordinary_error_text():
    text = "ValueError: invalid input\n  at worker.py:12\n"

    assert fleet_issue_factory.redact_secrets(text) == text


def test_normalize_error_replaces_volatile_values_and_collapses_whitespace():
    text = " \n2026-12-31T12:00:00.123Z\t/tmp/run-a.file abcdef1  \n next "

    assert fleet_issue_factory.normalize_error(text) == "<TS> <TMP> <SHA> next"


@pytest.mark.parametrize(
    "variant",
    [
        "2027-01-01 01:02:03 commit abcdef1234567890 path /tmp/run-one failed",
        "2026-12-31T12:00:00 commit 1234567890abcdef path /tmp/run-one failed",
        "2026-12-31T12:00:00 commit abcdef1234567890 path /tmp/other_dir failed",
        "2027-02-03T04:05:06+08:00 commit FEDCBA0987654321 path /tmp/run.two failed",
    ],
)
def test_fingerprint_is_stable_when_only_volatile_values_change(variant):
    baseline = (
        "2026-12-31T12:00:00 commit abcdef1234567890 path /tmp/run-one failed"
    )

    assert fleet_issue_factory.compute_fingerprint(
        "runtime", baseline, "worker"
    ) == fleet_issue_factory.compute_fingerprint("runtime", variant, "worker")


@pytest.mark.parametrize(
    ("category", "error_text", "stage"),
    [
        ("other-category", "ValueError: bad input", "worker"),
        ("runtime", "ValueError: different input", "worker"),
        ("runtime", "ValueError: bad input", "other-stage"),
    ],
)
def test_fingerprint_changes_for_category_stage_or_error_semantics(
    category, error_text, stage
):
    baseline = fleet_issue_factory.compute_fingerprint(
        "runtime", "ValueError: bad input", "worker"
    )

    assert fleet_issue_factory.compute_fingerprint(
        category, error_text, stage
    ) != baseline


def test_fingerprint_is_lowercase_16_character_hex():
    fingerprint = fleet_issue_factory.compute_fingerprint(
        "runtime", "ValueError: bad input", "worker"
    )

    assert len(fingerprint) == 16
    assert all(character in "0123456789abcdef" for character in fingerprint)


def test_parse_open_issue_fingerprints_skips_invalid_bodies_and_keeps_first_match():
    third_fingerprint = "aaaaaaaaaaaaaaaa"
    open_issues = [
        {"number": 1, "body": "ordinary issue"},
        {"number": 2, "body": None},
        {"number": 3},
        {
            "number": "4",
            "body": f"<!--  fleet-bug-fingerprint:  {FINGERPRINT}  -->",
        },
        {
            "number": 5,
            "body": fleet_issue_factory.FINGERPRINT_MARKER.format(
                fingerprint=FINGERPRINT
            ),
        },
        {
            "number": 6,
            "body": (
                fleet_issue_factory.FINGERPRINT_MARKER.format(
                    fingerprint=OTHER_FINGERPRINT
                )
                + fleet_issue_factory.FINGERPRINT_MARKER.format(
                    fingerprint=third_fingerprint
                )
            ),
        },
        {"number": 7, "body": "<!-- fleet-bug-fingerprint: ABCDEF0123456789 -->"},
    ]

    assert fleet_issue_factory.parse_open_issue_fingerprints(open_issues) == {
        FINGERPRINT: 4,
        OTHER_FINGERPRINT: 6,
    }


def test_decide_action_comments_on_duplicate_before_applying_creation_limits():
    open_issues = [make_issue(42, FINGERPRINT, [fleet_issue_factory.AUTO_LABEL])]

    decision = fleet_issue_factory.decide_action(
        FINGERPRINT,
        open_issues,
        [NOW - 1, NOW - 2],
        NOW,
        max_open_auto_issues=0,
        max_new_per_hour=0,
    )

    assert decision["action"] == "comment_existing"
    assert decision["reason"].startswith("duplicate")
    assert decision["issue_number"] == 42
    assert decision["comment_after_seconds"] is None


def test_decide_action_skips_duplicate_comment_during_cooldown():
    open_issues = [make_issue(42, FINGERPRINT)]

    decision = fleet_issue_factory.decide_action(
        FINGERPRINT,
        open_issues,
        [],
        NOW,
        last_comment_ts=NOW - 1000,
        comment_cooldown_seconds=1800,
    )

    assert decision["action"] == "skip"
    assert decision["reason"].startswith("cooldown")
    assert decision["issue_number"] == 42
    assert decision["comment_after_seconds"] == pytest.approx(800.0)


@pytest.mark.parametrize(
    "last_comment_ts",
    [None, NOW - 1800, NOW - 1801],
)
def test_decide_action_comments_when_cooldown_is_absent_or_expired(last_comment_ts):
    decision = fleet_issue_factory.decide_action(
        FINGERPRINT,
        [make_issue(42, FINGERPRINT)],
        [],
        NOW,
        last_comment_ts=last_comment_ts,
        comment_cooldown_seconds=1800,
    )

    assert decision["action"] == "comment_existing"
    assert decision["reason"].startswith("duplicate")
    assert decision["issue_number"] == 42
    assert decision["comment_after_seconds"] is None


@pytest.mark.parametrize(
    "labels",
    [
        ["fleet-bugfix", "other"],
        [{"name": "fleet-bugfix"}, {"name": "other"}],
    ],
)
def test_decide_action_enforces_open_limit_for_both_label_shapes(labels):
    decision = fleet_issue_factory.decide_action(
        OTHER_FINGERPRINT,
        [make_issue(10, FINGERPRINT, labels)],
        [NOW - 1, NOW - 2],
        NOW,
        max_open_auto_issues=1,
        max_new_per_hour=1,
    )

    assert decision == {
        "action": "skip",
        "reason": decision["reason"],
        "issue_number": None,
        "comment_after_seconds": None,
    }
    assert decision["reason"].startswith("open_limit")


@pytest.mark.parametrize(
    "open_issues",
    [
        [{"number": 1, "body": ""}],
        [{"number": 1, "body": "", "labels": None}],
        [{"number": 1, "body": "", "labels": [{"name": "other"}]}],
    ],
)
def test_decide_action_ignores_missing_none_and_non_auto_labels(open_issues):
    decision = fleet_issue_factory.decide_action(
        FINGERPRINT, open_issues, [], NOW, max_open_auto_issues=1
    )

    assert decision["action"] == "create_new"
    assert decision["reason"].startswith("new_fingerprint")


@pytest.mark.parametrize(
    ("recent_timestamps", "expected_action", "reason_prefix"),
    [
        ([NOW - 1, NOW - 3599, NOW - 3600, NOW + 1], "skip", "hourly_limit"),
        ([NOW - 3600, NOW - 7200, NOW + 1], "create_new", "new_fingerprint"),
    ],
)
def test_decide_action_counts_only_timestamps_inside_the_hour_window(
    recent_timestamps, expected_action, reason_prefix
):
    decision = fleet_issue_factory.decide_action(
        FINGERPRINT,
        [],
        recent_timestamps,
        NOW,
        max_new_per_hour=2,
    )

    assert decision["action"] == expected_action
    assert decision["reason"].startswith(reason_prefix)
    assert decision["issue_number"] is None
    assert decision["comment_after_seconds"] is None


def test_decide_action_creates_new_issue_when_all_limits_allow_it():
    decision = fleet_issue_factory.decide_action(
        FINGERPRINT,
        [make_issue(1, labels=["other"])],
        [NOW - 100],
        NOW,
        max_open_auto_issues=1,
        max_new_per_hour=2,
    )

    assert decision["action"] == "create_new"
    assert decision["reason"].startswith("new_fingerprint")
    assert decision["issue_number"] is None
    assert decision["comment_after_seconds"] is None


def test_build_issue_payload_redacts_title_and_body_and_includes_metadata():
    token = "ghp_" + "A" * 36
    error_text = f"\n{token} ValueError: broken\n{FAKE_PEM}"

    payload = fleet_issue_factory.build_issue_payload(
        "runtime",
        "worker",
        error_text,
        FINGERPRINT,
        sample_tail=f"tail {token}\n{FAKE_PEM}",
        occurrences=3,
        release_id="release-42",
    )

    assert payload["labels"] == ["fleet-bugfix"]
    assert payload["title"].startswith("[AutoFix] runtime/worker: ")
    assert len(payload["title"]) <= 90
    assert "<REDACTED_TOKEN>" in payload["title"]
    assert token not in payload["title"]
    body = payload["body"]
    assert f"<!-- fleet-bug-fingerprint: {FINGERPRINT} -->" in body
    assert "错误分类：runtime" in body
    assert "阶段：worker" in body
    assert "Release：release-42" in body
    assert "出现次数：3" in body
    assert "<REDACTED_TOKEN>" in body
    assert "<REDACTED_KEY>" in body
    assert token not in body
    assert "BEGIN FAKE PRIVATE KEY" not in body
    assert "ZmFrZS1ub3QtYS1yZWFsLWtleQ" not in body


def test_build_issue_payload_redacts_category_stage_and_release_metadata():
    token = "github_pat_" + "A_" * 18

    payload = fleet_issue_factory.build_issue_payload(
        f"runtime {token}",
        f"worker {token}",
        "broken",
        FINGERPRINT,
        release_id=f"release {token}",
    )

    assert token not in payload["title"]
    assert token not in payload["body"]
    assert payload["title"].count("<REDACTED_TOKEN>") == 2
    assert payload["body"].count("<REDACTED_TOKEN>") == 3


def test_build_issue_payload_truncates_title_to_90_characters():
    payload = fleet_issue_factory.build_issue_payload(
        "runtime", "worker", "x" * 500, FINGERPRINT
    )

    assert len(payload["title"]) == 90
    assert payload["title"].endswith("…")


def test_build_issue_payload_truncates_both_snippets_to_1500_characters():
    payload = fleet_issue_factory.build_issue_payload(
        "runtime",
        "worker",
        "E" * 1600,
        FINGERPRINT,
        sample_tail="T" * 1700,
    )

    body = payload["body"]
    assert "E" * 1500 in body
    assert "E" * 1501 not in body
    assert "T" * 1500 in body
    assert "T" * 1501 not in body


@pytest.mark.parametrize("snippet_field", ["error_text", "sample_tail"])
def test_build_issue_payload_redacts_tokens_before_truncating_snippets(snippet_field):
    token = "ghp_" + "A" * 36
    snippet = "ordinary first line\n" + "x" * 1460 + " " + token
    snippets = {"error_text": "ordinary failure", "sample_tail": ""}
    snippets[snippet_field] = snippet

    payload = fleet_issue_factory.build_issue_payload(
        "runtime",
        "worker",
        snippets["error_text"],
        FINGERPRINT,
        sample_tail=snippets["sample_tail"],
    )

    assert "ghp_" not in payload["body"]
    assert token not in payload["body"]
    assert "<REDACTED_TOKEN>" in payload["body"]


@pytest.mark.parametrize("snippet_field", ["error_text", "sample_tail"])
def test_build_issue_payload_redacts_pem_before_truncating_snippets(snippet_field):
    key_content = "ZmFrZS1ub3QtYS1yZWFsLWtleQ==" * 4
    long_pem = (
        "-----BEGIN FAKE PRIVATE KEY-----\n"
        + key_content
        + "\n-----END FAKE PRIVATE KEY-----"
    )
    snippet = "ordinary first line\n" + "x" * 1400 + "\n" + long_pem
    snippets = {"error_text": "ordinary failure", "sample_tail": ""}
    snippets[snippet_field] = snippet

    payload = fleet_issue_factory.build_issue_payload(
        "runtime",
        "worker",
        snippets["error_text"],
        FINGERPRINT,
        sample_tail=snippets["sample_tail"],
    )

    assert "BEGIN FAKE PRIVATE KEY" not in payload["body"]
    assert "ZmFrZS1ub3QtYS1yZWFsLWtleQ" not in payload["body"]
    assert "<REDACTED_KEY>" in payload["body"]


@pytest.mark.parametrize(
    ("allowed_files", "expected_text"),
    [
        (
            ["src/rules.py", "tests/test_rules.py"],
            "只允许修改以下文件",
        ),
        (None, "默认只允许修改非保护的业务/规则代码文件"),
    ],
)
def test_build_issue_payload_describes_allowed_files(allowed_files, expected_text):
    payload = fleet_issue_factory.build_issue_payload(
        "runtime",
        "worker",
        "broken",
        FINGERPRINT,
        allowed_files=allowed_files,
    )

    body = payload["body"]
    assert expected_text in body
    if allowed_files is None:
        assert "只允许修改以下文件" not in body
    else:
        assert "- `src/rules.py`" in body
        assert "- `tests/test_rules.py`" in body
        assert "默认只允许修改非保护的业务/规则代码文件" not in body


def test_build_issue_payload_contains_constraints_red_green_and_fixed_footer():
    payload = fleet_issue_factory.build_issue_payload(
        "runtime", "worker", "broken", FINGERPRINT
    )

    body = payload["body"]
    assert "预算保护" in body
    assert ".github/workflows/" in body
    assert "token" in body
    assert "密钥" in body
    assert "tests/test_" in body
    assert "回归测试" in body
    assert "复现该错误" in body
    assert "旧基线上失败" in body
    assert "Red" in body
    assert "修复后通过" in body
    assert "Green" in body
    assert "全量 pytest 通过" in body
    assert body.endswith(FIXED_FOOTER)


def test_build_issue_payload_uses_placeholders_for_empty_optional_metadata():
    payload = fleet_issue_factory.build_issue_payload(
        "runtime", "", "broken", FINGERPRINT
    )

    assert payload["title"] == "[AutoFix] runtime/-: broken"
    assert "阶段：-" in payload["body"]
    assert "Release：-" in payload["body"]
    assert "无" in payload["body"]


def test_apply_decision_and_record_filters_appends_and_deep_copies_state():
    state = {
        "create_timestamps": [NOW - 3600, NOW - 3599, NOW + 1],
        "last_comments": {"old": 1.0},
        "unknown": {"items": [1]},
    }
    original = copy.deepcopy(state)

    updated = fleet_issue_factory.apply_decision_and_record(
        {"action": "create_new"}, state, FINGERPRINT, NOW
    )

    assert updated == {
        "create_timestamps": [NOW - 3599, NOW],
        "last_comments": {"old": 1.0},
        "unknown": {"items": [1]},
    }
    assert state == original
    assert updated is not state
    assert updated["unknown"] is not state["unknown"]


def test_apply_decision_and_record_updates_last_comment_and_filters_timestamps():
    state = {
        "create_timestamps": [NOW - 3600, NOW - 10],
        "last_comments": {FINGERPRINT: 1.0, "other": 2.0},
    }
    original = copy.deepcopy(state)

    updated = fleet_issue_factory.apply_decision_and_record(
        {"action": "comment_existing"}, state, FINGERPRINT, NOW
    )

    assert updated["create_timestamps"] == [NOW - 10]
    assert updated["last_comments"] == {FINGERPRINT: NOW, "other": 2.0}
    assert state == original


def test_apply_decision_and_record_skip_only_filters_timestamps():
    state = {
        "create_timestamps": [NOW - 10, NOW + 1],
        "last_comments": {FINGERPRINT: 1.0},
    }
    original = copy.deepcopy(state)

    updated = fleet_issue_factory.apply_decision_and_record(
        {"action": "skip"}, state, FINGERPRINT, NOW
    )

    assert updated == {
        "create_timestamps": [NOW - 10],
        "last_comments": {FINGERPRINT: 1.0},
    }
    assert state == original


def test_apply_decision_and_record_initializes_missing_state_containers():
    updated = fleet_issue_factory.apply_decision_and_record(
        {"action": "skip"}, {}, FINGERPRINT, NOW
    )

    assert updated == {"create_timestamps": [], "last_comments": {}}


def test_apply_decision_and_record_keeps_repeated_create_state_bounded():
    state = {}

    for minute in range(200):
        state = fleet_issue_factory.apply_decision_and_record(
            {"action": "create_new"}, state, FINGERPRINT, float(minute * 60)
        )

    assert state["create_timestamps"] == [
        float(minute * 60) for minute in range(140, 200)
    ]
    assert len(state["create_timestamps"]) == 60
