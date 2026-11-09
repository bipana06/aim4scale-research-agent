"""Claude models through the Anthropic API.

Setup: set ANTHROPIC_API_KEY (in your shell or .env).
Models: claude-opus-5-5 (default), claude-sonnet-5-5, claude-haiku-5-5, ...
"""

import os
from functools import cache
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from aim4scale import config
from aim4scale.providers.base import LLMError

T = TypeVar("T", bound=BaseModel)

# ─── Request settings ────────────────────────────────────────────────────────────────────

MAX_TOKENS = 64000  # Upper bound on a reply; long documents can yield many findings
MAX_CONTINUATIONS = 5  # How many times a long search session may be resumed (see web_search)
# Disease and pathogen topics can trip the model's safety filters. With this beta the API
# retries a declined request on a fallback model instead of failing.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def check_credentials() -> str | None:
    """Return a setup problem to show the user, or None if ready."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return None
    return "Claude models need ANTHROPIC_API_KEY. Set it in your shell or in .env."


# ─── Shared plumbing ─────────────────────────────────────────────────────────────────────


@cache
def client() -> anthropic.Anthropic:
    """The API client, created once. Reads ANTHROPIC_API_KEY from the environment."""
    return anthropic.Anthropic()


def _call(system: str, messages: list, **kwargs):
    """Send one request and wait for the full reply.

    Streaming is used under the hood because large replies can exceed the HTTP timeout of
    a normal request; get_final_message() still returns the whole reply at once.

    Args:
        system: Standing instructions (prompts.SYSTEM).
        messages: The conversation so far.
        **kwargs: Extra request options, e.g. tools=[...] or output_format=Schema.

    Raises:
        LLMError: if the model declined (and the fallback model declined too), or the API
            failed after the SDK's automatic retries.
    """
    try:
        with client().beta.messages.stream(
            model=config.MODEL,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=messages,
            output_config={"effort": config.EFFORT},
            betas=[FALLBACK_BETA],
            fallbacks="default",
            **kwargs,
        ) as stream:
            message = stream.get_final_message()
    except anthropic.APIError as e:
        raise LLMError(f"Anthropic API error: {e}") from e
    if message.stop_reason == "refusal":
        raise LLMError(f"Model declined: {message.stop_details}")
    return message


# ─── Provider functions ──────────────────────────────────────────────────────────────────


def structured(system: str, prompt: str, schema: type[T]) -> T:
    """Ask once and get back data in a fixed shape.

    The API constrains the reply to schema's JSON form, and the SDK turns it back into a
    schema instance.

    Raises:
        LLMError: if the model declined, ran out of room, or returned nothing parseable.
    """
    message = _call(system, [{"role": "user", "content": prompt}], output_format=schema)
    if message.stop_reason == "max_tokens":
        raise LLMError("Response hit the token limit")
    if message.parsed_output is None:
        raise LLMError(f"No structured output (stop reason: {message.stop_reason})")
    return message.parsed_output


def web_search(system: str, prompt: str, domains: list[str] | None, max_uses: int) -> list[dict]:
    """Let the model run web searches, and return the results the search engine gave it.

    URLs are taken from the search tool's result blocks, never from the model's own text,
    so a link cannot be made up.

    Args:
        domains: Restrict searches to these sites (e.g. ["adb.org"]), or None for the open web.
        max_uses: Most searches the model may run.

    Returns:
        Unique results as {"url", "title"} dicts, in the order first seen.
    """
    tool = {"type": "web_search_20260209", "name": "web_search", "max_uses": max_uses}
    if domains:
        tool["allowed_domains"] = domains

    messages: list = [{"role": "user", "content": prompt}]
    results: dict[str, dict] = {}  # Keyed by URL to drop duplicates
    for _ in range(MAX_CONTINUATIONS):
        message = _call(system, messages, tools=[tool])

        # Collect every search result in this reply
        for block in message.content:
            # A failed search returns one error object here instead of a list.
            if block.type == "web_search_tool_result" and isinstance(block.content, list):
                for result in block.content:
                    results[result.url] = {"url": result.url, "title": result.title}

        # "pause_turn" means the API paused a long search session; sending the reply back
        # unchanged lets it carry on where it stopped. Anything else means it finished.
        if message.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": message.content})
    return list(results.values())
