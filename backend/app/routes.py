"""HTTP endpoints. Each one validates input, calls a service function and shapes the reply;
the research, storage and export logic lives in app/services."""

import asyncio
import os
import tempfile
import zipfile
from datetime import date
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

import source_discovery
from app import auth, schemas
from app.services import assistant, documents, jobs, records, research, sessions
from app.services.export import export_session
from common.paths import CATEGORIES, canonical_category

router = APIRouter(prefix="/api")

EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _session(session_id: str) -> dict:
    session = sessions.get_session(session_id)
    if session is None:
        raise HTTPException(404, f"No session {session_id}")
    return session


def _manager(request: Request) -> jobs.JobManager:
    return request.app.state.jobs


def _category(category: str) -> str:
    try:
        return canonical_category(category)
    except ValueError as error:
        raise HTTPException(404, str(error))


class _Errors:
    """Turn service errors into HTTP errors."""

    def __enter__(self):
        return self

    def __exit__(self, kind, error, tb):
        if isinstance(error, jobs.JobConflict):
            raise HTTPException(409, str(error))
        if isinstance(error, records.RecordError):
            raise HTTPException(404 if str(error).startswith("No record") else 400, str(error))
        if isinstance(error, ValueError):
            raise HTTPException(422, str(error))
        return False


# ─── Options and health ──────────────────────────────────────────────────────────────────


@router.get("/health", tags=["app"])
def health() -> dict:
    return {"status": "ok"}


@router.get("/options", response_model=schemas.OptionsOut, tags=["app"],
            summary="Values for the new-research form")
def options() -> dict:
    return {"countries": sessions.known_countries(), "sectors": ["Livestock"], "categories": list(CATEGORIES),
            "modes": list(source_discovery.MODES),
            "defaults": schemas.NewResearch.model_construct().model_dump(exclude={"country", "title"})
            | {"sector": "Livestock"}}


# ─── Sessions and chat ───────────────────────────────────────────────────────────────────


@router.post("/sessions", response_model=schemas.StartedJob, status_code=201, tags=["sessions"],
             summary="Create a research session and start its first job")
def create_session(body: schemas.NewResearch, request: Request) -> dict:
    with _Errors():
        session, job = research.start_new(_manager(request), body)
    return {"session": session, "job": job}


@router.get("/sessions", response_model=list[schemas.SessionOut], tags=["sessions"],
            summary="Research history, newest first")
def list_sessions() -> list[dict]:
    return sessions.list_sessions()


@router.get("/sessions/{session_id}", response_model=schemas.SessionDetail, tags=["sessions"])
def get_session(session_id: str) -> dict:
    session = _session(session_id)
    history = jobs.list_jobs(session_id)
    counts = {c: len(records.list_records(session_id, c)["rows"]) for c in records.SHEETS}
    return {"session": session, "latest_job": history[0] if history else None, "counts": counts}


@router.patch("/sessions/{session_id}", response_model=schemas.SessionOut, tags=["sessions"], summary="Rename a session")
def rename_session(session_id: str, body: schemas.SessionRename) -> dict:
    _session(session_id)
    return sessions.rename_session(session_id, body.title)


@router.delete("/sessions/{session_id}", status_code=204, tags=["sessions"],
               summary="Remove a session from the app (its files on disk are kept)")
def delete_session(session_id: str) -> None:
    _session(session_id)
    if jobs.active_job(session_id):
        raise HTTPException(409, "Research is running in this session; stop it first.")
    sessions.delete_session(session_id)


@router.get("/sessions/{session_id}/messages", response_model=list[schemas.MessageOut], tags=["sessions"],
            summary="Chat history and research instructions")
def list_messages(session_id: str) -> list[dict]:
    _session(session_id)
    return sessions.list_messages(session_id)


@router.post("/sessions/{session_id}/messages", response_model=schemas.StartedJob, status_code=201, tags=["sessions"],
             summary="Send a chat message: get an answer from the sheets, or a task to confirm")
def send_message(session_id: str, body: schemas.NewMessage) -> dict:
    session = _session(session_id)
    if not body.start_research:
        message = sessions.add_message(session_id, "user", body.content)
        return {"session": session, "job": None, "message": message}
    try:
        message = assistant.handle_message(session, body.content)
    except Exception as error:  # the model call failed after retries; the user's message is saved
        raise HTTPException(502, f"The assistant could not answer: {type(error).__name__}: {error}")
    return {"session": sessions.get_session(session_id), "job": None, "message": message}


@router.post("/sessions/{session_id}/messages/{message_id}/confirm", response_model=schemas.StartedJob,
             status_code=201, tags=["sessions"], summary="Run the task a chat message proposed")
def confirm_task(session_id: str, message_id: int, request: Request) -> dict:
    session = _session(session_id)
    with _Errors():
        job = assistant.confirm(_manager(request), session, message_id)
    return {"session": sessions.get_session(session_id), "job": job, "message": sessions.get_message(message_id)}


@router.post("/sessions/{session_id}/messages/{message_id}/decline", response_model=schemas.MessageOut,
             tags=["sessions"], summary="Decline a proposed task, or keep found results in the chat only")
def decline_task(session_id: str, message_id: int) -> dict:
    session = _session(session_id)
    with _Errors():
        return assistant.decline(session, message_id)


@router.post("/sessions/{session_id}/messages/{message_id}/add", response_model=schemas.MessageOut,
             tags=["sessions"], summary="Add the results of a chat task to the sheet")
def add_task_results(session_id: str, message_id: int) -> dict:
    session = _session(session_id)
    with _Errors():
        return assistant.add_to_sheet(session, message_id)


# ─── Jobs ────────────────────────────────────────────────────────────────────────────────


@router.post("/sessions/{session_id}/jobs", response_model=schemas.JobOut, status_code=201, tags=["jobs"],
             summary="Start follow-up research in a session")
def start_job(session_id: str, body: schemas.FollowUp, request: Request) -> dict:
    session = _session(session_id)
    with _Errors():
        return research.follow_up(_manager(request), session, **body.model_dump())


@router.get("/sessions/{session_id}/jobs", response_model=list[schemas.JobOut], tags=["jobs"])
def list_jobs(session_id: str) -> list[dict]:
    _session(session_id)
    return jobs.list_jobs(session_id)


@router.get("/jobs/{job_id}", response_model=schemas.JobOut, tags=["jobs"],
            summary="Job status and progress (poll this while a job runs)")
def get_job(job_id: str) -> dict:
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(404, f"No job {job_id}")
    return job


@router.post("/jobs/{job_id}/cancel", response_model=schemas.JobOut, tags=["jobs"],
             summary="Stop a job after the documents being read now; their results are kept")
def cancel_job(job_id: str) -> dict:
    job = jobs.request_cancel(job_id)
    if job is None:
        raise HTTPException(404, f"No job {job_id}")
    return job


# ─── Research tables ─────────────────────────────────────────────────────────────────────


@router.get("/sessions/{session_id}/records/{category}", response_model=schemas.TableOut, tags=["records"],
            summary="One results table (Organizations, Projects or Digital)")
def get_table(session_id: str, category: str, include_deleted: bool = False) -> dict:
    _session(session_id)
    return records.list_records(session_id, _category(category), include_deleted)


@router.post("/sessions/{session_id}/records/{category}", response_model=schemas.RowOut, status_code=201,
             tags=["records"], summary="Add a row by hand")
def add_row(session_id: str, category: str, body: schemas.NewRecord) -> dict:
    _session(session_id)
    with _Errors():
        return records.add_record(session_id, _category(category), body.values,
                                  [e.model_dump() for e in body.evidence])


@router.patch("/records/{record_id}", response_model=schemas.RowOut, tags=["records"],
              summary="Edit cells; the extracted values and evidence are kept")
def edit_row(record_id: str, body: schemas.CellUpdate) -> dict:
    with _Errors():
        row = None
        for column, value in body.values.items():
            row = records.update_cell(record_id, column, value)
        return row or records.display_row(records.get_record(record_id))


@router.post("/records/{record_id}/revert", response_model=schemas.RowOut, tags=["records"],
             summary="Undo the edit of one cell (back to the extracted value)")
def revert_cell(record_id: str, body: schemas.ColumnRef) -> dict:
    with _Errors():
        return records.revert_cell(record_id, body.column)


@router.post("/records/{record_id}/evidence", response_model=schemas.RowOut, tags=["records"])
def add_evidence(record_id: str, body: schemas.EvidenceAdd) -> dict:
    with _Errors():
        return records.add_evidence(record_id, [e.model_dump() for e in body.items])


@router.delete("/records/{record_id}", response_model=schemas.RowOut, tags=["records"],
               summary="Delete a row (it can be restored, and re-runs won't bring it back)")
def delete_row(record_id: str) -> dict:
    with _Errors():
        return records.set_deleted(record_id, True)


@router.post("/records/{record_id}/restore", response_model=schemas.RowOut, tags=["records"])
def restore_row(record_id: str) -> dict:
    with _Errors():
        return records.set_deleted(record_id, False)


@router.get("/records/{record_id}/history", response_model=list[schemas.EditOut], tags=["records"])
def row_history(record_id: str) -> list[dict]:
    with _Errors():
        records.get_record(record_id)
        return records.edit_history(record_id)


# ─── Login ──────────────────────────────────────────────────────────────────────────────


@router.get("/auth/status", tags=["auth"], summary="Whether a password is set and this browser is signed in")
def auth_status(request: Request) -> dict:
    return auth.status(request)


@router.post("/auth/login", tags=["auth"], summary="Sign in with the shared password; sets a session cookie")
async def login(body: schemas.LoginRequest, request: Request, response: Response) -> dict:
    stored = auth.password_hash()
    if not stored:
        return auth.status(request)
    key = auth.client_key(request)
    wait = auth.locked_for(key)
    if wait:
        raise HTTPException(429, f"Too many attempts. Try again in {max(1, wait // 60)} minute(s).")
    if not auth.check_password(body.password, stored):
        auth.record_failure(key)
        await asyncio.sleep(0.5)  # slows guessing
        raise HTTPException(401, "That password isn't right.")
    auth.clear_failures(key)
    response.set_cookie(auth.COOKIE, auth.make_token(), max_age=auth.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=auth.is_https(request), path="/")
    return {"required": True, "authenticated": True}


@router.post("/auth/logout", tags=["auth"], summary="Sign this browser out")
def logout(request: Request, response: Response) -> dict:
    response.delete_cookie(auth.COOKIE, path="/")
    return {"required": bool(auth.password_hash()), "authenticated": False}


# ─── Export and documents ────────────────────────────────────────────────────────────────


@router.get("/sessions/{session_id}/export", tags=["export"], response_class=FileResponse,
            summary="Build the workbook from the current (edited) tables and download it")
def export(session_id: str, sheets: Optional[list[str]] = Query(
        None, description="Sheets to include, e.g. ?sheets=Organizations&sheets=Projects (default: all)")) -> FileResponse:
    session = _session(session_id)
    try:
        path, _counts = export_session(session, sheets)
    except ValueError as e:
        raise HTTPException(400, str(e))
    filename = f"{path.stem}_{date.today().isoformat()}.xlsx"
    return FileResponse(path, media_type=EXCEL, filename=filename)


@router.get("/sessions/{session_id}/documents", response_model=list[schemas.DocumentOut], tags=["documents"],
            summary="Sources found, read or failed, and downloaded files with their expiry")
def list_documents(session_id: str) -> list[dict]:
    return documents.list_documents(_session(session_id))


@router.get("/sessions/{session_id}/pdfs.zip", tags=["documents"], response_class=FileResponse,
            summary="Download the PDF copies this research kept, as one zip file")
def download_pdfs_zip(session_id: str) -> FileResponse:
    session = _session(session_id)
    files = documents.kept_pdfs(session)
    if not files:
        raise HTTPException(404, "This research has no kept PDFs (they are deleted after "
                                 f"{documents.retention_days()} days).")
    handle = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    with zipfile.ZipFile(handle, "w", zipfile.ZIP_STORED) as archive:  # PDFs are already compressed
        for _url, path in files:
            archive.write(path, arcname=path.name)
    handle.close()
    name = f"{session['country']}_{session['sector']}_pdfs_{date.today().isoformat()}.zip".replace(" ", "_")
    return FileResponse(handle.name, media_type="application/zip", filename=name,
                        background=BackgroundTask(os.unlink, handle.name))


@router.get("/sessions/{session_id}/pdfs/{name}", tags=["documents"], response_class=FileResponse,
            summary="Download one PDF copy this research kept")
def download_pdf(session_id: str, name: str) -> FileResponse:
    for _url, path in documents.kept_pdfs(_session(session_id)):
        if path.name == name:
            return FileResponse(path, media_type="application/pdf", filename=name)
    raise HTTPException(404, "No such kept PDF (it may have been deleted after the retention period).")


@router.post("/maintenance/cleanup", response_model=schemas.CleanupOut, tags=["documents"],
             summary="Delete downloaded files older than the retention period (results are kept)")
def cleanup(body: Optional[schemas.CleanupRequest] = None) -> dict:
    body = body or schemas.CleanupRequest()
    return documents.cleanup_documents(body.days, body.dry_run)
