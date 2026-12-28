"""Background check for signed updates at randomized intervals."""

from __future__ import annotations

import logging
import random
import threading
from pathlib import Path

from .manager import UpdateManager

logger = logging.getLogger("meridian_pos.updates")


class UpdatePoller:
    """Checks a source folder repeatedly. The random part keeps terminals from polling all at once."""

    def __init__(self, manager: UpdateManager, source_dir: Path, timeout_sec: float, jitter_sec: float) -> None:
        self._manager = manager
        self._source_dir = source_dir
        self._timeout = timeout_sec
        self._jitter = jitter_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def next_delay(self) -> float:
        """Return the seconds until the next check."""
        return self._timeout + random.uniform(0, self._jitter)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="update-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self.next_delay()):
            try:
                self._manager.check(self._source_dir)
            except Exception as exc:  # The next check must still happen.
                logger.warning("Update check failed: %s", exc)
