"""Progress reporting shared by the pipeline steps.

Each step reports through a Reporter instead of printing directly, so the same code can
print to the terminal (command-line scripts) or record progress for the app's job status
(a subclass that writes to the database). Reporters must be safe to call from worker
threads: step 2 reads several documents at once.
"""

import sys
import threading
from typing import Optional


class Reporter:
    """Prints progress to stderr and keeps running counters.

    Counters used by the pipeline: sources_discovered, sources_to_read, pdfs_downloaded,
    documents_processed, documents_failed, documents_cached, entities_extracted,
    quotes_not_found, llm_calls.
    """

    def __init__(self, stream=None) -> None:
        self._lock = threading.Lock()
        self.stream = stream or sys.stderr
        self.counters: dict[str, int] = {}
        self.failures: list[dict] = []
        self.files: list[str] = []
        self.current_step: Optional[str] = None

    # Subclasses override these hooks; the base class only prints.
    def step(self, key: str, label: str) -> None:
        """A pipeline stage starts (e.g. "discover", "Discovering sources")."""
        with self._lock:
            self.current_step = key
        self._print(f"\n== {label}")

    def log(self, message: str) -> None:
        self._print(message)

    def add(self, counter: str, amount: int = 1) -> None:
        with self._lock:
            self.counters[counter] = self.counters.get(counter, 0) + amount

    def failure(self, what: str, error: str) -> None:
        """A document or step failed; the pipeline carries on."""
        with self._lock:
            self.failures.append({"step": self.current_step, "item": what, "error": error})
        self._print(f"  ! {what}: {error}")

    def file(self, path: str) -> None:
        """A file was written or downloaded (e.g. a PDF)."""
        with self._lock:
            self.files.append(path)

    def cancelled(self) -> bool:
        """True when the user asked to stop; long loops check this between items."""
        return False

    def _print(self, message: str) -> None:
        with self._lock:
            print(message, file=self.stream, flush=True)


class QuietReporter(Reporter):
    """Keeps counters but prints nothing (tests)."""

    def _print(self, message: str) -> None:
        pass
