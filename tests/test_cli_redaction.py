import json
import sys
from types import SimpleNamespace

import pytest

from agentscompare import cli
from agentscompare.errors import AgentsCompareError

SAMPLES = [
    pytest.param(
        "Bearer bearer-secret-token",
        "bearer-secret-token",
        "Bearer [REDACTED:bearer_token]",
        id="bearer_token",
    ),
    pytest.param(
        "Cookie: session=cookie-secret-value",
        "cookie-secret-value",
        "Cookie: [REDACTED:cookie]",
        id="cookie",
    ),
    pytest.param(
        "api_key=api-key-secret-value",
        "api-key-secret-value",
        "api_key=[REDACTED:api_key]",
        id="api_key",
    ),
    pytest.param(
        "password=password-secret-value",
        "password-secret-value",
        "password=[REDACTED:secret]",
        id="secret",
    ),
    pytest.param(
        "person@example.com",
        "person@example.com",
        "[REDACTED:email]",
        id="email",
    ),
]


def _run_main(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["agentscompare", *args])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    return exc_info.value.code, capsys.readouterr()


def _spec_with_path(path):
    return SimpleNamespace(
        path=path,
        requirement={"id": "req"},
        requirement_hash="requirement-hash",
        tasks=[],
        order=[],
    )


def _assert_redacted(output, original_value, expected):
    assert original_value not in output
    assert expected in output


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize(("sensitive_text", "original_value", "expected"), SAMPLES)
def test_json_success_redacts_entire_output(
    monkeypatch, capsys, sensitive_text, original_value, expected
):
    monkeypatch.setattr(cli, "check_spec", lambda _: _spec_with_path(sensitive_text))

    exit_code, captured = _run_main(
        monkeypatch, capsys, "--json", "task", "validate", "spec.yml"
    )

    assert exit_code == 0
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    assert set(payload) == {"ok", "data"}
    assert payload["ok"] is True
    assert payload["data"]["spec_path"] == expected
    _assert_redacted(captured.out, original_value, expected)


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize(("sensitive_text", "original_value", "expected"), SAMPLES)
def test_json_business_error_redacts_message_and_details(
    monkeypatch, capsys, sensitive_text, original_value, expected
):
    def raise_sensitive_error(_):
        raise AgentsCompareError(
            "invalid_spec",
            f"failed: {sensitive_text}",
            {
                "issues": [
                    {
                        "path": f"path {sensitive_text}",
                        "message": f"invalid {sensitive_text}",
                    }
                ],
                "value": sensitive_text,
            },
        )

    monkeypatch.setattr(cli, "check_spec", raise_sensitive_error)

    exit_code, captured = _run_main(
        monkeypatch, capsys, "--json", "task", "validate", "spec.yml"
    )

    assert exit_code == 1
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    assert set(payload) == {"ok", "error"}
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_spec"
    assert expected in payload["error"]["message"]
    issue = payload["error"]["details"]["issues"][0]
    assert expected in issue["path"]
    assert expected in issue["message"]
    _assert_redacted(captured.out, original_value, expected)


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize(("sensitive_text", "original_value", "expected"), SAMPLES)
def test_text_data_output_is_redacted(
    monkeypatch, capsys, sensitive_text, original_value, expected
):
    monkeypatch.setattr(cli, "check_spec", lambda _: _spec_with_path(sensitive_text))

    exit_code, captured = _run_main(monkeypatch, capsys, "task", "validate", "spec.yml")

    assert exit_code == 0
    assert captured.err == ""
    assert f"spec_path: {expected}\n" in captured.out
    _assert_redacted(captured.out, original_value, expected)


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize(("sensitive_text", "original_value", "expected"), SAMPLES)
def test_text_business_error_is_redacted(
    monkeypatch, capsys, sensitive_text, original_value, expected
):
    def raise_sensitive_error(_):
        raise AgentsCompareError(
            "invalid_spec",
            f"failed: {sensitive_text}",
            {
                "issues": [
                    {
                        "path": f"path {sensitive_text}",
                        "message": f"invalid {sensitive_text}",
                    }
                ]
            },
        )

    monkeypatch.setattr(cli, "check_spec", raise_sensitive_error)

    exit_code, captured = _run_main(monkeypatch, capsys, "task", "validate", "spec.yml")

    assert exit_code == 1
    assert captured.out == ""
    assert "错误 [invalid_spec]" in captured.err
    _assert_redacted(captured.err, original_value, expected)


@pytest.mark.plan("A-16-AC1")
@pytest.mark.parametrize(("sensitive_text", "original_value", "expected"), SAMPLES)
def test_text_click_error_is_redacted_without_changing_exit_code(
    monkeypatch, capsys, sensitive_text, original_value, expected
):
    exit_code, captured = _run_main(monkeypatch, capsys, sensitive_text)

    assert exit_code == 2
    assert captured.out == ""
    _assert_redacted(captured.err, original_value, expected)
