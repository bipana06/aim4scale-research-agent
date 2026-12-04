"""The HTTP API end to end, with the pipeline faked (no search or Gemini calls)."""

import io
import json
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

import pipeline
from test_export_jobs import fake_pipeline
from test_records import org


@pytest.fixture
def client(app_db, monkeypatch):
    calls = []

    def run(params, workspace, reporter):
        calls.append(params)
        return fake_pipeline(lambda r: r.log("reading"))(params, workspace, reporter)
    monkeypatch.setattr(pipeline, "run_research", run)
    monkeypatch.setenv("APP_PASSWORD_HASH", "")  # login off (local use); test_auth.py covers it
    from app.main import app
    with TestClient(app) as c:
        c.pipeline_calls = calls
        yield c


def wait(client, job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] not in ("pending", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def new_session(client, **extra):
    body = {"country": "Testland", "categories": ["Organizations"], "target_entries": 5, **extra}
    response = client.post("/api/sessions", json=body)
    assert response.status_code == 201, response.text
    data = response.json()
    return data["session"], wait(client, data["job"]["id"])


def test_options_and_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    options = client.get("/api/options").json()
    assert options["categories"] == ["Organizations", "Projects", "Digital"]
    assert options["defaults"]["target_entries"] == 10 and options["defaults"]["sector"] == "Livestock"


def test_research_flow_edit_and_export(client):
    session, job = new_session(client)
    assert job["status"] == "completed"
    assert [s["status"] for s in job["steps"]][-1] == "completed"

    detail = client.get(f"/api/sessions/{session['id']}").json()
    assert detail["counts"]["Organizations"] == 2 and detail["latest_job"]["id"] == job["id"]
    assert [s["id"] for s in client.get("/api/sessions").json()] == [session["id"]]
    assert "Testland" in client.get("/api/options").json()["countries"]

    table = client.get(f"/api/sessions/{session['id']}/records/organizations").json()
    assert "Sources" in table["read_only"]
    row = table["rows"][0]

    edited = client.patch(f"/api/records/{row['id']}", json={"values": {"Phone Number": "+855 1"}}).json()
    assert edited["values"]["Phone Number"] == "+855 1" and edited["edited"] == {"Phone Number": ""}
    assert client.patch(f"/api/records/{row['id']}", json={"values": {"Sources": "x"}}).status_code == 400
    assert client.post(f"/api/records/{row['id']}/revert", json={"column": "Phone Number"}).json()["edited"] == {}

    added = client.post(f"/api/sessions/{session['id']}/records/Organizations",
                        json={"values": {"Organization": "Hand Org"},
                              "evidence": [{"source_url": "https://hand.org", "supporting_text": "trains vets"}]})
    assert added.status_code == 201 and added.json()["origin"] == "manual"
    assert client.post(f"/api/sessions/{session['id']}/records/Organizations",
                       json={"values": {"Type": "NGO"}}).status_code == 400

    assert client.delete(f"/api/records/{row['id']}").json()["deleted"] is True
    actions = [e["action"] for e in client.get(f"/api/records/{row['id']}/history").json()]
    assert actions == ["edit", "revert", "delete"]

    download = client.get(f"/api/sessions/{session['id']}/export")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("application/vnd.openxmlformats")
    wb = load_workbook(io.BytesIO(download.content))
    names = [r[1] for r in wb["Organizations"].iter_rows(min_row=2, values_only=True)]
    assert row["values"]["Organization"] not in names and "Hand Org" in names

    only = client.get(f"/api/sessions/{session['id']}/export?sheets=Projects&sheets=Digital")
    sheets = load_workbook(io.BytesIO(only.content)).sheetnames
    assert "Projects" in sheets and "Digital" in sheets and "Organizations" not in sheets
    assert client.get(f"/api/sessions/{session['id']}/export?sheets=Nope").status_code == 400

    assert client.post(f"/api/records/{row['id']}/restore").json()["deleted"] is False


def _assistant_says(monkeypatch, **turn):
    """The chat's Gemini call answers with this turn; returns the prompts it was sent."""
    from app.services import assistant
    prompts = []

    def fake(model, prompt, schema, thinking_budget=None):
        prompts.append(prompt)
        return assistant.ChatTurn(**turn)
    monkeypatch.setattr(assistant.web_research, "_ask_structured", fake)
    return prompts


def test_chat_answers_from_the_sheet_citing_only_real_rows(client, monkeypatch):
    session, _ = new_session(client)
    prompts = _assistant_says(monkeypatch, action="answer", reply="Vet Aid vaccinates animals [O1]. Also [O9].")
    response = client.post(f"/api/sessions/{session['id']}/messages", json={"content": "Who vaccinates?"})
    assert response.status_code == 201, response.text
    message = response.json()["message"]
    assert response.json()["job"] is None and message["role"] == "assistant"
    # The sheet's rows were in the prompt; only rows that exist are cited, with their links.
    assert "[O1] Vet Aid" in prompts[0] and "Who vaccinates?" in prompts[0]
    assert [(r["id"], r["name"], r["sources"]) for r in message["data"]["rows"]] == [("O1", "Vet Aid", ["https://a.org"])]
    roles = [m["role"] for m in client.get(f"/api/sessions/{session['id']}/messages").json()]
    assert roles[-2:] == ["user", "assistant"]

    # A plain note gets no answer.
    note = client.post(f"/api/sessions/{session['id']}/messages", json={"content": "note", "start_research": False})
    assert note.json()["job"] is None and note.json()["message"]["role"] == "user"


def test_chat_check_is_proposed_then_run_and_added_only_when_the_user_says(client, monkeypatch):
    from app.services import assistant
    session, _ = new_session(client)
    _assistant_says(monkeypatch, action="check", reply="I'll check Heifer International.",
                    sheet="Organizations", names=["Heifer International"])
    asked = []

    def fake_request(spec, workspace, sector, names=None, ask="", reporter=None, **kw):
        asked.append(names)
        entry = {**org("Heifer International", url="https://heifer.org/testland"), "verification_status": "verified"}
        return {"results": [{"candidate": "Heifer International", "source_url": "https://heifer.org/testland",
                             "document_kind": "web research", "status": "verified", "reason": "Works there",
                             "pages": ["https://heifer.org/testland"], "organizations": [entry],
                             "unmatched_evidence_count": 0},
                            {"candidate": "Ghost Org", "status": "no_sources", "organizations": [], "pages": []}],
                "already_in_sheet": [], "left_out": [], "searches": 1}
    monkeypatch.setattr(assistant.web_research, "research_request", fake_request)

    proposal = client.post(f"/api/sessions/{session['id']}/messages", json={"content": "Does Heifer work here?"}).json()
    message = proposal["message"]
    assert message["data"]["kind"] == "plan" and message["data"]["state"] == "proposed" and not asked

    base = f"/api/sessions/{session['id']}/messages/{message['id']}"
    started = client.post(f"{base}/confirm")
    assert started.status_code == 201, started.text
    assert wait(client, started.json()["job"]["id"])["status"] == "completed"
    assert asked == [["Heifer International"]]
    assert client.post(f"{base}/confirm").status_code == 422  # runs once

    results = client.get(f"/api/sessions/{session['id']}/messages").json()[-1]
    assert results["data"]["kind"] == "results" and results["data"]["state"] == "pending"
    assert [r["status"] for r in results["data"]["results"]] == ["verified", "no_sources"]
    added = client.post(f"/api/sessions/{session['id']}/messages/{results['id']}/add")
    assert added.status_code == 200, added.text
    assert added.json()["data"]["state"] == "added"
    names = [r["values"]["Organization"] for r in client.get(f"/api/sessions/{session['id']}/records/Organizations").json()["rows"]]
    assert "Heifer International" in names and "Vet Aid" in names
    assert client.post(f"/api/sessions/{session['id']}/messages/{results['id']}/add").status_code == 422


def test_chat_proposal_can_be_declined(client, monkeypatch):
    session, _ = new_session(client)
    _assistant_says(monkeypatch, action="find_more", reply="I'll search for government agencies.",
                    sheet="Organizations", ask="government agencies working on animal health")
    message = client.post(f"/api/sessions/{session['id']}/messages", json={"content": "more government orgs"}).json()["message"]
    assert message["data"]["plan"]["ask"] == "government agencies working on animal health"
    declined = client.post(f"/api/sessions/{session['id']}/messages/{message['id']}/decline").json()
    assert declined["data"]["state"] == "declined"
    assert client.post(f"/api/sessions/{session['id']}/messages/{message['id']}/confirm").status_code == 422


def test_follow_up_job_can_add_a_category(client):
    session, _ = new_session(client)
    job = client.post(f"/api/sessions/{session['id']}/jobs", json={"categories": ["Digital Systems"]}).json()
    wait(client, job["id"])
    assert client.get(f"/api/sessions/{session['id']}").json()["session"]["categories"] == ["Organizations", "Digital"]


def test_second_job_conflicts_and_cancel(client, monkeypatch):
    from app.services import jobs
    monkeypatch.setattr(jobs, "CANCEL_CHECK_SECONDS", 0)
    started = threading.Event()

    def slow(reporter):
        started.set()
        while not reporter.cancelled():
            time.sleep(0.02)
    monkeypatch.setattr(pipeline, "run_research", fake_pipeline(slow))
    data = client.post("/api/sessions", json={"country": "Testland"}).json()
    assert started.wait(5)
    conflict = client.post(f"/api/sessions/{data['session']['id']}/jobs", json={})
    assert conflict.status_code == 409
    client.post(f"/api/jobs/{data['job']['id']}/cancel")
    assert wait(client, data["job"]["id"])["status"] == "cancelled"


def test_validation_and_not_found(client):
    assert client.post("/api/sessions", json={"country": "X", "categories": ["Weather"]}).status_code == 422
    assert client.post("/api/sessions", json={"country": "", "categories": ["Organizations"]}).status_code == 422
    assert client.post("/api/sessions", json={"country": "X", "target_entries": 0}).status_code == 422
    assert client.get("/api/sessions/nope").status_code == 404
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.patch("/api/records/nope", json={"values": {"Type": "NGO"}}).status_code == 404
    session, _ = new_session(client)
    assert client.get(f"/api/sessions/{session['id']}/records/Weather").status_code == 404


def test_documents_and_cleanup_keep_results(client, data_dir):
    session, _ = new_session(client)
    country = data_dir / "Testland"
    downloads = country / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    old, fresh = downloads / "old.pdf", downloads / "fresh.pdf"
    old.write_bytes(b"%PDF-old")
    fresh.write_bytes(b"%PDF-new")
    month_ago = time.time() - 30 * 86400
    os.utime(old, (month_ago, month_ago))
    extraction = country / "sessions" / session["id"] / "extractions" / "organizations_extractions.json"
    extraction.parent.mkdir(parents=True, exist_ok=True)
    extraction.write_text(json.dumps([{"source_url": "https://a.org", "document_title": "A", "document_kind": "pdf",
                                       "organizations": [org("Vet Aid")], "unmatched_evidence_count": 0}]))

    dry = client.post("/api/maintenance/cleanup", json={"dry_run": True}).json()
    assert dry["removed"] == [str(old)] or dry["removed"][0].endswith("old.pdf")
    assert old.exists()
    done = client.post("/api/maintenance/cleanup", json={}).json()
    assert len(done["removed"]) == 1 and done["kept"] == 1
    assert not old.exists() and fresh.exists() and extraction.exists()

    docs = client.get(f"/api/sessions/{session['id']}/documents").json()
    assert docs == [{**docs[0], "url": "https://a.org", "status": "read", "title": "A"}]


def test_docs_examples_are_valid_requests(client):
    """/docs pre-fills request bodies from these examples; each must validate."""
    from app import schemas
    spec = client.get("/openapi.json").json()["components"]["schemas"]
    for name in ("NewResearch", "FollowUp", "NewMessage", "CellUpdate", "ColumnRef", "NewRecord",
                 "EvidenceAdd", "CleanupRequest"):
        example = spec[name]["examples"][0]
        model = getattr(schemas, name).model_validate(example)
        if hasattr(model, "categories") and model.categories:
            from common.paths import canonical_category
            [canonical_category(c) for c in model.categories]


def test_session_can_be_renamed_and_deleted(client):
    session, _ = new_session(client)
    renamed = client.patch(f"/api/sessions/{session['id']}", json={"title": "Testland baseline"})
    assert renamed.status_code == 200 and renamed.json()["title"] == "Testland baseline"
    assert client.delete(f"/api/sessions/{session['id']}").status_code == 204
    assert client.get(f"/api/sessions/{session['id']}").status_code == 404
    assert all(s["id"] != session["id"] for s in client.get("/api/sessions").json())
