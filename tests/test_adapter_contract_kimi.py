import sys
from pathlib import Path

import pytest
from adapter_contract import AdapterContract

from agentscompare.adapters.kimi import KimiAdapter

REPLAY_AGENT = Path(__file__).resolve().parent / "kimi_replay_agent.py"
MODEL = "kimi-code/k3.2-flash"


@pytest.mark.plan("A-13-AC1")
class TestKimiAdapterContract(AdapterContract):
    @pytest.fixture
    def make_adapter(self, tmp_path):
        scenarios = {
            "success_with_edit": "success",
            "agent_error": "agent_error",
            "hang": "hang",
        }

        def factory(kind):
            if kind == "start_failure":
                executable = (str(tmp_path / "missing-kimi"),)
            else:
                executable = (
                    sys.executable,
                    str(REPLAY_AGENT),
                    "--scenario",
                    scenarios[kind],
                    "--",
                )
            return KimiAdapter(
                kimi_version="2.11.1",
                default_model=MODEL,
                executable=executable,
                cancel_grace_seconds=0.1,
            )

        return factory

    @pytest.fixture
    def expected_edits(self):
        edits = {
            "success_with_edit": ("A11_PROBE.txt",),
            "hang": ("partial.txt",),
        }
        return lambda kind: edits.get(kind, ())
