"""Background research jobs with progress stored in SQLite (polled by the UI).

A small thread pool runs the pipeline; no Celery, Redis or WebSockets. Each job writes its
steps, counters, failures, downloaded files and the last log lines to its row, so the
status endpoint is a single database read. Writes are throttled to about one per second,
except step changes and failures, which are written at once.
"""

import json
import logging
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Callable, Optional

import pipeline
from app.db import connect, dumps, new_id, now, to_dict
from app.services import records, sessions
from app.services.export import export_session
from common.progress import Reporter, capture_prints, log_usage, use_reporter


log = logging.getLogger("research-app")
LOG_LINES = 300
FLUSH_SECONDS = 1.0
CANCEL_CHECK_SECONDS = 2.0


class JobConflict(RuntimeError):
    """The session already has a job running."""


class DBReporter(Reporter):
    """A Reporter that records progress on the job's row."""

    def __init__(self, job_id: str, steps: list[dict]) -> None:
        super().__init__()
        self.job_id = job_id
        self.steps = steps
        self.lines: deque[str] = deque(maxlen=LOG_LINES)
        self._last_flush = 0.0
        self._last_cancel_check = 0.0
        self._cancelled = False

    def step(self, key: str, label: str) -> None:
        stamp = now()
        with self._lock:
            for step in self.steps:
                if step["status"] == "running":
                    step.update(status="completed", finished_at=stamp)
            for step in self.steps:
                if step["key"] == key:
                    step.update(status="running", started_at=stamp)
            self.current_step = key
        self._print(f"== {label}")
        self.flush(force=True)

    def finish_steps(self, status: str) -> None:
        """Close the running step (completed, or failed/cancelled where the job stopped);
        steps never reached stay pending (or skipped, when the job completed)."""
        stamp = now()
        with self._lock:
            for step in self.steps:
                if step["status"] == "running":
                    step.update(status=status, finished_at=stamp)
                elif step["status"] == "pending" and status == "completed":
                    step["status"] = "skipped"

    def failure(self, what: str, error: str) -> None:
        super().failure(what, error)
        self.flush(force=True)

    def add(self, counter: str, amount: int = 1) -> None:
        super().add(counter, amount)
        self.flush()

    def file(self, path: str) -> None:
        super().file(path)
        self.flush()

    def _print(self, message: str) -> None:
        with self._lock:
            self.lines.extend(message.splitlines() or [""])
        self.flush()

    def cancelled(self) -> bool:
        if self._cancelled:
            return True
        if time.monotonic() - self._last_cancel_check >= CANCEL_CHECK_SECONDS:
            self._last_cancel_check = time.monotonic()
            with connect() as conn:
                row = conn.execute("SELECT cancel_requested FROM jobs WHERE id = ?", (self.job_id,)).fetchone()
            self._cancelled = bool(row and row[0])
        return self._cancelled

    def flush(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._last_flush < FLUSH_SECONDS:
            return
        with self._lock:
            self._last_flush = time.monotonic()
            values = (dumps(self.steps), self.current_step, dumps(self.counters), dumps(self.failures),
                      dumps(self.files), dumps(list(self.lines)), self.job_id)
        with connect() as conn:
            conn.execute("UPDATE jobs SET steps = ?, current_step = ?, counters = ?, failures = ?, files = ?, log = ?"
                         " WHERE id = ?", values)


def _set_job(job_id: str, **fields) -> None:
    for key in ("summary",):
        if key in fields:
            fields[key] = dumps(fields[key])
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connect() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*fields.values(), job_id))


def get_job(job_id: str) -> Optional[dict]:
    with connect() as conn:
        return to_dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


def list_jobs(session_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM jobs WHERE session_id = ? ORDER BY created_at DESC, rowid DESC",
                            (session_id,)).fetchall()
    return [to_dict(r) for r in rows]


def active_job(session_id: str) -> Optional[dict]:
    with connect() as conn:
        return to_dict(conn.execute(
            "SELECT * FROM jobs WHERE session_id = ? AND status IN ('pending', 'running')", (session_id,)).fetchone())


def request_cancel(job_id: str) -> Optional[dict]:
    """Ask a job to stop. The pipeline stops between documents and keeps what it read."""
    with connect() as conn:
        conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status IN ('pending', 'running')", (job_id,))
    return get_job(job_id)


def recover_interrupted() -> int:
    """At startup: jobs left pending or running by a stopped app can never finish."""
    stamp = now()
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE jobs SET status = 'failed', error = 'Interrupted: the app stopped while this job was running. "
            "Start the research again; documents already read are not read twice.', finished_at = ?"
            " WHERE status IN ('pending', 'running')", (stamp,))
        conn.execute("UPDATE sessions SET status = 'failed', updated_at = ? WHERE status = 'running'", (stamp,))
        return cursor.rowcount


class JobManager:
    """Runs research jobs in the background, at most one per session."""

    def __init__(self, max_workers: int = 2) -> None:
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="research-job")
        self._lock = threading.Lock()

    def start_research(self, session: dict, params: pipeline.ResearchParams, name: str = "Research",
                       message: Optional[str] = None) -> dict:
        with self._lock:  # check-and-insert must not race with another request
            if active_job(session["id"]):
                raise JobConflict("This session already has research running; wait for it or cancel it.")
            job_id, stamp = new_id(), now()
            params.export = False  # exported from the edited tables after syncing
            params.include_indirect = True  # shown flagged in the tables rather than hidden
            steps = [{"key": k, "label": label, "status": "pending", "started_at": None, "finished_at": None}
                     for k, label in pipeline.STEPS]
            with connect() as conn:
                conn.execute("INSERT INTO jobs (id, session_id, name, status, params, steps, created_at)"
                             " VALUES (?, ?, ?, 'pending', ?, ?, ?)",
                             (job_id, session["id"], name, dumps(asdict(params)), dumps(steps), stamp))
        sessions.update_session(session["id"], status="running", params=asdict(params))
        if message:
            sessions.add_message(session["id"], "user", message, job_id)
        self._pool.submit(self._run, job_id, session["id"], params, steps)
        return get_job(job_id)

    def _run(self, job_id: str, session_id: str, params: pipeline.ResearchParams, steps: list[dict]) -> None:
        reporter = DBReporter(job_id, steps)
        _set_job(job_id, status="running", started_at=now())
        session = sessions.get_session(session_id)
        started = time.monotonic()
        try:
            self._research(job_id, session_id, session, params, reporter)
        finally:
            log_usage(f"{params.country} research ({', '.join(params.categories)}; job {job_id})",
                      reporter.counters, time.monotonic() - started)

    def _research(self, job_id: str, session_id: str, session: dict, params: pipeline.ResearchParams,
                  reporter: "DBReporter") -> None:
        try:
            with capture_prints(reporter):  # discovery and downloads print their progress
                summary = pipeline.run_research(params, sessions.workspace(session), reporter)
            if reporter.cancelled():
                reporter.finish_steps("cancelled")
                reporter.flush(force=True)
                # Message and session first: a client that sees the final status can read them.
                sessions.add_message(session_id, "system", "Research stopped. Documents already read are kept.", job_id)
                sessions.update_session(session_id, status="ready")
                _set_job(job_id, status="cancelled", summary=summary, finished_at=now())
                return

            # Still in the "Updating research tables" step: bring the editable tables up to date.
            ws = sessions.workspace(session)
            synced = {}
            for category in params.categories:
                path = ws.merged_json(category)
                if path.exists():
                    synced[category] = records.sync_from_pipeline(
                        session_id, category, json.loads(path.read_text(encoding="utf-8")))
                    reporter.log(f"{category} table: {synced[category]}")
            summary["tables"] = synced

            reporter.step("export", pipeline.STEPS[-1][1])
            output, counts = export_session(sessions.get_session(session_id))
            reporter.file(str(output))
            summary["workbook"] = str(output)
            reporter.finish_steps("completed")
            reporter.flush(force=True)
            sessions.add_message(session_id, "system", _describe(summary), job_id)
            sessions.update_session(session_id, status="ready")
            _set_job(job_id, status="completed", summary=summary, finished_at=now())
        except Exception as error:  # record it; the UI shows the error
            reporter.failure("job", f"{type(error).__name__}: {error}")
            reporter.finish_steps("failed")
            reporter.flush(force=True)
            sessions.add_message(session_id, "system", f"Research failed: {type(error).__name__}: {error}", job_id)
            sessions.update_session(session_id, status="failed")
            log.error("Job %s failed\n%s", job_id, traceback.format_exc(limit=5))  # details for the server log only
            _set_job(job_id, status="failed", error=f"{type(error).__name__}: {error}", finished_at=now())

    def start_task(self, session: dict, name: str, run: Callable[[Reporter], None]) -> dict:
        """A small job started from the chat (checking a few names, a short search): one step,
        the same progress, log and stop button as research. run(reporter) posts its own chat
        message with what it found."""
        with self._lock:
            if active_job(session["id"]):
                raise JobConflict("This session already has research running; wait for it or cancel it.")
            job_id, stamp = new_id(), now()
            steps = [{"key": "task", "label": name, "status": "pending", "started_at": None, "finished_at": None}]
            with connect() as conn:
                conn.execute("INSERT INTO jobs (id, session_id, name, status, params, steps, created_at)"
                             " VALUES (?, ?, ?, 'pending', ?, ?, ?)",
                             (job_id, session["id"], name, dumps({}), dumps(steps), stamp))
        sessions.update_session(session["id"], status="running")
        self._pool.submit(self._run_task, job_id, session["id"], name, steps, run)
        return get_job(job_id)

    def _run_task(self, job_id: str, session_id: str, name: str, steps: list[dict],
                  run: Callable[[Reporter], None]) -> None:
        reporter = DBReporter(job_id, steps)
        _set_job(job_id, status="running", started_at=now())
        reporter.step("task", name)
        started = time.monotonic()
        try:
            with use_reporter(reporter):
                run(reporter)
            log_usage(f"chat task: {name} (job {job_id})", reporter.counters, time.monotonic() - started)
            status = "cancelled" if reporter.cancelled() else "completed"
            reporter.finish_steps(status)
            reporter.flush(force=True)
            sessions.update_session(session_id, status="ready")
            _set_job(job_id, status=status, finished_at=now())
        except Exception as error:
            reporter.failure("job", f"{type(error).__name__}: {error}")
            reporter.finish_steps("failed")
            reporter.flush(force=True)
            sessions.add_message(session_id, "system", f"{name} failed: {type(error).__name__}: {error}", job_id)
            sessions.update_session(session_id, status="ready")
            log.error("Job %s failed\n%s", job_id, traceback.format_exc(limit=5))  # details for the server log only
            _set_job(job_id, status="failed", error=f"{type(error).__name__}: {error}", finished_at=now())

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def _describe(summary: dict) -> str:
    """A one-paragraph account of a finished job for the chat history."""
    parts = []
    for category, info in summary.get("categories", {}).items():
        table = summary.get("tables", {}).get(category, {})
        text = f"{category}: {info.get('rows', 0)} rows"
        if table:
            text += f" ({table.get('added', 0)} new, {table.get('updated', 0)} updated)"
        if "target" in info and not info.get("target_reached"):
            text += f"; target of {info['target']} not reached"
        parts.append(text)
    failures = len(summary.get("failures", []))
    return "Research finished. " + "; ".join(parts) + (f". {failures} document(s) or steps failed." if failures else ".")
