"""Login (one shared password) and downloading the PDFs a research kept."""

import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

import pipeline
from app import auth
from test_export_jobs import fake_pipeline

PASSWORD = "correct horse battery"


@pytest.fixture
def client(app_db, monkeypatch):
    monkeypatch.setattr(pipeline, "run_research", fake_pipeline(lambda r: None))
    monkeypatch.setenv("APP_PASSWORD_HASH", auth.hash_password(PASSWORD))
    monkeypatch.setattr(auth, "_failures", {})
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_password_hash_round_trip():
    stored = auth.hash_password(PASSWORD)
    assert PASSWORD not in stored and stored.startswith("pbkdf2_sha256:")
    assert auth.check_password(PASSWORD, stored)
    assert not auth.check_password("wrong", stored)
    assert not auth.check_password(PASSWORD, "garbage")


def test_api_needs_login(client):
    assert client.get("/api/auth/status").json() == {"required": True, "authenticated": False}
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/openapi.json").status_code == 401
    assert client.get("/docs").status_code == 401

    assert client.post("/api/auth/login", json={"password": "nope"}).status_code == 401
    login = client.post("/api/auth/login", json={"password": PASSWORD})
    assert login.status_code == 200
    cookie = login.headers["set-cookie"]
    assert "httponly" in cookie.lower() and PASSWORD not in cookie
    assert client.get("/api/sessions").status_code == 200

    client.post("/api/auth/logout")
    assert client.get("/api/sessions").status_code == 401


def test_forged_or_expired_cookie_is_refused(client):
    client.cookies.set(auth.COOKIE, "9999999999.deadbeef")
    assert client.get("/api/sessions").status_code == 401
    client.cookies.set(auth.COOKIE, auth.make_token(days=-1))
    assert client.get("/api/sessions").status_code == 401
    client.cookies.set(auth.COOKIE, auth.make_token())
    assert client.get("/api/sessions").status_code == 200


def test_repeated_wrong_passwords_are_locked_out(client):
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/api/auth/login", json={"password": "guess"}).status_code == 401
    # Even the right password waits until the lock passes.
    assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 429


def test_without_a_password_only_this_computer_gets_in(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD_HASH", "")
    assert client.get("/api/sessions").status_code == 200
    proxied = client.get("/api/sessions", headers={"X-Forwarded-For": "203.0.113.5"})
    assert proxied.status_code == 403


def test_kept_pdfs_download_as_zip_or_one_by_one(client):
    client.post("/api/auth/login", json={"password": PASSWORD})
    session = client.post("/api/sessions", json={"country": "Testland", "sector": "Livestock",
                                                 "categories": ["Organizations"], "download_pdfs": True}).json()["session"]
    assert client.get(f"/api/sessions/{session['id']}/pdfs.zip").status_code == 404

    from app.services.sessions import workspace
    from common.paths import country_dir
    folder = country_dir("Testland") / "downloads"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "abc123_report.pdf").write_bytes(b"%PDF-1.4 report")
    (folder / "other.pdf").write_bytes(b"%PDF-1.4 not this session's")
    record = workspace(session).root / "downloads.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"https://example.org/report.pdf": "downloads/abc123_report.pdf",
                                  "https://example.org/gone.pdf": "downloads/gone.pdf",
                                  "https://example.org/escape.pdf": "../../secret.pdf"}))

    archive = client.get(f"/api/sessions/{session['id']}/pdfs.zip")
    assert archive.status_code == 200
    assert zipfile.ZipFile(io.BytesIO(archive.content)).namelist() == ["abc123_report.pdf"]

    one = client.get(f"/api/sessions/{session['id']}/pdfs/abc123_report.pdf")
    assert one.status_code == 200 and one.content == b"%PDF-1.4 report"
    assert client.get(f"/api/sessions/{session['id']}/pdfs/other.pdf").status_code == 404

    client.post("/api/auth/logout")
    assert client.get(f"/api/sessions/{session['id']}/pdfs.zip").status_code == 401


def test_responses_carry_basic_security_headers(client):
    response = client.get("/api/auth/status")
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"
    assert client.get("/api/sessions").headers["x-frame-options"] == "DENY"  # refused requests too
