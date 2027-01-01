"""独立 Run worker 入口。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from agentscompare import store
from agentscompare.run_service import execute_and_finalize


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agentscompare.run_worker")
    parser.add_argument("run_id")
    args = parser.parse_args(argv)
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        execute_and_finalize(conn, args.run_id)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
