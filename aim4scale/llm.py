"""All model calls live here, so the provider can be swapped without touching the pipeline."""

from functools import cache
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from aim4scale import config

T = TypeVar("T", bound=BaseModel)

MAX_TOKENS = 64000
MAX_CONTINUATIONS = 5
EFFORT = "high"
# Disease and pathogen topics can trip safety classifiers; this retries on a fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    """The model declined, or returned nothing usable."""


@cache
def client() -> anthropic.Anthropic:
    return anthropic.Anthropic()


def _call(system: str, messages: list, **kwargs):
    with client().beta.messages.stream(
        model=config.MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=messages,
        output_config={"effort": EFFORT},
        betas=[FALLBACK_BETA],
        fallbacks="default",
        **kwargs,
    ) as stream:
        message = stream.get_final_message()
    if message.stop_reason == "refusal":
        raise LLMError(f"Model declined: {message.stop_details}")
    return message


def structured(system: str, prompt: str, schema: type[T]) -> T:
    """One call that must return an instance of schema."""
    message = _call(system, [{"role": "user", "content": prompt}], output_format=schema)
    if message.stop_reason == "max_tokens":
        raise LLMError("Response hit the token limit")
    if message.parsed_output is None:
        raise LLMError(f"No structured output (stop reason: {message.stop_reason})")
    return message.parsed_output


def web_search(system: str, prompt: str, domains: list[str] | None, max_uses: int) -> list[dict]:
    """Let the model run searches, and return the results the search engine actually gave it.

    URLs come from the tool result blocks, never the model's text, so none can be made up.
    """
    tool = {"type": "web_search_20260209", "name": "web_search", "max_uses": max_uses}
    if domains:
        tool["allowed_domains"] = domains

    messages: list = [{"role": "user", "content": prompt}]
    results: dict[str, dict] = {}
    for _ in range(MAX_CONTINUATIONS):
        message = _call(system, messages, tools=[tool])
        for block in message.content:
            # A failed search returns one error object here instead of a list.
            if block.type == "web_search_tool_result" and isinstance(block.content, list):
                for result in block.content:
                    results[result.url] = {"url": result.url, "title": result.title}
        if message.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": message.content})
    return list(results.values())
