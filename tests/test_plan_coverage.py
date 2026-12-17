import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.plan("A-00-AC4")
def test_plan_coverage_lists_every_acceptance_check():
    plan = (ROOT / "control" / "plans" / "phase-a.md").read_text(encoding="utf-8")
    expected = re.findall(r"^[ ]+- (A-\d{2}-AC\d+)：", plan, flags=re.MULTILINE)
    assert expected, "计划中应至少有一个验收检查"

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "plan_coverage.py"), "--list"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    listed = re.findall(r"^  (A-\d{2}-AC\d+)\b", proc.stdout, flags=re.MULTILINE)
    assert listed == expected
