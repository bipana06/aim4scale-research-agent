"""Settings from backend/.env, shared by every script.

backend/.env holds:
    SERPAPI_API_KEY                  search (steps 0 and 1)
    GCP_SA_KEY_JSON                  service-account key: the key file's JSON itself (or that
                                     JSON base64-encoded), not a path to it
    GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, GEMINI_MODEL
    GEMINI_TRIAGE_MODEL              optional cheaper model for triage (step 1.5)
"""

import base64
import binascii
import json
import os
from typing import Optional

from dotenv import load_dotenv

from common.paths import BACKEND_DIR

ENV_FILE = BACKEND_DIR / ".env"
DEFAULT_MODEL = "gemini-3.1-pro-preview"
DEFAULT_LOCATION = "global"


def load_env() -> None:
    """Load backend/.env, whichever folder the script is run from."""
    load_dotenv(ENV_FILE)


def service_account_info() -> Optional[dict]:
    """The service-account key from GCP_SA_KEY_JSON, parsed; None when it is not set.

    The value is the key file's JSON, either as is or base64-encoded (handy on hosts whose
    secret fields mangle quotes or newlines). Raises RuntimeError, without echoing the
    value, when it is set but is not a service-account key.
    """
    raw = (os.environ.get("GCP_SA_KEY_JSON") or "").strip()
    if not raw:
        return None
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            raise RuntimeError("GCP_SA_KEY_JSON is neither JSON nor base64-encoded JSON") from None
    try:
        info = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("GCP_SA_KEY_JSON is not valid JSON") from None
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise RuntimeError('GCP_SA_KEY_JSON is not a service-account key (no "type": "service_account")')
    return info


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
