"""命令行入口。

--json 是全局选项，必须写在子命令之前，例如：agentscompare --json paths
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, NoReturn

import typer
import typer.main

from agentscompare import __version__, paths, run_service, store
from agentscompare.errors import AgentsCompareError
from agentscompare.metering import collect_run_usage
from agentscompare.output import emit_error, emit_ok
from agentscompare.pricebook import load_price_book
from agentscompare.projects import register_project
from agentscompare.redaction import redact_text, redact_value
from agentscompare.specs import check_spec
from agentscompare.tasks import (
    approve_task,
    create_requirement,
    get_task,
    list_task_versions,
    task_spec_hash,
)

app = typer.Typer(
    name="agentscompare",
    help="AgentsCompare：Coding Agent 评测与协同平台（阶段 A 开发中）。",
    add_completion=False,
)
project_app = typer.Typer(help="管理被评测项目。")
app.add_typer(project_app, name="project")
requirement_app = typer.Typer(help="管理 Requirement 规格。")
app.add_typer(requirement_app, name="requirement")
task_app = typer.Typer(help="校验、查询和批准 Task。")
app.add_typer(task_app, name="task")
pricebook_app = typer.Typer(help="校验版本化价目表。")
app.add_typer(pricebook_app, name="pricebook")
usage_app = typer.Typer(help="采集 Run 级用量并生成成本记录。")
app.add_typer(usage_app, name="usage")
run_app = typer.Typer(help="启动、观察、取消和回收 Run。")
app.add_typer(run_app, name="run")


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", help="显示版本号并退出。"),
    json_output: bool = typer.Option(
        False, "--json", help="以 JSON 输出，成功和失败都输出一个对象。"
    ),
) -> None:
    ctx.obj = {"json": json_output}
    if version:
        if json_output:
            emit_ok({"name": "agentscompare", "version": __version__})
        else:
            typer.echo(f"agentscompare {__version__}")
        raise typer.Exit(0)
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


def _emit_data(ctx: typer.Context, data: dict) -> None:
    if ctx.obj["json"]:
        emit_ok(data)
    else:
        for key, value in redact_value(data).items():
            typer.echo(f"{key}: {value}")


@app.command("paths")
def show_paths(ctx: typer.Context) -> None:
    """显示解析后的工作区、运行时目录和沙箱根目录。"""
    data = {
        "workspace": str(paths.workspace_root()),
        "runtime": str(paths.runtime_root()),
        "sandbox_root": str(paths.sandbox_root()),
    }
    _emit_data(ctx, data)


@project_app.command("add")
def add_project(ctx: typer.Context, path: Path) -> None:
    """登记 projects/ 下的独立 Git 仓库。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        record = register_project(conn, path)
    finally:
        conn.close()

    _emit_data(ctx, asdict(record))


@requirement_app.command("create")
def requirement_create(ctx: typer.Context, spec_path: Path) -> None:
    """校验并导入 Requirement 及其 Task，按内容哈希分配版本。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        result = create_requirement(conn, spec_path)
    finally:
        conn.close()

    _emit_data(ctx, asdict(result))


@task_app.command("validate")
def task_validate(ctx: typer.Context, spec_path: Path) -> None:
    """只校验规格文件，不访问数据库。"""
    spec = check_spec(spec_path)
    data = {
        "spec_path": str(spec.path),
        "requirement_id": spec.requirement["id"],
        "requirement_hash": spec.requirement_hash,
        "tasks": [
            {"id": task["id"], "spec_hash": spec.task_hashes[task["id"]]}
            for task in spec.tasks
        ],
        "order": spec.order,
    }
    _emit_data(ctx, data)


@pricebook_app.command("validate")
def pricebook_validate(ctx: typer.Context, path: Path) -> None:
    """只校验价目表文件，不访问数据库。"""
    book = load_price_book(path)
    _emit_data(
        ctx,
        {
            "path": str(book.path),
            "version": book.version,
            "effective_from": book.effective_from,
            "currency": book.currency,
            "source": book.source,
            "sha256": book.sha256,
            "item_count": len(book.items),
        },
    )


@usage_app.command("collect")
def usage_collect(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Option("--run", help="已结束的 Run ID。")],
    price_book: Annotated[
        Path | None, typer.Option("--price-book", help="价目表 YAML 文件。")
    ] = None,
) -> None:
    """采集 Run 的原生用量，归档证据并按价目表计算标价成本。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        result = collect_run_usage(conn, run_id, price_book_path=price_book)
    finally:
        conn.close()

    _emit_data(ctx, result.to_dict())


def _open_run_connection() -> sqlite3.Connection:
    conn = store.connect(store.default_db_path())
    store.migrate(conn)
    return conn


def _fake_scenario_option(value: str | None) -> str | dict | None:
    if value is None:
        return None
    path = Path(value).expanduser()
    if path.suffix != ".json" or not path.is_file():
        return value
    try:
        scenario = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AgentsCompareError(
            "run_fake_scenario_invalid",
            f"无法读取 Fake 场景：{path}",
            {"path": str(path), "error": str(exc)},
        ) from exc
    if not isinstance(scenario, dict):
        raise AgentsCompareError(
            "run_fake_scenario_invalid", "Fake 场景文件必须包含 JSON object"
        )
    return scenario


def _start_detached_worker(run_id: str) -> int:
    log_path = paths.runtime_root() / "runs" / run_id / "worker.log"
    descriptor = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        process = subprocess.Popen(
            [sys.executable, "-m", "agentscompare.run_worker", run_id],
            stdin=subprocess.DEVNULL,
            stdout=descriptor,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=os.environ.copy(),
        )
    finally:
        os.close(descriptor)
    return process.pid


@run_app.command("start")
def run_start(
    ctx: typer.Context,
    task_id: str,
    agent: Annotated[str, typer.Option("--agent", help="执行 Agent：fake 或 kimi。")],
    task_version: Annotated[
        int | None, typer.Option("--task-version", min=1, help="指定 Task 版本。")
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="固定模型名称。")] = None,
    fake_scenario: Annotated[
        str | None, typer.Option("--fake-scenario", help="内置场景名称或 JSON 文件路径。")
    ] = None,
    timeout_seconds: Annotated[
        float | None, typer.Option("--timeout", help="Agent 执行超时秒数。")
    ] = None,
    price_book: Annotated[
        Path | None, typer.Option("--price-book", help="价目表 YAML 文件。")
    ] = None,
    kimi_profile_root: Annotated[
        Path | None, typer.Option("--kimi-profile", help="Kimi 受控 profile 目录。")
    ] = None,
    detach: Annotated[
        bool, typer.Option("--detach", help="在独立 worker 进程中执行并立即返回。")
    ] = False,
) -> None:
    """创建并执行 Task Run。"""
    options = run_service.StartOptions(
        agent=agent,
        model=model,
        fake_scenario=_fake_scenario_option(fake_scenario),
        timeout_seconds=timeout_seconds,
        price_book=price_book,
        kimi_profile_root=kimi_profile_root,
    )
    conn = _open_run_connection()
    try:
        run = run_service.prepare_start(conn, task_id, options, task_version=task_version)
        if detach:
            data = {
                "run_id": run.id,
                "status": "created",
                "detached": True,
                "worker_pid": _start_detached_worker(run.id),
            }
        else:
            data = run_service.execute_and_finalize(conn, run.id)
    finally:
        conn.close()

    _emit_data(ctx, data)


def _print_new_events(conn: sqlite3.Connection, run_id: str, last_sequence: int) -> int:
    rows = conn.execute(
        """
        SELECT sequence, event_type, payload FROM event
        WHERE run_id = ? AND sequence > ? ORDER BY sequence
        """,
        (run_id, last_sequence),
    ).fetchall()
    for row in rows:
        summary = json.dumps(
            json.loads(row["payload"]), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        typer.echo(redact_text(f"#{row['sequence']} {row['event_type']} {summary}"))
    return rows[-1]["sequence"] if rows else last_sequence


def _wait_with_events(run_id: str, timeout: float) -> dict:
    if timeout < 0:
        raise AgentsCompareError(
            "run_watch_options_invalid", "timeout 不能为负数，poll 必须大于零"
        )
    deadline = time.monotonic() + timeout
    last_sequence = 0
    while True:
        conn = _open_run_connection()
        try:
            snapshot = run_service.watch_snapshot(conn, run_id)
            last_sequence = _print_new_events(conn, run_id, last_sequence)
        finally:
            conn.close()
        if snapshot["finalized"]:
            return snapshot
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            code = (
                "run_cancel_timeout"
                if snapshot["cancel_requested_at"] is not None
                else "run_watch_timeout"
            )
            raise AgentsCompareError(
                code,
                f"等待 Run {run_id} 收尾超时",
                {"run_id": run_id, "timeout": timeout},
            )
        time.sleep(min(0.1, remaining))


@run_app.command("watch")
def run_watch(
    ctx: typer.Context,
    run_id: str,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="只输出当前快照，不等待收尾。")
    ] = False,
    timeout: Annotated[
        float, typer.Option("--timeout", help="等待收尾的超时秒数。")
    ] = 600,
) -> None:
    """观察 Run 状态，文本模式下持续打印新标准事件。"""
    text_events = not ctx.obj["json"]
    if no_wait:
        conn = _open_run_connection()
        try:
            data = run_service.watch_snapshot(conn, run_id)
            if text_events:
                _print_new_events(conn, run_id, 0)
        finally:
            conn.close()
    elif text_events:
        data = _wait_with_events(run_id, timeout)
    else:
        data = run_service.wait_finalized(_open_run_connection, run_id, timeout=timeout)

    _emit_data(ctx, data)


@run_app.command("cancel")
def run_cancel(
    ctx: typer.Context,
    run_id: str,
    reason: Annotated[
        str, typer.Option("--reason", help="取消原因。")
    ] = "user_cancel",
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="只请求取消，不等待收尾。")
    ] = False,
    timeout: Annotated[
        float, typer.Option("--timeout", help="等待收尾的超时秒数。")
    ] = 60,
) -> None:
    """请求取消活动 Run，并等待沙箱清理和证据归档。"""
    conn = _open_run_connection()
    try:
        data = run_service.request_run_cancel(conn, run_id, reason)
    finally:
        conn.close()

    if not no_wait:
        if not data["finalized"]:
            snapshot = run_service.wait_finalized(
                _open_run_connection, run_id, timeout=timeout
            )
            conn = _open_run_connection()
            try:
                finalized = run_service.finalize_run(conn, run_id)
            finally:
                conn.close()
            data.update(
                status=snapshot["status"],
                finalized=True,
                sandbox_removed=finalized["sandbox_removed"],
            )
        data["waited"] = True

    _emit_data(ctx, data)


@run_app.command("collect")
def run_collect(
    ctx: typer.Context,
    run_id: str,
    price_book: Annotated[
        Path | None, typer.Option("--price-book", help="价目表 YAML 文件。")
    ] = None,
) -> None:
    """回收候选产物、用量、成本和完整追溯信息。"""
    conn = _open_run_connection()
    try:
        data = run_service.collect(conn, run_id, price_book=price_book)
    finally:
        conn.close()

    _emit_data(ctx, data)


@task_app.command("approve")
def task_approve(
    ctx: typer.Context,
    task_id: str,
    version: int | None = typer.Option(None, "--version", min=1),
) -> None:
    """人工批准最新或指定的 draft Task 版本，使其进入 ready。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        previous = get_task(conn, task_id, version)
        record = approve_task(conn, task_id, version)
    finally:
        conn.close()

    _emit_data(
        ctx,
        {
            "id": record.id,
            "version": record.version,
            "status": record.status,
            "previous_status": previous.status,
        },
    )


@task_app.command("show")
def task_show(
    ctx: typer.Context,
    task_id: str,
    version: int | None = typer.Option(None, "--version", min=1),
) -> None:
    """显示 Task 的指定版本或最新版本及全部历史版本号。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        record = get_task(conn, task_id, version)
        data = asdict(record)
        data["versions"] = list_task_versions(conn, task_id)
        data["spec_hash"] = task_spec_hash(record)
    finally:
        conn.close()

    _emit_data(ctx, data)


def _fail(
    json_mode: bool,
    code: str,
    message: str,
    exit_code: int,
    details: dict | None = None,
) -> NoReturn:
    if json_mode:
        emit_error(code, message, details)
    else:
        print(f"错误 [{code}]: {redact_text(message)}", file=sys.stderr)
        redacted_details = redact_value(details or {})
        for issue in redacted_details.get("issues", []):
            print(f"  - {issue['path']}: {issue['message']}", file=sys.stderr)
    sys.exit(exit_code)


def _is_click_error(exc: BaseException) -> bool:
    """识别 click 的 ClickException（参数错误、未知命令等）。

    Typer 0.29 起把 click 内置为 typer._click，不再对外暴露，因此按类名判断，
    不 import 私有模块，也不额外依赖独立的 click 包。
    """
    return any(cls.__name__ == "ClickException" for cls in type(exc).__mro__)


def main() -> None:
    argv = sys.argv[1:]
    json_mode = "--json" in argv
    command = typer.main.get_command(app)
    try:
        # standalone_mode=False 让业务错误和 Exit 返回到这里统一处理，而不是由 click 直接退出。
        code = command.main(args=argv, prog_name="agentscompare", standalone_mode=False)
    except AgentsCompareError as exc:
        _fail(json_mode, exc.code, exc.message, 1, exc.details)
    except typer.Abort:
        _fail(json_mode, "aborted", "操作已取消", 1)
    except Exception as exc:  # noqa: BLE001 - 下面统一转换，未知错误不吞掉
        if _is_click_error(exc):
            if json_mode:
                _fail(json_mode, "usage_error", exc.format_message(), exc.exit_code)
            buf = io.StringIO()
            exc.show(file=buf)
            sys.stderr.write(redact_text(buf.getvalue()))
            sys.exit(exc.exit_code)
        if not json_mode:
            raise
        _fail(json_mode, "internal_error", f"{type(exc).__name__}: {exc}", 1)
    sys.exit(code if isinstance(code, int) else 0)
