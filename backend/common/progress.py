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
    documents_processed, documents_failed, documents_cached, documents_duplicate,
    entities_extracted, quotes_not_found, llm_calls, and token counts: tokens_input,
    tokens_output, tokens_thinking, tokens_cached, tokens_total and tokens_<step>.
    """

    def __init__(self, stream=None) -> None:
        self._lock = threading.Lock()
        self.stream = stream or sys.stderr
        self.counters: dict[str, int] = {}
        self.failures: list[dict] = []
        self.files: list[str] = []
        self.current_step: Optional[str] = None
        self._seen: dict[str, set] = {}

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

    def add_unique(self, counter: str, key: str) -> None:
        """Count `key` once for this counter, however often it comes up (e.g. a link that
        several candidates tried to open)."""
        with self._lock:
            seen = self._seen.setdefault(counter, set())
            if key in seen:
                return
            seen.add(key)
        self.add(counter)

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


# ─── Sending print() output from a job's thread to its reporter ──────────────────────────
#
# Some steps (discovery, PDF downloads) report with print(). While a job runs, those lines
# should land in the job's log, but sys.stdout is shared by every thread, so a plain
# redirect would mix two jobs' output. Instead sys.stdout is replaced once by a proxy that
# sends each thread's writes to the reporter that thread registered, and everything else to
# the real stdout.

_routes = threading.local()


class _StdoutRouter:
    def __init__(self, original) -> None:
        self.original = original

    def _reporter(self) -> Optional[Reporter]:
        return getattr(_routes, "reporter", None)

    def write(self, text: str) -> int:
        reporter = self._reporter()
        if reporter is None:
            return self.original.write(text)
        buffer = getattr(_routes, "buffer", "") + text
        *lines, _routes.buffer = buffer.split("\n")
        for line in lines:
            if line.strip():
                reporter.log(line)
        return len(text)

    def flush(self) -> None:
        self.original.flush()

    def __getattr__(self, name):
        return getattr(self.original, name)


_install_lock = threading.Lock()


def current_reporter() -> Optional[Reporter]:
    """The reporter of the job running in this thread (token counts go to it)."""
    return getattr(_routes, "reporter", None)


class use_reporter:
    """with use_reporter(reporter): ... -> this thread's LLM usage (and, while
    capture_prints is active anywhere, its print() output) goes to reporter."""

    def __init__(self, reporter: Optional[Reporter]) -> None:
        self.reporter = reporter

    def __enter__(self):
        self.previous = (getattr(_routes, "reporter", None), getattr(_routes, "buffer", ""))
        _routes.reporter, _routes.buffer = self.reporter, ""
        return self.reporter

    def __exit__(self, *exc) -> None:
        leftover = getattr(_routes, "buffer", "")
        if leftover.strip() and self.reporter is not None:
            self.reporter.log(leftover)
        _routes.reporter, _routes.buffer = self.previous


class capture_prints(use_reporter):
    """with capture_prints(reporter): ...  -> print() in this thread goes to reporter.log."""

    def __enter__(self):
        with _install_lock:
            if not isinstance(sys.stdout, _StdoutRouter):
                sys.stdout = _StdoutRouter(sys.stdout)
        return super().__enter__()


def log_usage(label: str, counters: dict, seconds: Optional[float] = None) -> None:
    """One line of token and call usage on the backend's terminal (for testing costs; never
    shown in the app). Writes to the real stderr, past any job's print capture."""
    c = counters
    parts = [f"{c.get('tokens_total', 0):,} tokens ({c.get('tokens_input', 0):,} in, "
             f"{c.get('tokens_output', 0):,} out, {c.get('tokens_thinking', 0):,} thinking)",
             f"{c.get('llm_calls', 0)} AI calls"]
    if c.get("web_searches") or c.get("sources_discovered"):
        parts.append(f"{c.get('web_searches', 0)} new checking searches")
    steps = {k[len("tokens_"):]: v for k, v in c.items()
             if k.startswith("tokens_") and k not in ("tokens_total", "tokens_input", "tokens_output",
                                                      "tokens_thinking", "tokens_cached") and v}
    if steps:
        parts.append("by step: " + ", ".join(f"{k} {v:,}" for k, v in steps.items()))
    if seconds is not None:
        parts.append(f"{seconds:.0f}s")
    print(f"[usage] {label}: " + " · ".join(parts), file=sys.__stderr__, flush=True)
