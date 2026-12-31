"""命令行入口。

--json 是全局选项，必须写在子命令之前，例如：agentscompare --json paths
"""

from __future__ import annotations

import sys
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn

import typer
import typer.main

from agentscompare import __version__, paths, store
from agentscompare.errors import AgentsCompareError
from agentscompare.output import emit_error, emit_ok
from agentscompare.projects import register_project

app = typer.Typer(
    name="agentscompare",
    help="AgentsCompare：Coding Agent 评测与协同平台（阶段 A 开发中）。",
    add_completion=False,
)
project_app = typer.Typer(help="管理被评测项目。")
app.add_typer(project_app, name="project")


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


@app.command("paths")
def show_paths(ctx: typer.Context) -> None:
    """显示解析后的工作区、运行时目录和沙箱根目录。"""
    data = {
        "workspace": str(paths.workspace_root()),
        "runtime": str(paths.runtime_root()),
        "sandbox_root": str(paths.sandbox_root()),
    }
    if ctx.obj["json"]:
        emit_ok(data)
    else:
        for key, value in data.items():
            typer.echo(f"{key}: {value}")


@project_app.command("add")
def add_project(ctx: typer.Context, path: Path) -> None:
    """登记 projects/ 下的独立 Git 仓库。"""
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        record = register_project(conn, path)
    finally:
        conn.close()

    data = asdict(record)
    if ctx.obj["json"]:
        emit_ok(data)
    else:
        for key, value in data.items():
            typer.echo(f"{key}: {value}")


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
        print(f"错误 [{code}]: {message}", file=sys.stderr)
        for issue in (details or {}).get("issues", []):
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
            exc.show()
            sys.exit(exc.exit_code)
        if not json_mode:
            raise
        _fail(json_mode, "internal_error", f"{type(exc).__name__}: {exc}", 1)
    sys.exit(code if isinstance(code, int) else 0)
