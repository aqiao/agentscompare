import copy

import pytest

from agentscompare.redaction import REDACTION_VERSION, redact_text, redact_value


def test_redaction_version_is_frozen():
    assert REDACTION_VERSION == "1"


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER", "bEaReR"])
def test_bearer_token_is_redacted_and_scheme_is_preserved(scheme):
    secret = "token-value_123"
    result = redact_text(f"Authorization: {scheme} {secret}")

    assert secret not in result
    assert result == f"Authorization: {scheme} [REDACTED:bearer_token]"


@pytest.mark.parametrize("header", ["Cookie", "Set-Cookie", "set-cookie"])
def test_cookie_headers_are_redacted_to_end_of_line(header):
    secret = "session=secret-value; theme=dark"
    result = redact_text(f"{header}: {secret}\nnext: visible")

    assert secret not in result
    assert result == f"{header}: [REDACTED:cookie]\nnext: visible"


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "api-key",
        "apikey",
        "x-api-key",
        "KIMI_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENAI_API_KEY",
    ],
)
def test_quoted_api_key_assignment_is_redacted_and_name_is_preserved(name):
    secret = "synthetic-api-key-value"
    result = redact_text(f'{name}="{secret}"')

    assert secret not in result
    assert result == f"{name}=[REDACTED:api_key]"


def test_unquoted_api_key_assignment_supports_colon_and_preserves_spacing():
    secret = "synthetic-api-key-value"
    result = redact_text(f"api-key :  {secret}, next=value")

    assert secret not in result
    assert result == "api-key :  [REDACTED:api_key], next=value"


@pytest.mark.parametrize("secret", ["sk-" + "a" * 16, "sk-ant-" + "b" * 16])
def test_sk_prefixed_api_key_is_redacted_anywhere(secret):
    result = redact_text(f"before {secret} after")

    assert secret not in result
    assert result == "before [REDACTED:api_key] after"


@pytest.mark.parametrize(
    "name",
    ["access_token", "refresh_token", "auth_token", "client_secret", "password", "secret"],
)
def test_secret_assignment_is_redacted_and_name_is_preserved(name):
    secret = f"synthetic-{name}-value"
    result = redact_text(f"{name}={secret}")

    assert secret not in result
    assert result == f"{name}=[REDACTED:secret]"


def test_quoted_secret_assignment_is_redacted():
    secret = "synthetic secret with spaces"
    result = redact_text(f"client_secret: '{secret}'")

    assert secret not in result
    assert result == "client_secret: [REDACTED:secret]"


@pytest.mark.parametrize("prefix", ["AKIA", "ASIA"])
def test_aws_access_key_is_redacted(prefix):
    secret = prefix + "A1" * 8
    result = redact_text(f"aws={secret}")

    assert secret not in result
    assert result == "aws=[REDACTED:secret]"


@pytest.mark.parametrize("prefix", ["ghp", "gho", "ghu", "ghs", "ghr"])
def test_github_token_is_redacted(prefix):
    secret = f"{prefix}_{'a' * 36}"
    result = redact_text(f"github={secret}")

    assert secret not in result
    assert result == "github=[REDACTED:secret]"


def test_github_personal_access_token_is_redacted():
    secret = f"github_pat_{'A_' * 11}"
    result = redact_text(secret)

    assert secret not in result
    assert result == "[REDACTED:secret]"


@pytest.mark.parametrize("prefix", ["xoxa", "xoxb", "xoxp", "xoxr", "xoxs"])
def test_slack_token_is_redacted(prefix):
    secret = f"{prefix}-{'a' * 10}"
    result = redact_text(f"slack={secret}")

    assert secret not in result
    assert result == "slack=[REDACTED:secret]"


def test_jwt_is_redacted():
    secret = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature_value"
    result = redact_text(f"jwt={secret}")

    assert secret not in result
    assert result == "jwt=[REDACTED:secret]"


def test_jwt_with_trailing_base64url_punctuation_is_fully_redacted():
    secret = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature-"
    assert redact_text(secret) == "[REDACTED:secret]"


def test_slack_token_with_trailing_hyphen_is_fully_redacted():
    secret = f"xoxb-{'a' * 10}-"
    assert redact_text(secret) == "[REDACTED:secret]"


def test_multiline_pem_private_key_is_redacted_as_one_block():
    private_key = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "c2VjcmV0LWxpbmUtMQ==\n"
        "c2VjcmV0LWxpbmUtMg==\n"
        "-----END RSA PRIVATE KEY-----"
    )
    result = redact_text(f"before\n{private_key}\nafter")

    assert private_key not in result
    assert "c2VjcmV0" not in result
    assert result == "before\n[REDACTED:secret]\nafter"


def test_email_is_redacted():
    secret = "user.name+tag@example.co.uk"
    result = redact_text(f"Contact {secret} for help")

    assert secret not in result
    assert result == "Contact [REDACTED:email] for help"


@pytest.mark.parametrize(
    ("key", "category"),
    [
        ("authorization", "bearer_token"),
        ("Proxy-Authorization", "bearer_token"),
        ("COOKIE", "cookie"),
        ("Set-Cookie", "cookie"),
        ("api_key", "api_key"),
        ("APIKEY", "api_key"),
        ("api-key", "api_key"),
        ("X-API-KEY", "api_key"),
        ("KIMI_API_KEY", "api_key"),
        ("access_token", "secret"),
        ("REFRESH_TOKEN", "secret"),
        ("auth_token", "secret"),
        ("client_secret", "secret"),
        ("Password", "secret"),
        ("secret", "secret"),
        ("PRIVATE_KEY", "secret"),
    ],
)
def test_matching_dict_key_redacts_entire_string_value(key, category):
    result = redact_value({key: "sensitive-value"})

    assert result == {key: f"[REDACTED:{category}]"}


def test_redact_value_recurses_through_nested_dict_list_and_tuple_without_mutation():
    source = {
        "items": [
            {"Authorization": "Bearer nested-secret"},
            ({"KIMI_API_KEY": "nested-key"}, "Contact person@example.com"),
            {"password": ["password=listed-secret"]},
        ],
        "count": 3,
        7: "plain",
    }
    snapshot = copy.deepcopy(source)

    result = redact_value(source)

    assert result == {
        "items": [
            {"Authorization": "[REDACTED:bearer_token]"},
            [{"KIMI_API_KEY": "[REDACTED:api_key]"}, "Contact [REDACTED:email]"],
            {"password": ["password=[REDACTED:secret]"]},
        ],
        "count": 3,
        7: "plain",
    }
    assert source == snapshot


@pytest.mark.parametrize("value", [1, 1.5, True, False, None])
def test_non_string_scalars_are_returned_unchanged(value):
    assert redact_value(value) is value


def test_non_string_values_under_sensitive_keys_are_recursed_normally():
    source = {
        "password": 42,
        "secret": False,
        "private_key": None,
        "api_key": 1.5,
        "authorization": [{"message": "person@example.com"}],
    }
    snapshot = copy.deepcopy(source)

    result = redact_value(source)

    assert result == {
        "password": 42,
        "secret": False,
        "private_key": None,
        "api_key": 1.5,
        "authorization": [{"message": "[REDACTED:email]"}],
    }
    assert source == snapshot


def test_key_matching_is_exact_and_dictionary_keys_are_unchanged():
    source = {"authorization_extra": "untouched", "api_key ": "also untouched"}
    result = redact_value(source)

    assert result == source
    assert list(result) == list(source)


@pytest.mark.parametrize(
    "text",
    [
        "a" * 40,
        "0123456789abcdef" * 4,
        "123e4567-e89b-42d3-a456-426614174000",
        "2026-12-16T16:00:00Z",
        "run_01J6X7M8V0K2N4P6Q8R0T2W4Y6",
        "/home/user/project/src/file.py",
        "/home/u/task-management-service/main.py",
        "/tmp/disk-usage-report-2026/log.txt",
        "runs/risk-assessment-notes/raw-events.jsonl#L3",
        "runs/x/raw-events.jsonl#L3",
        "<REDACTED_KEY>",
        "<REDACTED_EMAIL>",
        "<REDACTED_ACCOUNT>",
        "<SANDBOX>",
        "<HOME>",
        "[REDACTED:api_key]",
        "[REDACTED:bearer_token]",
        "[REDACTED:cookie]",
        "[REDACTED:secret]",
        "[REDACTED:email]",
    ],
)
def test_non_sensitive_values_and_existing_placeholders_are_unchanged(text):
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "Bearer <REDACTED_KEY>",
        "Cookie: <REDACTED_KEY>",
        "KIMI_API_KEY=<REDACTED_KEY>",
        "password=<REDACTED_KEY>",
        "email=<REDACTED_EMAIL>",
    ],
)
def test_existing_placeholders_in_context_are_not_rewritten(text):
    assert redact_text(text) == text


def test_redact_value_preserves_existing_placeholders_under_sensitive_keys():
    source = {
        "authorization": "<REDACTED_KEY>",
        "cookie": "[REDACTED:cookie]",
        "password": "<REDACTED_KEY>",
    }

    assert redact_value(source) == source


def test_redaction_is_idempotent_and_deterministic():
    text = (
        "Bearer bearer-secret\n"
        "Cookie: session=cookie-secret\n"
        "KIMI_API_KEY=api-key-secret\n"
        "sk-ant-abcdefghijklmnop\n"
        "password=password-secret\n"
        f"AKIA{'A1' * 8}\n"
        f"ghp_{'a' * 36}\n"
        f"github_pat_{'a' * 22}\n"
        f"xoxb-{'a' * 10}\n"
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature\n"
        "person@example.com"
    )

    first = redact_text(text)
    second = redact_text(text)

    assert first == second
    assert redact_text(first) == first
    assert redact_value(redact_value({"payload": text})) == redact_value({"payload": text})


def test_cookie_containing_placeholder_and_secret_is_fully_redacted():
    result = redact_text("Cookie: a=<HOME>; session=REALSECRET")

    assert "REALSECRET" not in result
    assert result == "Cookie: [REDACTED:cookie]"


def test_quoted_secret_containing_placeholder_is_fully_redacted():
    result = redact_text('password="abc<HOME>REALSECRET"')

    assert "REALSECRET" not in result
    assert result == "password=[REDACTED:secret]"


def test_pem_containing_placeholder_is_fully_redacted():
    private_key = (
        "-----BEGIN PRIVATE KEY-----\n"
        "<HOME>\n"
        "REALSECRET\n"
        "-----END PRIVATE KEY-----"
    )

    result = redact_text(private_key)

    assert "REALSECRET" not in result
    assert result == "[REDACTED:secret]"


@pytest.mark.parametrize(
    ("source", "category"),
    [
        ({"password": "REALSECRET <HOME>"}, "secret"),
        ({"authorization": "Basic REALSECRET <REDACTED_KEY>"}, "bearer_token"),
        ({"cookie": "a=[REDACTED:email]; sid=REALSECRET"}, "cookie"),
        ({"api_key": "prefix <HOME> REALSECRET"}, "api_key"),
    ],
)
def test_sensitive_dict_values_mixing_placeholders_and_secrets_are_replaced(source, category):
    result = redact_value(source)

    assert result == {next(iter(source)): f"[REDACTED:{category}]"}
    assert "REALSECRET" not in str(result)


@pytest.mark.parametrize(
    ("name", "category"),
    [("api_key", "api_key"), ("password", "secret"), ("client_secret", "secret")],
)
def test_json_string_assignments_are_redacted(name, category):
    result = redact_text(f'{{"{name}": "REALSECRET"}}')

    assert "REALSECRET" not in result
    assert result == f'{{"{name}": [REDACTED:{category}]}}'


@pytest.mark.parametrize(
    ("name", "category"), [("api_key", "api_key"), ("password", "secret")]
)
def test_escaped_json_string_assignments_are_redacted(name, category):
    result = redact_text(rf'{{\"{name}\": \"REALSECRET\"}}')

    assert "REALSECRET" not in result
    assert result == rf'{{\"{name}\": [REDACTED:{category}]}}'


@pytest.mark.parametrize(
    ("name", "category"), [("api_key", "api_key"), ("password", "secret")]
)
def test_escaped_json_assignment_preserves_adjacent_fields(name, category):
    source = rf'{{\"{name}\": \"REALSECRET\", \"model\": \"k2\", \"path\": \"/a\"}}'

    result = redact_text(source)

    assert "REALSECRET" not in result
    assert result == (
        rf'{{\"{name}\": [REDACTED:{category}], \"model\": \"k2\", \"path\": \"/a\"}}'
    )


@pytest.mark.parametrize("prefix", [r"x\n", r"x\t", r"x\r"])
def test_password_after_escaped_whitespace_is_redacted(prefix):
    result = redact_text(f"{prefix}password=REALSECRET")

    assert "REALSECRET" not in result
    assert result == f"{prefix}password=[REDACTED:secret]"


@pytest.mark.parametrize("prefix", [r"x\n", r"x\t", r"x\r"])
def test_bearer_after_escaped_whitespace_is_redacted(prefix):
    result = redact_text(f"{prefix}Bearer REALSECRET")

    assert "REALSECRET" not in result
    assert result == f"{prefix}Bearer [REDACTED:bearer_token]"


@pytest.mark.parametrize("prefix", [r"x\n", r"x\t"])
def test_sk_key_after_escaped_whitespace_is_redacted(prefix):
    secret = "sk-abcdefghijklmnop"

    result = redact_text(f"{prefix}{secret}")

    assert secret not in result
    assert result == f"{prefix}[REDACTED:api_key]"


def test_github_token_followed_by_underscore_is_redacted():
    secret = f"ghp_{'a' * 36}"

    result = redact_text(f"{secret}_")

    assert secret not in result
    assert result == "[REDACTED:secret]_"


def test_bearer_token_includes_colon():
    result = redact_text("Bearer abc:REALSECRET")

    assert "REALSECRET" not in result
    assert result == "Bearer [REDACTED:bearer_token]"


def test_adjacent_emails_are_both_redacted():
    result = redact_text("first@example.com,second@example.com")

    assert result == "[REDACTED:email],[REDACTED:email]"


def test_overlapping_email_matches_are_idempotent():
    result = redact_text("a@b.coapi_keya@b.co")

    assert result == "[REDACTED:email][REDACTED:email]"
    assert redact_text(result) == result


def test_long_non_email_input_is_returned_unchanged():
    text = "a" * 40_000

    assert redact_text(text) == text


def test_repeated_jwt_prefix_is_returned_unchanged():
    text = "eyJ-" * 20_000

    assert redact_text(text) == text


def test_redact_value_preserves_bearer_scheme_with_existing_placeholder():
    source = {"authorization": "Bearer <REDACTED_KEY>"}

    assert redact_value(source) == source
