"""Settings from backend/.env, shared by every script.

backend/.env holds:
    SERPAPI_API_KEY                  search (steps 0 and 1)
    GOOGLE_APPLICATION_CREDENTIALS   service-account key; a relative path is read from the
                                     project folder, e.g. credentials/<key>.json
    GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, GEMINI_MODEL
    GEMINI_TRIAGE_MODEL              optional cheaper model for triage (step 1.5)
"""

import os

from dotenv import load_dotenv

from common.paths import BACKEND_DIR, PROJECT_DIR

ENV_FILE = BACKEND_DIR / ".env"
DEFAULT_MODEL = "gemini-3.1-pro-preview"
DEFAULT_LOCATION = "global"


def load_env() -> None:
    """Load backend/.env, whichever folder the script is run from."""
    load_dotenv(ENV_FILE)
    key_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if key_file and not os.path.isabs(key_file):
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(PROJECT_DIR / key_file)


def gemini_model() -> str:
    return os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL


DEFAULT_TRIAGE_MODEL = "gemini-3.1-flash-lite"


def triage_model() -> str:
    """Model for triage, which only scores titles and snippets: GEMINI_TRIAGE_MODEL when set,
    else a flash-lite model (no thinking tokens, far cheaper and faster than pro). Triage
    falls back to GEMINI_MODEL if the project can't use it."""
    return os.environ.get("GEMINI_TRIAGE_MODEL") or DEFAULT_TRIAGE_MODEL


def gemini_location() -> str:
    return os.environ.get("GOOGLE_CLOUD_LOCATION") or DEFAULT_LOCATION
