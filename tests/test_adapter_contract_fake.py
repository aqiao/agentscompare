import pytest
from adapter_contract import AdapterContract

from agentscompare.adapters.fake import SCENARIOS, FakeAdapter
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
    @pytest.mark.plan("A-09-AC3")
    def test_supported_usage_and_cost_return_real_records(self, sandbox):
        scenario = {
            **SCENARIOS["success"],
            "usage": [
                {
                    "channel": "stream",
                    "unit": "token",
                    "kind": "input_tokens",
                    "quantity": 7,
                    "model": "fake-model",
                    "source_ref": "stream:1",
                    "parser_version": "fake-1",
                }
            ],
        }
        adapter = FakeAdapter(
            scenario,
            cost={"amount": "1.25", "currency": "USD", "source": "contract"},
        )
        prepared = self.prepare(adapter, sandbox)
        process = adapter.start(prepared)
        try:
            assert list(self.iter_events(adapter, process))
            assert process.wait(timeout=self.process_timeout) == 0
            self.check_supported_operations(adapter, prepared)
        finally:
            self.cleanup_process(adapter, process)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC2")
    def test_unsupported_usage_reruns_unsupported_operation_contract(self, sandbox):
        adapter = FakeAdapter(
            "success",
            unsupported={Capability.supports_usage_report: "契约测试禁用用量上报"},
        )

        self.check_unsupported_operations(adapter, sandbox)

    @pytest.mark.plan("A-09-AC1")
    @pytest.mark.plan("A-09-AC2")
    def test_unsupported_prepare_requirements_rerun_operation_contract(self, sandbox):
        adapter = FakeAdapter(
            "success",
            unsupported={
                Capability.supports_model_selection: "契约测试禁用模型选择",
                Capability.supports_plan_mode: "契约测试禁用计划模式",
                Capability.supports_read_only_mode: "契约测试禁用只读模式",
                Capability.supports_permission_policy: "契约测试禁用权限策略",
                Capability.supports_clean_profile: "契约测试禁用独立配置",
            },
        )

        self.check_unsupported_operations(adapter, sandbox)
