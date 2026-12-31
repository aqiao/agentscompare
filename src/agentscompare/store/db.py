"""SQLite 连接和事务封装。

连接使用 WAL 模式：读取者不会被写入者阻塞，读到的总是最近一次已提交的状态。
连接处于自动提交模式，事务由 transaction() 显式开始和结束。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from agentscompare import paths
from agentscompare.errors import AgentsCompareError

DB_FILENAME = "state.db"
BUSY_TIMEOUT_SECONDS = 30.0


def default_db_path() -> Path:
    return paths.runtime_root() / DB_FILENAME


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        conn.close()
        raise AgentsCompareError(
            "sqlite_wal_unavailable",
            f"无法启用 WAL 模式（当前为 {mode}），请检查数据库所在的文件系统：{path}",
        )
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def transaction(
    conn: sqlite3.Connection, *, before_rollback: Callable[[], None] | None = None
) -> Iterator[sqlite3.Connection]:
    """开始一个立即获取写锁的事务：正常结束时提交，异常时回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                if before_rollback is not None:
                    before_rollback()
            finally:
                conn.execute("ROLLBACK")
        raise
