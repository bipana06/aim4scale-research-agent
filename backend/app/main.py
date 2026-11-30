"""The research app's API. Run from backend/:

    ../venv/bin/uvicorn app.main:app --port 8000

then open http://localhost:8000/docs. (Avoid --reload while research is running: a reload
restarts the process and stops the job; it is then marked failed and can be started again
without re-reading documents.)
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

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

app = api  # uvicorn app.main:app
