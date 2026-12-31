"""Shared defaults for the CLI, diagnostics, editor and benchmark runner."""

DEFAULT_PROVIDER = "vanik"
DEFAULT_MODEL = "glm-5.3-flash"


def default_provider(endpoint: str | None = None) -> str:
    # A pre-existing proxy URL without a provider used Anthropic's wire
    # format and credentials. Never send a production Vanik key to that URL.
    if endpoint:
        from nare.transport.vanik import PRODUCTION_BASE_URL, STAGING_BASE_URL

        url = endpoint.rstrip("/")
        if url == STAGING_BASE_URL:
            return "vanik-staging"
        if url != PRODUCTION_BASE_URL:
            return "anthropic"
    return DEFAULT_PROVIDER


def default_model(provider: str) -> str:
    # Keep the previous implicit model for explicitly selected non-Vanik rails.
    return (
        DEFAULT_MODEL if provider in ("vanik", "vanik-staging") else "claude-sonnet-5"
    )
