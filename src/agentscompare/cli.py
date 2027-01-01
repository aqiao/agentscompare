"""命令行入口。

--json 是全局选项，必须写在子命令之前，例如：agentscompare --json paths
"""

from __future__ import annotations

import io
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, NoReturn

import typer
import typer.main

from agentscompare import __version__, paths, store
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
