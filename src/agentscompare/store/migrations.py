"""版本化迁移。

迁移脚本位于 store/sql/，文件名为 NNNN_<name>.sql，版本号从 1 开始连续递增。
每个版本在一个立即事务中执行，并在 schema_version 表中登记。
已应用的版本不会重复执行，因此重复调用 migrate() 是幂等的。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources

from agentscompare.errors import AgentsCompareError
from agentscompare.store.db import transaction

_FILE_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_SCHEMA_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def load_migrations() -> list[Migration]:
    found: list[Migration] = []
    sql_dir = resources.files("agentscompare.store").joinpath("sql")
    for entry in sql_dir.iterdir():
        match = _FILE_NAME.match(entry.name)
        if match:
            found.append(
                Migration(int(match.group(1)), match.group(2), entry.read_text(encoding="utf-8"))
            )
    found.sort(key=lambda m: m.version)
    versions = [m.version for m in found]
    if versions != list(range(1, len(versions) + 1)):
        raise AgentsCompareError(
            "migration_gap", f"迁移版本号必须从 1 开始连续递增，当前为 {versions}"
        )
    return found


def split_statements(script: str) -> list[str]:
    """把脚本拆成单条语句。

    不用 executescript()：它会在执行前隐式提交当前事务，破坏原子性。
    """
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise AgentsCompareError("migration_incomplete", f"迁移脚本末尾有未结束的语句：{buffer}")
    return statements


def applied_versions(conn: sqlite3.Connection) -> dict[int, str]:
    conn.execute(_SCHEMA_VERSION_TABLE)
    rows = conn.execute("SELECT version, name FROM schema_version ORDER BY version").fetchall()
    return {row["version"]: row["name"] for row in rows}


def current_version(conn: sqlite3.Connection) -> int:
    applied = applied_versions(conn)
    return max(applied, default=0)


def migrate(conn: sqlite3.Connection) -> list[int]:
    """执行所有未应用的迁移，返回本次新应用的版本号。"""
    migrations = load_migrations()
    known = {m.version for m in migrations}
    applied = applied_versions(conn)

    unknown = set(applied) - known
    if unknown:
        raise AgentsCompareError(
            "schema_too_new",
            f"数据库包含当前代码不认识的迁移版本 {sorted(unknown)}，请升级程序",
        )

    pending = [m for m in migrations if m.version not in applied]
    if applied and pending and pending[0].version < max(applied):
        raise AgentsCompareError("migration_gap", "已应用的迁移之后出现了更低的版本号")

    for migration in pending:
        with transaction(conn):
            for statement in split_statements(migration.sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
                (
                    migration.version,
                    migration.name,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                ),
            )
    return [m.version for m in pending]
