"""Model providers. Each module offers the same three functions, so they are interchangeable:

    check_credentials() -> str | None                      setup problem, or None if ready
    structured(system, prompt, schema) -> schema instance  reply forced into a fixed shape
    web_search(system, prompt, domains, max_uses) -> [{"url", "title"}, ...]

    claude.py   Anthropic API (models named claude-*)
    gemini.py   Google Gemini through Vertex AI (models named gemini-*)

To add a provider: write a module with these three functions, raise base.LLMError for any
failure, and register it in PROVIDERS and provider_for() below.
"""

from types import ModuleType

from aim4scale.providers import claude, gemini

PROVIDERS: dict[str, ModuleType] = {"claude": claude, "gemini": gemini}


def provider_for(model: str, provider: str | None = None) -> ModuleType:
    """Pick the provider module for a model.

    Args:
        model: Model name, e.g. "claude-opus-5-5" or "gemini-3.1-pro-preview".
        provider: Explicit provider name ("claude" or "gemini"). Only needed when the
            model name doesn't start with one of them.

    Raises:
        ValueError: if the provider can't be determined.
    """
    if provider:
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider '{provider}'. Choose from: {', '.join(PROVIDERS)}")
        return PROVIDERS[provider]
    for name, module in PROVIDERS.items():
        if model.startswith(name):
            return module
    raise ValueError(
        f"Can't tell which provider serves '{model}'. Set AIM4SCALE_PROVIDER to one of: {', '.join(PROVIDERS)}"
    )
