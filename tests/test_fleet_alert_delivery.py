import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import fleet_alert_delivery as delivery  # noqa: E402

BASE_TIME = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
BASE_ISO = BASE_TIME.isoformat()
ISSUES_PATH = "repos/owner/repo/issues?state=open&labels=fleet-alerts&per_page=30"


def _fetch_alerts(db_path):
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            rows = connection.execute("SELECT * FROM alerts ORDER BY id").fetchall()
            return [dict(row) for row in rows]
    finally:
        connection.close()


def test_schema_is_idempotent_and_record_alert_applies_defaults(tmp_path):
    db_path = tmp_path / "nested" / "alerts.db"

    delivery.ensure_alerts_schema(db_path)
    delivery.ensure_alerts_schema(db_path)
    alert_id = delivery.record_alert(
        db_path,
        {"role": "backend", "title": "模型用量", "metrics": {"次数": 2}},
        now_iso=BASE_ISO,
    )

    assert isinstance(alert_id, int)
    assert alert_id > 0
    row = _fetch_alerts(db_path)[0]
    assert row["alert_type"] == "general_alert"
    assert row["severity"] == "warning"
    assert row["role"] == "backend"
    assert row["dedupe_key"] == "general_alert:backend"
    assert row["body"] == "模型用量"
    assert row["metrics_json"] == '{"次数": 2}'
    assert row["delivery_status"] == "pending"
    assert row["delivered_to"] is None
    assert row["last_error"] is None
    assert row["created_at"] == BASE_ISO

    connection = sqlite3.connect(db_path)
    try:
        index = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("idx_alerts_dedupe_created",),
        ).fetchone()
    finally:
        connection.close()
    assert index is not None


def test_record_alert_persists_explicit_fields(tmp_path):
    db_path = tmp_path / "alerts.db"
    alert = {
        "alert_type": "runner_failure",
        "severity": "critical",
        "role": "backend",
        "issue_number": 85,
        "task_id": "task-1",
        "dedupe_key": "custom-key",
        "title": "运行失败",
        "body": "详细正文",
        "metrics": {"attempts": 3},
    }

    delivery.record_alert(db_path, alert, now_iso="2027-01-01T12:00:00Z")

    row = _fetch_alerts(db_path)[0]
    assert row["alert_type"] == "runner_failure"
    assert row["severity"] == "critical"
    assert row["issue_number"] == 85
    assert row["task_id"] == "task-1"
    assert row["dedupe_key"] == "custom-key"
    assert row["body"] == "详细正文"
    assert json.loads(row["metrics_json"]) == {"attempts": 3}
    assert row["created_at"] == "2027-01-01T12:00:00Z"


def test_record_alert_serializes_non_json_metric_values(tmp_path):
    db_path = tmp_path / "alerts.db"
    observed_at = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    alert_id = delivery.record_alert(
        db_path, {"metrics": {"observed_at": observed_at}}, now_iso=BASE_ISO
    )

    assert alert_id > 0
    row = _fetch_alerts(db_path)[0]
    assert json.loads(row["metrics_json"]) == {"observed_at": str(observed_at)}


def test_cooldown_suppresses_recent_key_and_allows_other_or_expired_keys(tmp_path):
    db_path = tmp_path / "alerts.db"
    delivery.record_alert(db_path, {"dedupe_key": "usage:backend"}, now_iso=BASE_ISO)
    recent = {"dedupe_key": "usage:backend", "body": "recent"}
    other = {"dedupe_key": "usage:frontend", "body": "other"}

    within = delivery.filter_alerts_by_db_cooldown(
        db_path, [recent, other], BASE_TIME.timestamp() + 60
    )
    expired = delivery.filter_alerts_by_db_cooldown(
        db_path, [recent, other], BASE_TIME.timestamp() + 1800
    )

    assert within == [other]
    assert expired == [recent, other]


def test_cooldown_ignores_failed_rows_and_does_not_suppress_same_batch(tmp_path):
    db_path = tmp_path / "alerts.db"
    failed_id = delivery.record_alert(db_path, {"dedupe_key": "old"}, now_iso=BASE_ISO)
    connection = sqlite3.connect(db_path)
    try:
        with connection:
            connection.execute(
                "UPDATE alerts SET delivery_status = 'failed_all' WHERE id = ?", (failed_id,)
            )
    finally:
        connection.close()
    candidates = [{"dedupe_key": "fresh"}, {"dedupe_key": "fresh"}]

    passed = delivery.filter_alerts_by_db_cooldown(
        db_path,
        [{"dedupe_key": "old"}, *candidates],
        BASE_TIME.timestamp() + 1,
    )

    assert len(passed) == 3
    assert passed[1:] == candidates
    assert len(_fetch_alerts(db_path)) == 1


def test_cooldown_accepts_zulu_and_naive_timestamps(tmp_path):
    db_path = tmp_path / "alerts.db"
    delivery.record_alert(db_path, {"dedupe_key": "zulu"}, now_iso="2027-01-01T12:00:00Z")
    delivery.record_alert(db_path, {"dedupe_key": "naive"}, now_iso="2027-01-01T12:00:00")

    passed = delivery.filter_alerts_by_db_cooldown(
        db_path,
        [{"dedupe_key": "zulu"}, {"dedupe_key": "naive"}],
        BASE_TIME.timestamp() + 60,
    )

    assert passed == []


def test_ensure_alert_issue_reuses_existing_issue_without_post():
    calls = []

    def runner(args, input_json=None):
        calls.append((args, input_json))
        assert args == ["api", ISSUES_PATH]
        return 0, json.dumps(
            [
                {"number": 8, "title": delivery.ensure_alert_issue.__defaults__[0]},
                {
                    "number": 9,
                    "title": "[Bot Alerts] 模型与运行告警",
                    "pull_request": {"url": "https://example.invalid/pr"},
                },
                {"number": 42, "title": "[Bot Alerts] 模型与运行告警"},
            ]
        )

    issue_number = delivery.ensure_alert_issue("owner/repo", runner)

    assert issue_number == 42
    assert len(calls) == 1


def test_ensure_alert_issue_creates_issue_with_expected_json():
    calls = []

    def runner(args, input_json=None):
        calls.append((args, input_json))
        if args == ["api", ISSUES_PATH]:
            return 0, "[]"
        return 0, '{"number": 73}'

    issue_number = delivery.ensure_alert_issue("owner/repo", runner)

    assert issue_number == 73
    assert calls[1][0] == [
        "api",
        "-X",
        "POST",
        "repos/owner/repo/issues",
        "--input",
        "-",
    ]
    assert json.loads(calls[1][1]) == {
        "title": "[Bot Alerts] 模型与运行告警",
        "body": "本 Issue 由控制器聚合发送运行与模型用量告警，同类型告警追加评论避免刷屏。",
        "labels": ["fleet-alerts"],
    }


@pytest.mark.parametrize("response", [(1, ""), (0, "not-json"), (0, "{}")])
def test_ensure_alert_issue_returns_none_on_query_failures(response):
    def runner(args, input_json=None):
        return response

    assert delivery.ensure_alert_issue("owner/repo", runner) is None


def test_deliver_alerts_github_sends_one_truncated_comment():
    calls = []

    def runner(args, input_json=None):
        calls.append((args, input_json))
        return 0, "{}"

    result = delivery.deliver_alerts_github(
        "owner/repo", "第一则\n第二则\n" + "x" * 7000, runner, issue_number=42
    )

    assert result == {"ok": True, "issue_number": 42, "channel": "github_issue"}
    assert len(calls) == 1
    assert calls[0][0] == [
        "api",
        "-X",
        "POST",
        "repos/owner/repo/issues/42/comments",
        "--input",
        "-",
    ]
    assert len(json.loads(calls[0][1])["body"]) == 6000


def test_deliver_alerts_github_uses_same_runner_to_find_issue():
    calls = []

    def runner(args, input_json=None):
        calls.append(args)
        if args == ["api", ISSUES_PATH]:
            return 0, '[{"number": 17, "title": "[Bot Alerts] 模型与运行告警"}]'
        return 0, "{}"

    result = delivery.deliver_alerts_github("owner/repo", "告警", runner)

    assert result["ok"] is True
    assert result["issue_number"] == 17
    assert len(calls) == 2


def test_deliver_alerts_github_handles_empty_body_and_unavailable_issue():
    assert delivery.deliver_alerts_github("owner/repo", "") == {
        "ok": False,
        "skipped": True,
    }

    def failed_query(args, input_json=None):
        return 1, "offline"

    assert delivery.deliver_alerts_github("owner/repo", "告警", failed_query) == {
        "ok": False,
        "error": "alert_issue_unavailable",
    }


@pytest.mark.parametrize("failure", ["returncode", "exception"])
def test_deliver_alerts_github_never_raises_on_comment_failure(failure):
    def runner(args, input_json=None):
        if failure == "exception":
            raise RuntimeError("gh unavailable")
        return 2, "comment failed"

    result = delivery.deliver_alerts_github("owner/repo", "告警", runner, issue_number=9)

    assert result["ok"] is False
    assert result["channel"] == "github_issue"
    assert result["error"]


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("wecom", {"msgtype": "markdown", "markdown": {"content": "告警"}}),
        ("feishu", {"msg_type": "text", "content": {"text": "告警"}}),
    ],
)
def test_build_webhook_payload(platform, expected):
    assert delivery.build_webhook_payload("告警", platform) == expected


def test_build_webhook_payload_truncates_and_rejects_unknown_platform():
    assert len(delivery.build_webhook_payload("x" * 5000)["markdown"]["content"]) == 4000
    with pytest.raises(ValueError, match="unsupported"):
        delivery.build_webhook_payload("告警", "unknown")


def test_load_webhook_secret_from_environment_and_unknown_references():
    env = {"ALERT_URL": "https://example.invalid/hook"}

    assert delivery.load_webhook_secret("env:ALERT_URL", env=env) == env["ALERT_URL"]
    assert delivery.load_webhook_secret("env:MISSING", env=env) is None
    assert delivery.load_webhook_secret("", env=env) is None
    assert delivery.load_webhook_secret("file:secret", env=env) is None


class FakeSecretManager:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.secret_ids = []

    def get_secret_value(self, SecretId):
        self.secret_ids.append(SecretId)
        if self.error:
            raise self.error
        return self.response


@pytest.mark.parametrize(
    ("secret_string", "expected"),
    [
        ("https://example.invalid/raw", "https://example.invalid/raw"),
        ('{"webhook_url": "https://example.invalid/wecom"}', "https://example.invalid/wecom"),
        ('{"url": "https://example.invalid/feishu"}', "https://example.invalid/feishu"),
        ('{"other": "value"}', '{"other": "value"}'),
    ],
)
def test_load_webhook_secret_from_secrets_manager(secret_string, expected):
    client = FakeSecretManager({"SecretString": secret_string})

    result = delivery.load_webhook_secret("secretsmanager:fleet/hook", sm_client=client)

    assert result == expected
    assert client.secret_ids == ["fleet/hook"]


def test_load_webhook_secret_returns_none_on_manager_errors():
    client = FakeSecretManager(error=RuntimeError("AWS unavailable"))

    assert delivery.load_webhook_secret("secretsmanager:fleet/hook", sm_client=client) is None


@pytest.mark.parametrize(
    ("poster_result", "expected_ok"),
    [(True, True), (False, False), ({"ok": True}, True), ({"ok": False}, False)],
)
def test_deliver_alerts_webhook_accepts_boolean_and_dict_results(poster_result, expected_ok):
    calls = []

    def poster(url, payload):
        calls.append((url, payload))
        return poster_result

    result = delivery.deliver_alerts_webhook(
        "告警", "https://example.invalid/hook", "feishu", poster
    )

    assert result == {"ok": expected_ok, "channel": "webhook"}
    assert calls == [
        (
            "https://example.invalid/hook",
            {"msg_type": "text", "content": {"text": "告警"}},
        )
    ]


def test_deliver_alerts_webhook_handles_empty_url_and_poster_exception():
    def poster(url, payload):
        raise RuntimeError("network unavailable")

    assert delivery.deliver_alerts_webhook("告警", "", poster=poster) == {
        "ok": False,
        "skipped": True,
    }
    result = delivery.deliver_alerts_webhook(
        "告警", "https://example.invalid/hook", poster=poster
    )
    assert result == {
        "ok": False,
        "channel": "webhook",
        "error": "RuntimeError",
    }


def test_process_batch_delivers_one_aggregate_to_both_channels(tmp_path):
    db_path = tmp_path / "alerts.db"
    calls = []
    webhook_calls = []

    def runner(args, input_json=None):
        calls.append((args, input_json))
        if args == ["api", ISSUES_PATH]:
            return 0, '[{"number": 21, "title": "[Bot Alerts] 模型与运行告警"}]'
        return 0, "{}"

    def poster(url, payload):
        webhook_calls.append((url, payload))
        return {"ok": True}

    alerts = [
        {"alert_type": "usage", "role": "backend", "body": "第一条"},
        {"alert_type": "runtime", "role": "backend", "body": "第二条"},
    ]
    result = delivery.process_alerts_batch(
        db_path,
        "",
        alerts,
        repo="owner/repo",
        webhook_secret_ref="env:HOOK",
        gh_runner=runner,
        poster=poster,
        env={"HOOK": "https://example.invalid/hook"},
        now_iso=BASE_ISO,
    )

    assert result["processed"] == 2
    assert result["suppressed"] == 0
    assert len(result["alert_ids"]) == 2
    assert [item["channel"] for item in result["results"]] == ["github_issue", "webhook"]
    comment_calls = [call for call in calls if call[0][-2:] == ["--input", "-"]]
    assert len(comment_calls) == 1
    assert json.loads(comment_calls[0][1])["body"] == "第一条\n\n第二条"
    assert len(webhook_calls) == 1
    for row in _fetch_alerts(db_path):
        assert row["delivery_status"] == "delivered"
        assert row["delivered_to"] == "github_issue,webhook"
        assert row["last_error"] is None


def test_process_batch_suppresses_cooldown_and_keeps_same_batch_duplicates(tmp_path):
    db_path = tmp_path / "alerts.db"
    delivery.record_alert(db_path, {"dedupe_key": "recent"}, now_iso=BASE_ISO)
    now_iso = (BASE_TIME + timedelta(seconds=60)).isoformat()
    alerts = [
        {"dedupe_key": "recent"},
        {"dedupe_key": "fresh", "body": "first"},
        {"dedupe_key": "fresh", "body": "second"},
    ]

    result = delivery.process_alerts_batch(db_path, "", alerts, now_iso=now_iso)

    assert result == {
        "processed": 2,
        "suppressed": 1,
        "alert_ids": result["alert_ids"],
        "results": [],
    }
    assert len(result["alert_ids"]) == 2
    rows = _fetch_alerts(db_path)
    assert len(rows) == 3
    assert [row["body"] for row in rows[1:]] == ["first", "second"]
    assert all(row["delivery_status"] == "failed_all" for row in rows[1:])
    assert all(row["created_at"] == now_iso for row in rows[1:])


def test_process_batch_keeps_saved_row_when_every_channel_fails(tmp_path):
    db_path = tmp_path / "alerts.db"

    def runner(args, input_json=None):
        if args == ["api", ISSUES_PATH]:
            return 0, '[{"number": 31, "title": "[Bot Alerts] 模型与运行告警"}]'
        return 1, "comment denied"

    result = delivery.process_alerts_batch(
        db_path,
        "聚合告警",
        [{"dedupe_key": "failure", "body": "必须保留"}],
        repo="owner/repo",
        webhook_secret_ref="env:HOOK",
        gh_runner=runner,
        poster=lambda url, payload: False,
        env={"HOOK": "https://example.invalid/hook"},
        now_iso=BASE_ISO,
    )

    assert result["processed"] == 1
    assert [item["ok"] for item in result["results"]] == [False, False]
    rows = _fetch_alerts(db_path)
    assert len(rows) == 1
    assert rows[0]["body"] == "必须保留"
    assert rows[0]["delivery_status"] == "failed_all"
    assert rows[0]["delivered_to"] is None
    assert "comment denied" in rows[0]["last_error"]


def test_process_batch_does_not_deliver_alerts_that_fail_to_save(tmp_path):
    db_path = tmp_path / "alerts.db"
    calls = []

    def runner(args, input_json=None):
        calls.append((args, input_json))
        return 0, "{}"

    alert = {"alert_type": None, "dedupe_key": "broken", "body": "无法落库"}
    for _ in range(3):
        result = delivery.process_alerts_batch(
            db_path,
            "",
            [alert],
            repo="owner/repo",
            gh_runner=runner,
            now_iso=BASE_ISO,
        )

        assert result["processed"] == 0
        assert result["suppressed"] == 0
        assert result["alert_ids"] == []
        assert result["results"] == [
            {
                "ok": False,
                "channel": "persistence",
                "error": "alert_record_failed",
            }
        ]
    assert calls == []
    assert _fetch_alerts(db_path) == []


def test_process_batch_redacts_webhook_url_from_results_and_last_error(tmp_path):
    db_path = tmp_path / "alerts.db"
    secret_url = "https://example.invalid/hook?key=SECRET123"

    def poster(url, payload):
        raise ValueError(f"unknown url type: '{url}'")

    result = delivery.process_alerts_batch(
        db_path,
        "",
        [{"body": "密钥脱敏"}],
        webhook_secret_ref="env:HOOK",
        poster=poster,
        env={"HOOK": secret_url},
        now_iso=BASE_ISO,
    )

    assert result["processed"] == 1
    assert result["results"] == [
        {"ok": False, "channel": "webhook", "error": "ValueError"}
    ]
    assert secret_url not in json.dumps(result, ensure_ascii=False)
    row = _fetch_alerts(db_path)[0]
    assert row["delivery_status"] == "failed_all"
    assert row["last_error"] == "ValueError"
    assert secret_url not in row["last_error"]
    assert "SECRET123" not in row["last_error"]


def test_process_batch_reports_webhook_secret_loading_failure(tmp_path):
    db_path = tmp_path / "alerts.db"

    result = delivery.process_alerts_batch(
        db_path,
        "",
        [{"body": "缺少密钥"}],
        webhook_secret_ref="env:MISSING",
        env={},
        now_iso=BASE_ISO,
    )

    assert result["results"] == [
        {
            "ok": False,
            "channel": "webhook",
            "error": "webhook_secret_unavailable",
        }
    ]
    row = _fetch_alerts(db_path)[0]
    assert row["delivery_status"] == "failed_all"
    assert row["last_error"] == "webhook_secret_unavailable"


def test_process_batch_empty_input_and_unexpected_error(tmp_path, monkeypatch):
    assert delivery.process_alerts_batch(tmp_path / "alerts.db", "", []) == {
        "processed": 0,
        "alert_ids": [],
        "results": [],
    }

    def broken_schema(db_path):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(delivery, "ensure_alerts_schema", broken_schema)
    result = delivery.process_alerts_batch(tmp_path / "alerts.db", "", [{"body": "告警"}])
    assert result["processed"] == 0
    assert result["alert_ids"] == []
    assert result["results"] == []
    assert result["error"] == "database unavailable"


@pytest.mark.parametrize(
    ("expiration_iso", "offset_days", "alert_type", "severity"),
    [
        ("2027-01-22T12:00:00Z", -1, "pat_expired", "critical"),
        ("2027-01-29T12:00:00Z", 6, "pat_expiring", "warning"),
        ("2027-01-24T00:00:00Z", 0.5, "pat_expiring", "critical"),
    ],
)
def test_pat_expiry_alerts_thresholds(expiration_iso, offset_days, alert_type, severity):
    now = datetime(2027, 1, 23, 12, tzinfo=UTC).timestamp()

    alerts = delivery.pat_expiry_alerts(expiration_iso, now_ts=now)

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert["alert_type"] == alert_type
    assert alert["severity"] == severity
    assert alert["dedupe_key"].startswith(f"pat_expiry:{severity}:")
    assert alert["title"]
    assert f"{offset_days:.1f}" in alert["body"]
    assert expiration_iso[:10] in alert["body"]
    assert alert["metrics"] == {
        "days_left": round(offset_days, 2),
        "expires_at": expiration_iso,
    }


def test_pat_expiry_alerts_ignores_far_future_empty_and_invalid_values():
    now = datetime(2027, 1, 23, 12, tzinfo=UTC).timestamp()

    assert delivery.pat_expiry_alerts("2027-02-22T12:00:00Z", now_ts=now) == []
    assert delivery.pat_expiry_alerts(None, now_ts=now) == []
    assert delivery.pat_expiry_alerts("not-a-date", now_ts=now) == []


def test_pat_expiry_alerts_supports_date_only_and_separates_severity_keys():
    warning_now = datetime(2027, 1, 23, 12, tzinfo=UTC).timestamp()
    critical_now = datetime(2027, 1, 29, 12, tzinfo=UTC).timestamp()

    warning = delivery.pat_expiry_alerts("2027-01-30", now_ts=warning_now)[0]
    critical = delivery.pat_expiry_alerts("2027-01-30", now_ts=critical_now)[0]

    assert warning["severity"] == "warning"
    assert critical["severity"] == "critical"
    assert warning["dedupe_key"] == "pat_expiry:warning:2027-01-30"
    assert critical["dedupe_key"] == "pat_expiry:critical:2027-01-30"
    assert warning["dedupe_key"] != critical["dedupe_key"]
