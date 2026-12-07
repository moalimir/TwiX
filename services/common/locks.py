"""Process locks for single-machine services. Closing the file releases the lock."""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path

from services.common.db import DB_PATH

DISCOVERY_LOCK = DB_PATH.with_suffix(".discovery.lock")
AUDIT_LOCK = DB_PATH.with_suffix(".audit.lock")


@contextmanager
def file_lock(path: Path, *, shared: bool = False):
    """Shared holders wait for recovery. Exclusive callers skip work on contention."""
    # Keep the inode stable so concurrent openers always contend on the same lock.
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH if shared else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
