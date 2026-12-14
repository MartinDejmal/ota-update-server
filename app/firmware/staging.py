"""Cross-process staging ownership, released automatically when an uploader dies."""

import sys
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def staging_lock(path: Path, *, blocking: bool = True):
    # Keep the separate lock open even after the upload stream is closed for validation.
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        if sys.platform == "win32":
            import msvcrt

            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            msvcrt.locking(lock.fileno(), mode, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            lock.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
