"""Gemini models through Google Vertex AI.

Setup (in .env or your shell):
    GOOGLE_APPLICATION_CREDENTIALS   path to the service-account JSON key file
    GOOGLE_CLOUD_PROJECT             Google Cloud project ID
    GOOGLE_CLOUD_LOCATION            region, e.g. "global" (default) or "us-central1"
Models: gemini-3.1-pro-preview, gemini-3.1-flash-lite, ...

Differences from Claude worth knowing:
    - Web search is Google Search grounding. It can't be limited to a site, so site passes
      ask for "site:" searches and results from other sites are dropped afterwards.
    - The number of searches can't be capped; max_uses is ignored.
    - Search result links are Google redirect links. They're resolved to the real page URL
      (one request to Google's redirect, not to the site itself) so links stay usable.
"""

import os
from functools import cache
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlparse

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from aim4scale import config
from aim4scale.providers.base import LLMError

T = TypeVar("T", bound=BaseModel)

# ─── Request settings ────────────────────────────────────────────────────────────────────

MAX_OUTPUT_TOKENS = 65536
REDIRECT_TIMEOUT_SECONDS = 15

# config.EFFORT -> Gemini thinking level. Gemini's top level is HIGH.
THINKING_LEVELS = {
    "low": types.ThinkingLevel.LOW,
    "medium": types.ThinkingLevel.MEDIUM,
    "high": types.ThinkingLevel.HIGH,
    "xhigh": types.ThinkingLevel.HIGH,
    "max": types.ThinkingLevel.HIGH,
}

# Finish reasons meaning the reply was blocked rather than completed.
BLOCKED = {
    types.FinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.SPII,
    types.FinishReason.RECITATION,
}


def check_credentials() -> str | None:
    """Return a setup problem to show the user, or None if ready."""
    if not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        return "Gemini models need GOOGLE_CLOUD_PROJECT (and GOOGLE_APPLICATION_CREDENTIALS). Set them in .env."
    key_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if key_file and not Path(key_file).exists():
        return f"GOOGLE_APPLICATION_CREDENTIALS points to {key_file}, which doesn't exist."
    return None


# ─── Shared plumbing ─────────────────────────────────────────────────────────────────────


@cache
def client() -> genai.Client:
    """The Vertex AI client, created once.

    Authentication comes from GOOGLE_APPLICATION_CREDENTIALS, which Google's libraries read
    automatically.
    """
    return genai.Client(
        vertexai=True,
        project=os.environ["GOOGLE_CLOUD_PROJECT"],
        location=os.environ.get("GOOGLE_CLOUD_LOCATION", "global"),
    )


def _generate(system: str, prompt: str, **options) -> types.GenerateContentResponse:
    """Send one request and check the reply wasn't blocked or cut off.

    Args:
        system: Standing instructions (prompts.SYSTEM).
        **options: Extra GenerateContentConfig fields, e.g. tools or response_schema.

    Raises:
        LLMError: if the API failed, the request or reply was blocked, or it ran out of room.
    """
    request_config = types.GenerateContentConfig(
        system_instruction=system,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        thinking_config=types.ThinkingConfig(thinking_level=THINKING_LEVELS[config.EFFORT]),
        **options,
    )
    try:
        response = client().models.generate_content(model=config.MODEL, contents=prompt, config=request_config)
    except errors.APIError as e:
        raise LLMError(f"Gemini API error: {e}") from e

    # No candidates means the prompt itself was blocked.
    if not response.candidates:
        raise LLMError(f"Model declined the request: {response.prompt_feedback}")
    finish = response.candidates[0].finish_reason
    if finish in BLOCKED:
        raise LLMError(f"Model declined: {finish}")
    if finish == types.FinishReason.MAX_TOKENS:
        raise LLMError("Response hit the token limit")
    return response


def _resolve_redirect(url: str) -> str:
    """Turn a Google grounding redirect link into the page's real URL.

    Only the first hop is followed, so the request goes to Google, not the target site.
    Falls back to the redirect link if that fails.
    """
    try:
        response = httpx.head(url, follow_redirects=False, timeout=REDIRECT_TIMEOUT_SECONDS)
        return response.headers.get("location") or url
    except httpx.HTTPError:
        return url


def _on_domains(url: str, domains: list[str]) -> bool:
    """True if url is on one of the domains or their subdomains (e.g. www.adb.org for adb.org)."""
    host = urlparse(url).hostname or ""
    return any(host == d or host.endswith("." + d) for d in domains)


# ─── Provider functions ──────────────────────────────────────────────────────────────────


def structured(system: str, prompt: str, schema: type[T]) -> T:
    """Ask once and get back data in a fixed shape.

    Gemini constrains the reply to the schema, and the SDK turns it back into a schema
    instance (response.parsed).

    Raises:
        LLMError: if the model declined, ran out of room, or returned nothing parseable.
    """
    response = _generate(system, prompt, response_mime_type="application/json", response_schema=schema)
    if not isinstance(response.parsed, schema):
        raise LLMError("No structured output in the reply")
    return response.parsed


def web_search(system: str, prompt: str, domains: list[str] | None, max_uses: int) -> list[dict]:
    """Let Gemini search Google, and return the sources its answer was grounded in.

    URLs come from the grounding metadata, never from the model's own text, so a link
    cannot be made up.

    Args:
        domains: Keep only results on these sites (e.g. ["adb.org"]), or None for all.
        max_uses: Ignored; Gemini decides how many searches to run.

    Returns:
        Unique results as {"url", "title"} dicts, in the order first seen. The title is often
        just the site's domain, because that is what grounding provides.
    """
    if domains:
        prompt += "\n\nPrefix every search query with " + " or ".join(f"site:{d}" for d in domains) + "."
    response = _generate(system, prompt, tools=[types.Tool(google_search=types.GoogleSearch())])

    metadata = response.candidates[0].grounding_metadata
    results: dict[str, dict] = {}  # Keyed by URL to drop duplicates
    for chunk in (metadata.grounding_chunks or []) if metadata else []:
        if not chunk.web or not chunk.web.uri:
            continue
        url = _resolve_redirect(chunk.web.uri)
        if domains and not _on_domains(url, domains):
            continue  # Gemini searched beyond the requested site
        results[url] = {"url": url, "title": chunk.web.title or chunk.web.domain or url}
    return list(results.values())
