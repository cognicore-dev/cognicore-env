"""Shared SQLite connection helpers for CogniCore."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Union


def connect_sqlite(path: Union[str, Path], timeout: float = 30.0) -> sqlite3.Connection:
    """Open a SQLite connection with contention-friendly defaults.

    For file-backed databases we enable WAL and a matching busy timeout so
    readers and writers can coexist more reliably under concurrent load.
    """
    db_path = str(path)
    conn = sqlite3.connect(db_path, timeout=timeout)

    if db_path != ":memory:":
        busy_timeout_ms = int(timeout * 1000)
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")  # nosec B608 - integer from int(), not user input
        
        # Retry WAL mode since it requires an exclusive lock and can bypass the busy_timeout on Windows
        import time
        for _ in range(10):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as e:
                if "locked" in str(e):
                    time.sleep(0.1)
                else:
                    raise
                    
        conn.execute("PRAGMA synchronous=NORMAL")

    return conn


def vacuum_and_wipe(path: str | Path, timeout: float = 10.0) -> None:
    """VACUUM the database, then overwrite with zeros whatever is left in the file past its end.

    VACUUM rewrites the live pages at the front of the file and cuts off the rest, where deleted
    rows were. Windows refuses the cut while another connection has the file memory-mapped, and
    SQLite carries on (it never reads past the size in its header), so the deleted text would stay
    in the file. The overwrite runs under an exclusive lock, so no writer grows the file meanwhile.
    """
    import os
    from contextlib import closing

    with closing(sqlite3.connect(str(path), timeout=timeout, isolation_level=None)) as conn:
        conn.execute("VACUUM")
        conn.execute("BEGIN EXCLUSIVE")
        try:
            used = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
            with open(path, "r+b") as fh:
                end = fh.seek(0, os.SEEK_END)
                fh.seek(used)
                while fh.tell() < end:
                    fh.write(bytes(min(1 << 20, end - fh.tell())))
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            conn.execute("ROLLBACK")
