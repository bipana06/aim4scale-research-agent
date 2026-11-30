"""The research app's API. Run from backend/:

    ../venv/bin/uvicorn app.main:app --port 8000

then open http://localhost:8000/docs. (Avoid --reload while research is running: a reload
restarts the process and stops the job; it is then marked failed and can be started again
without re-reading documents.)
"""

import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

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
