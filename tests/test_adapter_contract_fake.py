import pytest
from adapter_contract import AdapterContract

from agentscompare.adapters.fake import FakeAdapter
from agentscompare.adapters.spi import Capability, Unsupported


class TestFakeAdapterContract(AdapterContract):
    @pytest.fixture
    def make_adapter(self):
        scenarios = {
            "success_with_edit": "success",
            "agent_error": "error",
            "hang": "timeout",
            "start_failure": "start_failure",
        }
        return lambda kind: FakeAdapter(scenarios[kind])

    @pytest.fixture
    def expected_edits(self):
        edits = {
            "success_with_edit": ("hello.txt",),
            "hang": ("partial.txt",),
        }
        return lambda kind: edits.get(kind, ())

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC2")
    def test_default_cost_report_is_explicitly_unsupported(self, sandbox):
        adapter = FakeAdapter("success")
        prepared = self.prepare(adapter, sandbox)
        declared = adapter.capabilities().query(Capability.supports_cost_report)

        assert isinstance(declared, Unsupported)
        self.assert_unsupported(adapter.collect_cost(prepared), declared)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC2")
    def test_unsupported_usage_reruns_unsupported_operation_contract(self, sandbox):
        adapter = FakeAdapter(
            "success",
            unsupported={Capability.supports_usage_report: "契约测试禁用用量上报"},
        )

        self.check_unsupported_operations(adapter, sandbox)
