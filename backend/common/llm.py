"""Shared Gemini (Vertex AI) helper.

Settings come from backend/.env (or the host's environment) via common.env.load_env():
GCP_SA_KEY_JSON (the service-account key's JSON), GOOGLE_CLOUD_PROJECT (defaults to the
key's project), GOOGLE_CLOUD_LOCATION and GEMINI_MODEL.
Optional: GEMINI_MAX_CONCURRENT_CALLS (default 6) caps how many Gemini requests this
process has in flight at once, across every job, document and chunk; GEMINI_TIMEOUT_SECONDS
(default 240) is the longest wait for one response.

Every call goes through get_client(), which returns a TrackedClient: it waits for a free
slot under that cap, makes the call and records the tokens used. Credentials stay on the
server; nothing here is sent to the frontend.
"""

import json
import logging
import os
import re
import sys
import threading
import time
from typing import Optional

from google import genai
from google.genai import types

from common.env import gemini_location, gemini_model, service_account_info
from common.progress import current_reporter

# Thinking models return a "thought_signature" part next to the JSON; the SDK logs a
# warning for every such response. The JSON is still read correctly, so hide the noise.
logging.getLogger("google_genai.types").setLevel(logging.ERROR)

_client = None

# ─── Concurrency limit ──────────────────────────────────────────────────────────────────
#
# Documents, and the chunks of a long document, are read in parallel. Without a cap the
# number of simultaneous requests would be workers x chunks x jobs, which invites 429
# (rate limit / resource exhausted) responses. One process-wide semaphore bounds it; calls
# beyond the cap simply wait their turn. Retries (with backoff) happen outside the slot,
# so a call that is sleeping before a retry does not block others.

DEFAULT_MAX_CONCURRENT_CALLS = 6
_slots: Optional[threading.BoundedSemaphore] = None
_slots_lock = threading.Lock()


def max_concurrent_calls() -> int:
    """GEMINI_MAX_CONCURRENT_CALLS from the environment (at least 1)."""
    try:
        return max(1, int(os.environ.get("GEMINI_MAX_CONCURRENT_CALLS", DEFAULT_MAX_CONCURRENT_CALLS)))
    except ValueError:
        return DEFAULT_MAX_CONCURRENT_CALLS


def _call_slots() -> threading.BoundedSemaphore:
    """The semaphore, created on first use (after .env has been loaded)."""
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(max_concurrent_calls())
        return _slots


# ─── Token accounting ───────────────────────────────────────────────────────────────────

_usage_scope = threading.local()
_usage_lock = threading.Lock()  # chunk threads of one document add to the same dict

USAGE_FIELDS = {  # usage_metadata attribute -> counter
    "prompt_token_count": "tokens_input",
    "candidates_token_count": "tokens_output",
    "thoughts_token_count": "tokens_thinking",
    "cached_content_token_count": "tokens_cached",
    "total_token_count": "tokens_total",
}


def record_usage(response) -> dict:
    """Add a response's token counts to the job running in this thread (if any) and to the
    document being read (if any). Returns the counts."""
    meta = getattr(response, "usage_metadata", None)
    usage = {counter: int(getattr(meta, field, 0) or 0) for field, counter in USAGE_FIELDS.items()} if meta else {}
    reporter = current_reporter()
    if reporter is not None and usage:
        for counter, value in usage.items():
            reporter.add(counter, value)
        if reporter.current_step:
            reporter.add(f"tokens_{reporter.current_step}", usage["tokens_total"])
    document = getattr(_usage_scope, "document", None)
    if document is not None:
        with _usage_lock:
            for counter, value in usage.items():
                document[counter] = document.get(counter, 0) + value
            document["calls"] = document.get("calls", 0) + 1
    return usage


def current_document_usage() -> Optional[dict]:
    """The usage dict this thread is adding to (to hand on to worker threads), or None."""
    return getattr(_usage_scope, "document", None)


class document_usage:
    """with document_usage() as usage: ... -> the tokens of LLM calls made in this thread.

    Pass an existing dict to keep adding to it from another thread, e.g. the worker
    threads that read a long document's chunks in parallel.
    """

    def __init__(self, target: Optional[dict] = None) -> None:
        self.target = target

    def __enter__(self) -> dict:
        self.previous = getattr(_usage_scope, "document", None)
        _usage_scope.document = self.target if self.target is not None else {}
        return _usage_scope.document

    def __exit__(self, *exc) -> None:
        _usage_scope.document = self.previous


class _TrackedModels:
    def __init__(self, models) -> None:
        self._models = models

    def generate_content(self, *args, **kwargs):
        with _call_slots():  # wait for a free slot under GEMINI_MAX_CONCURRENT_CALLS
            response = self._models.generate_content(*args, **kwargs)
        record_usage(response)
        return response

    def __getattr__(self, name):
        return getattr(self._models, name)


class TrackedClient:
    """A genai.Client whose generate_content calls share the concurrency limit and record
    their token usage. Everything else is passed through to the real client."""

    def __init__(self, client) -> None:
        self._client = client
        self.models = _TrackedModels(client.models)

    def __getattr__(self, name):
        return getattr(self._client, name)


def structured_config(schema, thinking_budget: Optional[int] = None) -> types.GenerateContentConfig:
    """Config for a call that must return `schema` as JSON.

    GEMINI_THINKING_BUDGET (tokens) caps the model's hidden reasoning for extraction calls.
    Unset, the model decides; on long documents its thinking can exceed its actual output,
    so a cap is a large saving if evaluation shows quality holds.
    """
    budget = thinking_budget if thinking_budget is not None else os.environ.get("GEMINI_THINKING_BUDGET")
    thinking = types.ThinkingConfig(thinking_budget=int(budget)) if budget not in (None, "") else None
    return types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema,
                                       thinking_config=thinking)


DEFAULT_TIMEOUT_SECONDS = 240  # a ~10k-token chunk with thinking normally answers in 0.5-2 min


def request_timeout_seconds() -> int:
    """GEMINI_TIMEOUT_SECONDS from the environment: longest wait for one Gemini response."""
    try:
        return max(30, int(os.environ.get("GEMINI_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


_client_lock = threading.Lock()


def _credentials():
    """(credentials, project id) built from GCP_SA_KEY_JSON; no key file is read.

    Raises RuntimeError when GCP_SA_KEY_JSON is not set, so a missing key fails clearly at
    the first Gemini call instead of the SDK searching the machine for a credentials file.
    """
    info = service_account_info()
    if info is None:
        raise RuntimeError("GCP_SA_KEY_JSON is not set: put the service-account key's JSON "
                           "in backend/.env or the host's environment")
    from google.oauth2 import service_account
    credentials = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return credentials, info.get("project_id")


def get_client():
    """The shared, process-wide Gemini client (created once, thread-safe).

    The lock matters: two threads creating a client at once would each build one, and the
    one that loses is garbage-collected, which closes its HTTP connection while in use.
    """
    global _client
    with _client_lock:
        if _client is None:
            credentials, key_project = _credentials()
            project = os.environ.get("GOOGLE_CLOUD_PROJECT") or key_project
            location = gemini_location()
            if not project:
                raise RuntimeError("GOOGLE_CLOUD_PROJECT is not set in backend/.env")
            # Without a timeout, a request the service never answers blocks its document (and
            # the job) forever. The read step retries a timed-out call once.
            _client = TrackedClient(genai.Client(
                vertexai=True, project=project, location=location, credentials=credentials,
                http_options=types.HttpOptions(timeout=request_timeout_seconds() * 1000)))
        return _client


def _parse_json(text: str):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def generate_json(prompt: str, system: Optional[str] = None,
                  model: Optional[str] = None, temperature: float = 0.0,
                  retries: int = 3):
    """Call Gemini and return parsed JSON. Retries on API or parse errors."""
    model = model or gemini_model()
    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
        response_mime_type="application/json",
    )
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            response = get_client().models.generate_content(
                model=model, contents=prompt, config=config
            )
            return _parse_json(response.text)
        except Exception as error:  # API error or invalid JSON
            last_error = error
            wait = 2 ** attempt
            print(f"  ! Gemini call failed ({error}); retry in {wait}s",
                  file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"Gemini failed after {retries} attempts: {last_error}")