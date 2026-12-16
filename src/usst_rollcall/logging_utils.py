from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TextIO


class TimestampedRotatingWriter:
    """Text stream wrapper that timestamps lines and rotates the file by size."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_bytes: int = 2 * 1024 * 1024,
        encoding: str = "utf-8",
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1, max_bytes)
        self.encoding = encoding
        self.errors = "replace"
        self._lock = threading.Lock()
        self._handle = self._open()
        self._at_line_start = True
        self._rotate_blocked_until = 0.0

    def _open(self) -> TextIO:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return self.path.open("a", encoding=self.encoding, errors="replace", buffering=1)

    def _maybe_rotate(self) -> None:
        if self.max_bytes <= 0 or not self._at_line_start:
            return
        if time.monotonic() < self._rotate_blocked_until:
            return
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        try:
            self._handle.flush()
            self._handle.close()
        except OSError:
            pass
        old_path = self.path.with_name(self.path.name + ".old")
        try:
            os.replace(self.path, old_path)
        except OSError:
            self._rotate_blocked_until = time.monotonic() + 60.0
        self._handle = self._open()

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return 0
        with self._lock:
            for chunk in text.splitlines(keepends=True):
                if not chunk:
                    continue
                blank_line = chunk in ("\n", "\r\n", "\r")
                if self._at_line_start and not blank_line:
                    self._maybe_rotate()
                    self._handle.write(datetime.now().strftime("[%Y-%m-%d %H:%M:%S] "))
                    self._at_line_start = False
                self._handle.write(chunk)
                if chunk.endswith(("\n", "\r")):
                    self._at_line_start = True
            self._handle.flush()
        return len(text)

    def flush(self) -> None:
        with self._lock:
            self._handle.flush()

    def close(self) -> None:
        with self._lock:
            if not self._handle.closed:
                self._handle.close()

    def fileno(self) -> int:
        return self._handle.fileno()

    def isatty(self) -> bool:
        return False

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True
