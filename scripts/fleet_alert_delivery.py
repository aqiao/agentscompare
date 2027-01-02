import json
import os
import sqlite3
import subprocess
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path


def _parse_iso_timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _alert_summary(alert: dict) -> str:
    alert_type = alert.get("alert_type", "general_alert")
    severity = alert.get("severity", "warning")
    return str(alert.get("body") or alert.get("title") or f"{alert_type} [{severity}]")


def _alert_dedupe_key(alert: dict) -> str:
    return str(
        alert.get("dedupe_key")
        or f"{alert.get('alert_type', 'general_alert')}:{alert.get('role')}"
    )


def ensure_alerts_schema(db_path: Path) -> None:
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(db_path)
        try:
            with connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        alert_type TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        role TEXT,
                        issue_number INTEGER,
                        task_id TEXT,
                        dedupe_key TEXT,
                        title TEXT,
                        body TEXT,
                        metrics_json TEXT,
                        delivery_status TEXT NOT NULL DEFAULT 'pending',
                        delivered_to TEXT,
                        last_error TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_alerts_dedupe_created
                    ON alerts(dedupe_key, created_at)
                    """
                )
        finally:
            connection.close()
    except Exception:
        return None


def record_alert(db_path: Path, alert: dict, now_iso: str | None = None) -> int:
    try:
        ensure_alerts_schema(db_path)
        alert_type = alert.get("alert_type", "general_alert")
        severity = alert.get("severity", "warning")
        created_at = now_iso or datetime.now(UTC).isoformat()
        connection = sqlite3.connect(db_path)
        try:
            with connection:
                cursor = connection.execute(
                    """
                    INSERT INTO alerts (
                        alert_type, severity, role, issue_number, task_id, dedupe_key,
                        title, body, metrics_json, delivery_status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        alert_type,
                        severity,
                        alert.get("role"),
                        alert.get("issue_number"),
                        alert.get("task_id"),
                        _alert_dedupe_key(alert),
                        alert.get("title"),
                        _alert_summary(alert),
                        json.dumps(
                            alert.get("metrics", {}), ensure_ascii=False, default=str
                        ),
                        created_at,
                    ),
                )
                return int(cursor.lastrowid)
        finally:
            connection.close()
    except Exception:
        return 0


def filter_alerts_by_db_cooldown(
    db_path: Path,
    alerts: list[dict],
    now_ts: float,
    cooldown_seconds: float = 1800.0,
) -> list[dict]:
    try:
        ensure_alerts_schema(db_path)
        connection = sqlite3.connect(db_path)
        try:
            with connection:
                latest_by_key = {}
                for alert in alerts:
                    key = _alert_dedupe_key(alert)
                    if key in latest_by_key:
                        continue
                    row = connection.execute(
                        """
                        SELECT created_at FROM alerts
                        WHERE dedupe_key = ? AND delivery_status != 'failed_all'
                        ORDER BY created_at DESC, id DESC LIMIT 1
                        """,
                        (key,),
                    ).fetchone()
                    latest_by_key[key] = row[0] if row else None
        finally:
            connection.close()
    except Exception:
        return list(alerts)

    passed = []
    for alert in alerts:
        created_at = latest_by_key.get(_alert_dedupe_key(alert))
        if created_at is None:
            passed.append(alert)
            continue
        try:
            age = now_ts - _parse_iso_timestamp(created_at)
        except (TypeError, ValueError):
            passed.append(alert)
            continue
        if age < 0 or age >= cooldown_seconds:
            passed.append(alert)
    return passed


def _default_gh_runner(args: list[str], input_json: str | None = None) -> tuple[int, str]:
    completed = subprocess.run(
        ["gh", *args],
        input=input_json,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return completed.returncode, completed.stdout


def ensure_alert_issue(
    repo: str,
    gh_runner=None,
    title: str = "[Bot Alerts] 模型与运行告警",
) -> int | None:
    try:
        runner = _default_gh_runner if gh_runner is None else gh_runner
        returncode, stdout = runner(
            ["api", f"repos/{repo}/issues?state=open&labels=fleet-alerts&per_page=30"]
        )
        if returncode != 0:
            return None
        issues = json.loads(stdout)
        if not isinstance(issues, list):
            return None
        for item in issues:
            if item.get("title") == title and "pull_request" not in item:
                return int(item["number"])

        payload = {
            "title": title,
            "body": "本 Issue 由控制器聚合发送运行与模型用量告警，同类型告警追加评论避免刷屏。",
            "labels": ["fleet-alerts"],
        }
        returncode, stdout = runner(
            ["api", "-X", "POST", f"repos/{repo}/issues", "--input", "-"],
            input_json=json.dumps(payload, ensure_ascii=False),
        )
        if returncode != 0:
            return None
        return int(json.loads(stdout)["number"])
    except Exception:
        return None


def deliver_alerts_github(
    repo: str,
    markdown_body: str,
    gh_runner=None,
    issue_number: int | None = None,
) -> dict:
    if not markdown_body:
        return {"ok": False, "skipped": True}
    try:
        if issue_number is None:
            issue_number = ensure_alert_issue(repo, gh_runner)
        if issue_number is None:
            return {"ok": False, "error": "alert_issue_unavailable"}
        body = markdown_body[:6000]
        runner = _default_gh_runner if gh_runner is None else gh_runner
        returncode, stdout = runner(
            [
                "api",
                "-X",
                "POST",
                f"repos/{repo}/issues/{issue_number}/comments",
                "--input",
                "-",
            ],
            input_json=json.dumps({"body": body}, ensure_ascii=False),
        )
        if returncode == 0:
            return {"ok": True, "issue_number": issue_number, "channel": "github_issue"}
        return {
            "ok": False,
            "channel": "github_issue",
            "error": (stdout or f"gh exited with {returncode}")[:500],
        }
    except Exception as exc:
        return {"ok": False, "channel": "github_issue", "error": str(exc)[:200]}


def build_webhook_payload(text: str, platform: str = "wecom") -> dict:
    if platform == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": text[:4000]}}
    if platform == "feishu":
        return {"msg_type": "text", "content": {"text": text[:4000]}}
    raise ValueError(f"unsupported webhook platform: {platform}")


def load_webhook_secret(secret_ref: str, sm_client=None, env: dict | None = None) -> str | None:
    if not secret_ref:
        return None
    try:
        if secret_ref.startswith("env:"):
            environment = os.environ if env is None else env
            return environment.get(secret_ref[4:])
        if not secret_ref.startswith("secretsmanager:"):
            return None
        secret_id = secret_ref[len("secretsmanager:") :]
        if sm_client is None:
            import boto3

            sm_client = boto3.client("secretsmanager")
        response = sm_client.get_secret_value(SecretId=secret_id)
        secret_string = response.get("SecretString")
        if not isinstance(secret_string, str):
            return None
        try:
            parsed = json.loads(secret_string)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("webhook_url", "url"):
                if key in parsed:
                    return parsed[key]
        return secret_string
    except Exception:
        return None


def _default_poster(webhook_url: str, payload: dict) -> bool:
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return 200 <= response.getcode() < 300


def deliver_alerts_webhook(
    text: str,
    webhook_url: str,
    platform: str = "wecom",
    poster=None,
) -> dict:
    if not webhook_url:
        return {"ok": False, "skipped": True}
    try:
        payload = build_webhook_payload(text, platform)
        send = _default_poster if poster is None else poster
        response = send(webhook_url, payload)
        ok = bool(response.get("ok")) if isinstance(response, dict) else bool(response)
        return {"ok": ok, "channel": "webhook"}
    except Exception as exc:
        return {
            "ok": False,
            "channel": "webhook",
            "error": type(exc).__name__,
        }


def _update_delivery_results(db_path: Path, alert_ids: list[int], results: list[dict]) -> None:
    succeeded = [result for result in results if result.get("ok")]
    if succeeded:
        status = "delivered"
        delivered_to = ",".join(
            str(result.get("channel")) for result in succeeded if result.get("channel")
        )
        last_error = None
    else:
        status = "failed_all"
        delivered_to = None
        errors = [str(result["error"]) for result in results if result.get("error")]
        last_error = "; ".join(errors)[:1000] if errors else "no_successful_delivery_target"

    connection = sqlite3.connect(db_path)
    try:
        with connection:
            connection.executemany(
                """
                UPDATE alerts
                SET delivery_status = ?, delivered_to = ?, last_error = ?
                WHERE id = ?
                """,
                [(status, delivered_to, last_error, alert_id) for alert_id in alert_ids],
            )
    finally:
        connection.close()


def process_alerts_batch(
    db_path: Path,
    markdown_body: str,
    alerts: list[dict],
    repo: str | None = None,
    webhook_secret_ref: str = "",
    webhook_platform: str = "wecom",
    gh_runner=None,
    poster=None,
    sm_client=None,
    env: dict | None = None,
    now_iso: str | None = None,
) -> dict:
    if not alerts:
        return {"processed": 0, "alert_ids": [], "results": []}
    try:
        ensure_alerts_schema(db_path)
        now_ts = _parse_iso_timestamp(now_iso) if now_iso else time.time()
        to_send = filter_alerts_by_db_cooldown(db_path, alerts, now_ts)
        saved_ids = []
        saved_alerts = []
        sent_results = []
        for alert in to_send:
            alert_id = record_alert(db_path, alert, now_iso=now_iso)
            if alert_id > 0:
                saved_ids.append(alert_id)
                saved_alerts.append(alert)
            else:
                sent_results.append(
                    {
                        "ok": False,
                        "channel": "persistence",
                        "error": "alert_record_failed",
                    }
                )

        if saved_alerts:
            text = markdown_body or "\n\n".join(
                _alert_summary(alert) for alert in saved_alerts
            )
            text = text[:5000]
            if repo:
                sent_results.append(deliver_alerts_github(repo, text, gh_runner))
            if webhook_secret_ref:
                webhook_url = load_webhook_secret(
                    webhook_secret_ref, sm_client=sm_client, env=env
                )
                if webhook_url:
                    sent_results.append(
                        deliver_alerts_webhook(
                            text,
                            webhook_url,
                            platform=webhook_platform,
                            poster=poster,
                        )
                    )
                else:
                    sent_results.append(
                        {
                            "ok": False,
                            "channel": "webhook",
                            "error": "webhook_secret_unavailable",
                        }
                    )
        if saved_ids:
            _update_delivery_results(db_path, saved_ids, sent_results)
        return {
            "processed": len(saved_ids),
            "suppressed": len(alerts) - len(to_send),
            "alert_ids": saved_ids,
            "results": sent_results,
        }
    except Exception as exc:
        return {
            "processed": 0,
            "error": str(exc)[:300],
            "alert_ids": [],
            "results": [],
        }


def pat_expiry_alerts(
    expiration_iso: str | None,
    now_ts: float | None = None,
    warn_days: tuple[int, ...] = (7, 1),
) -> list[dict]:
    if not expiration_iso:
        return []
    try:
        expiration = datetime.fromisoformat(expiration_iso.replace("Z", "+00:00"))
        if expiration.tzinfo is None:
            expiration = expiration.replace(tzinfo=UTC)
        current_ts = time.time() if now_ts is None else now_ts
        days_left = (expiration.timestamp() - current_ts) / 86400.0
        expiry_date = expiration.date().isoformat()
        metrics = {"days_left": round(days_left, 2), "expires_at": expiration_iso}

        if days_left < 0:
            return [
                {
                    "alert_type": "pat_expired",
                    "severity": "critical",
                    "dedupe_key": f"pat_expiry:critical:{expiry_date}",
                    "title": "PAT 已过期",
                    "body": (
                        f"PAT 已于 {expiry_date} 过期（剩余 {days_left:.1f} 天），"
                        "需要立即更新。"
                    ),
                    "metrics": metrics,
                }
            ]
        if not warn_days or days_left > max(warn_days):
            return []
        severity = "critical" if days_left <= 1 else "warning"
        return [
            {
                "alert_type": "pat_expiring",
                "severity": severity,
                "dedupe_key": f"pat_expiry:{severity}:{expiry_date}",
                "title": "PAT 即将到期",
                "body": (
                    f"PAT 剩余约 {days_left:.1f} 天到期，到期日期：{expiry_date}，"
                    "请及时更新。"
                ),
                "metrics": metrics,
            }
        ]
    except (TypeError, ValueError, OverflowError):
        return []
