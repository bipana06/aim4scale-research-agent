"""Exporting edited tables, and the background job lifecycle."""

import json
import threading
import time

import pytest
from openpyxl import load_workbook

import pipeline
from app.services import jobs, records, sessions
from app.services.export import export_session
from test_records import org


@pytest.fixture
def session(app_db):
    return sessions.create_session("Testland", "Livestock", ["Organizations"], {})


def sheet_rows(path, name):
    ws = load_workbook(path)[name]
    header, *body = list(ws.iter_rows(values_only=True))
    return [dict(zip(header, r)) for r in body]


def test_export_uses_edited_tables(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid"), org("Farm Co"), org("Gone Org")])
    by_name = {r["values"]["Organization"]: r["id"] for r in records.list_records(session["id"], "Organizations")["rows"]}
    records.update_cell(by_name["Vet Aid"], "Phone Number", "+855 12 345")
    records.set_deleted(by_name["Gone Org"], True)
    records.add_record(session["id"], "Organizations", {"Organization": "Hand Added"},
                       [{"source_url": "https://hand.org", "supporting_text": "Hand Added trains vets"}])

    path, counts = export_session(sessions.get_session(session["id"]))
    orgs = {r["Organization"]: r for r in sheet_rows(path, "Organizations")}
    assert set(orgs) == {"Vet Aid", "Farm Co", "Hand Added"}           # deleted row left out
    assert orgs["Vet Aid"]["Phone Number"] == "+855 12 345"
    assert orgs["Vet Aid"]["Manual changes"] == "Edited by hand: Phone Number"
    assert orgs["Hand Added"]["Manual changes"] == "Added by hand"
    summary = sheet_rows(path, "Summary")[0]
    assert (summary["Rows"], summary["Added by hand"], summary["Edited by hand"]) == (3, 1, 1)
    sources = {r["Source"]: r for r in sheet_rows(path, "Sources")}
    assert sources["https://hand.org"]["Status"] == "cited"
    evidence = sheet_rows(path, "Evidence")
    assert any(e["Name"] == "Hand Added" and e["Source"] == "https://hand.org" for e in evidence)


def wait_for(job_id, statuses=("completed", "failed", "cancelled"), timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs.get_job(job_id)
        if job["status"] in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job still {jobs.get_job(job_id)['status']}")


def fake_pipeline(behaviour):
    """A run_research stand-in that reports like the real one and writes merged results."""
    def run(params, workspace, reporter):
        for key, label in pipeline.STEPS[:-1]:
            reporter.step(key, label)
            if key == "extract":
                behaviour(reporter)
        reporter.add("documents_processed", 2)
        path = workspace.merged_json("Organizations")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([org("Vet Aid"), org("Farm Co")]))
        return {"categories": {"Organizations": {"rows": 2, "target": 2, "target_reached": True}}, "failures": []}
    return run


@pytest.fixture
def manager():
    m = jobs.JobManager()
    yield m
    m.shutdown()


def test_job_runs_syncs_tables_and_exports(session, manager, monkeypatch):
    monkeypatch.setattr(pipeline, "run_research", fake_pipeline(lambda r: r.log("reading")))
    params = pipeline.ResearchParams(country="Testland")
    job = manager.start_research(session, params, message="Find organizations")
    job = wait_for(job["id"])
    assert job["status"] == "completed" and job["error"] is None
    assert [s["status"] for s in job["steps"]] == ["completed"] * len(pipeline.STEPS)
    assert job["counters"]["documents_processed"] == 2 and "reading" in job["log"]
    assert job["summary"]["tables"]["Organizations"]["added"] == 2
    assert job["files"] and job["files"][-1].endswith("Testland_research.xlsx")
    assert len(records.list_records(session["id"], "Organizations")["rows"]) == 2
    assert sessions.get_session(session["id"])["status"] == "ready"
    roles = [m["role"] for m in sessions.list_messages(session["id"])]
    assert roles == ["user", "system"]


def test_failed_job_is_recorded(session, manager, monkeypatch):
    def boom(reporter):
        raise RuntimeError("Vertex quota exceeded")
    monkeypatch.setattr(pipeline, "run_research", fake_pipeline(boom))
    job = wait_for(manager.start_research(session, pipeline.ResearchParams(country="Testland"))["id"])
    assert job["status"] == "failed" and "Vertex quota exceeded" in job["error"]
    step = {s["key"]: s["status"] for s in job["steps"]}
    assert step["extract"] == "failed" and step["merge"] == "pending"
    assert sessions.get_session(session["id"])["status"] == "failed"


def test_one_job_per_session_and_cancel(session, manager, monkeypatch):
    monkeypatch.setattr(jobs, "CANCEL_CHECK_SECONDS", 0)
    started = threading.Event()

    def wait_for_cancel(reporter):
        started.set()
        while not reporter.cancelled():
            time.sleep(0.02)
    monkeypatch.setattr(pipeline, "run_research", fake_pipeline(wait_for_cancel))
    job = manager.start_research(session, pipeline.ResearchParams(country="Testland"))
    assert started.wait(5)
    with pytest.raises(jobs.JobConflict):
        manager.start_research(session, pipeline.ResearchParams(country="Testland"))
    jobs.request_cancel(job["id"])
    job = wait_for(job["id"])
    assert job["status"] == "cancelled"
    assert sessions.get_session(session["id"])["status"] == "ready"


def test_jobs_interrupted_by_a_restart_are_marked_failed(session):
    from app.db import connect, dumps, now
    with connect() as conn:
        conn.execute("INSERT INTO jobs (id, session_id, name, status, params, steps, created_at)"
                     " VALUES ('j1', ?, 'Research', 'running', '{}', ?, ?)", (session["id"], dumps([]), now()))
    assert jobs.recover_interrupted() == 1
    assert "Interrupted" in jobs.get_job("j1")["error"]


def test_prints_from_a_job_thread_go_to_that_jobs_log():
    """Two jobs printing at once: each line lands in its own job's log, none in the other."""
    from common.progress import QuietReporter, capture_prints

    class Collect(QuietReporter):
        def __init__(self):
            super().__init__()
            self.lines = []

        def log(self, message):
            self.lines.append(message)

    collectors = [Collect(), Collect()]

    def job(i):
        with capture_prints(collectors[i]):
            for n in range(50):
                print(f"job{i} line {n}")

    threads = [threading.Thread(target=job, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for i, c in enumerate(collectors):
        assert c.lines == [f"job{i} line {n}" for n in range(50)]
