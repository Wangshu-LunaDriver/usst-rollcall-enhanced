from __future__ import annotations

import os
from pathlib import Path
from typing import TextIO


class SingleInstanceLock:
    """Exclusive file lock used to prevent two watch processes from running together."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._handle: TextIO | None = None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+", encoding="utf-8")
        except OSError:
            return False
        try:
            handle.seek(0)
            if not handle.read(1):
                handle.seek(0, os.SEEK_END)
                handle.write("\n")
                handle.flush()
            handle.seek(0)
            self._lock(handle)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    @staticmethod
    def _lock(handle: TextIO) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass
