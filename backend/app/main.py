"""The research app's API. Run from backend/:

    ../venv/bin/uvicorn app.main:app --port 8000

then open http://localhost:8000/docs. (Avoid --reload while research is running: a reload
restarts the process and stops the job; it is then marked failed and can be started again
without re-reading documents.)
"""

import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import auth
from app.db import init_db
from app.routes import router
from app.services import documents, jobs
from common.env import load_env

log = logging.getLogger("research-app")


@asynccontextmanager
async def lifespan(api: FastAPI):
    load_env()
    init_db()
    interrupted = jobs.recover_interrupted()
    if interrupted:
        log.warning("%d job(s) were interrupted by the last shutdown and marked failed", interrupted)
    cleaned = documents.cleanup_documents()  # downloaded files past retention; results are kept
    if cleaned["removed"]:
        log.info("Removed %d expired downloaded file(s)", len(cleaned["removed"]))
    if not auth.password_hash():
        log.warning("APP_PASSWORD_HASH is not set: the app is open to this computer only. "
                    "Set it before making the app reachable from elsewhere (python -m app.auth).")
    api.state.jobs = jobs.JobManager()
    yield
    api.state.jobs.shutdown()


api = FastAPI(
    title="AIM for Scale Country Research Agent",
    version="0.1.0",
    description="Local research app: start country research, follow its progress, edit the results "
                "and export them to Excel. Every finding keeps its source URL, page and quote.",
    lifespan=lifespan,
)
# The React dev server (Vite) runs on port 5173.
api.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                   allow_methods=["*"], allow_headers=["*"])
api.include_router(router)


@api.middleware("http")
async def require_login(request: Request, call_next):
    """Every API route and the API docs need a signed-in browser (see app/auth.py)."""
    if auth.needs_login(request.url.path) and not auth.status(request)["authenticated"]:
        if not auth.password_hash():
            return JSONResponse({"detail": "Login is not set up on this server, so it only accepts requests "
                                           "from its own computer."}, status_code=403)
        return JSONResponse({"detail": "Please log in."}, status_code=401)
    return await call_next(request)


# Basic browser protections: no framing by other sites (clickjacking), no MIME guessing, and
# links to sources don't tell those sites which research page they came from.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@api.middleware("http")
async def security_headers(request: Request, call_next):
    """Added after require_login, so it wraps it: refused requests get these headers too."""
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response

# The built web app (cd frontend && npm run build), served at / so one command runs everything.
# During frontend development use the Vite dev server on :5173 instead.
FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if (FRONTEND / "index.html").is_file():
    api.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @api.get("/{path:path}", include_in_schema=False)
    def web_app(path: str) -> FileResponse:
        if path.startswith("api/"):
            raise HTTPException(404, "Not found")
        file = (FRONTEND / path).resolve()
        inside = file.is_file() and FRONTEND.resolve() in file.parents
        # Any other path is a page of the app (e.g. /sessions/abc): the app routes it.
        return FileResponse(file if inside else FRONTEND / "index.html")

app = api  # uvicorn app.main:app
