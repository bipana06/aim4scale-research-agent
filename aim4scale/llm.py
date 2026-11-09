"""The pipeline's single doorway to a language model.

The rest of the code calls only these, and never needs to know which provider is in use:

    structured(system, prompt, schema)  ->  an instance of schema (a Pydantic model)
    web_search(system, prompt, domains, max_uses)  ->  [{"url": ..., "title": ...}, ...]
    check_credentials()  ->  a setup problem to show the user, or None

Which model answers is set by config.MODEL (AIM4SCALE_MODEL, or --model on the command line).
The provider is worked out from the model name; see providers/__init__.py.
"""

from types import ModuleType
from typing import TypeVar

from pydantic import BaseModel

from aim4scale import config
from aim4scale.providers import provider_for
from aim4scale.providers.base import LLMError

__all__ = ["LLMError", "check_credentials", "current_provider", "structured", "web_search"]

T = TypeVar("T", bound=BaseModel)


def current_provider() -> ModuleType:
    """The provider module for the configured model. Read on every call, so --model applies."""
    return provider_for(config.MODEL, config.PROVIDER)


def check_credentials() -> str | None:
    """Return a setup problem for the configured provider, or None if ready."""
    try:
        return current_provider().check_credentials()
    except ValueError as e:
        return str(e)


def structured(system: str, prompt: str, schema: type[T]) -> T:
    """Ask once and get back an instance of schema.

    Raises:
        LLMError: if the model declined, the API failed, or the reply was unusable.
    """
    return current_provider().structured(system, prompt, schema)


def web_search(system: str, prompt: str, domains: list[str] | None, max_uses: int) -> list[dict]:
    """Let the model search the web, and return the results it actually got.

    Args:
        domains: Restrict to these sites (e.g. ["adb.org"]), or None for the open web.
        max_uses: Most searches to run, where the provider supports a cap.
    """
    return current_provider().web_search(system, prompt, domains, max_uses)
