import sys
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import check_policy_gate as gate  # noqa: E402


def test_protected_paths_blocked_without_label_and_allowed_with_label():
    files = ["scripts/fleet_scheduler.py", ".github/workflows/ci.yml"]
    blocked = gate.evaluate_policy(files, labels=set())
    assert len(blocked) == 2

    allowed = gate.evaluate_policy(files, labels={gate.CORE_LABEL}, diff_text="")
    assert allowed == []


def test_rule_ast_forbids_side_effects_even_with_label():
    bad_sources = [
        "import subprocess\nsubprocess.run(['id'])\n",
        "import os\nx = os.environ.get('PAT')\n",
        "x = eval('1+1')\n",
        "f = open('/etc/passwd').read()\n",
        "p = Path('/tmp/a')\np.write_text('x')\n",
    ]
    for src in bad_sources:
        errors = gate.check_rule_ast(src, "scripts/fleet_recovery.py")
        assert errors, src

        violations = gate.evaluate_policy(
            ["scripts/fleet_recovery.py"],
            labels={gate.CORE_LABEL},
            rule_sources={"scripts/fleet_recovery.py": src},
        )
        assert violations


def test_pure_rule_module_passes_ast_check():
    source = "import json\nimport re\n\ndef match(text):\n    return bool(re.search('a', text))\n"
    assert gate.check_rule_ast(source, "scripts/fleet_recovery.py") == []


def test_current_repo_fleet_recovery_is_pure():
    repo_root = Path(__file__).resolve().parents[1]
    source = (repo_root / "scripts/fleet_recovery.py").read_text()
    assert gate.check_rule_ast(source, "scripts/fleet_recovery.py") == []


def test_budget_lines_protected_outside_tests():
    diff = (
        "+++ b/scripts/fleet_recovery.py\n"
        "-    limit = 200\n"
        "+    limit = 999  # max_issue_kiro_credits\n"
    )
    assert gate.check_budget_diff(diff, labels=set())
    assert gate.check_budget_diff(diff, labels={gate.CORE_LABEL}) == []

    test_diff = diff.replace("+++ b/scripts/fleet_recovery.py", "+++ b/tests/test_x.py")
    assert gate.check_budget_diff(test_diff, labels=set()) == []


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/test.yml",
        "pyproject.toml",
        "control/fleet-agents.json",
        "scripts/sequence_plan_issues.py",
        "scripts/check_policy_gate.py",
    ],
)
def test_each_protected_entry_requires_label(path):
    assert gate.is_protected_path(path)


def test_budget_keywords_in_markdown_docs_are_not_blocked():
    doc_diff = (
        "+++ b/control/architecture/architecture.md\n"
        "+ 错误码为 BUDGET_EXCEEDED，受 max_issue_kiro_credits 控制。\n"
    )
    assert gate.check_budget_diff(doc_diff, labels=set()) == []
