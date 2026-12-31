"""Resolve the same deployment and credential for every interactive surface."""

import pytest

from nare.cli import parse_args, transport_from_args
from nare.transport.anthropic import AnthropicTransport
from nare.transport.vanik import PRODUCTION_BASE_URL, STAGING_BASE_URL, VanikTransport


@pytest.fixture(autouse=True)
def provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NARE_PROVIDER", "NARE_MODEL", "NARE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VANIK_API_KEY", "prod")
    monkeypatch.setenv("VANIK_STAGING_API_KEY", "staging")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "legacy")


@pytest.mark.parametrize("command", ["run", "tui", "acp"])
@pytest.mark.parametrize(
    "flags, provider, endpoint, key",
    [
        ([], "vanik", PRODUCTION_BASE_URL, "prod"),
        (["--provider", "vanik-staging"], "vanik-staging", STAGING_BASE_URL, "staging"),
        (
            ["--base-url", STAGING_BASE_URL + "/"],
            "vanik-staging",
            STAGING_BASE_URL,
            "staging",
        ),
    ],
)
def test_vanik_deployments(
    command: str, flags: list[str], provider: str, endpoint: str, key: str
) -> None:
    args = parse_args([command, *flags])
    transport = transport_from_args(args)
    assert isinstance(transport, VanikTransport)
    assert transport.provider == provider
    assert transport.model == "glm-5.3-flash"
    assert transport._base_url == endpoint
    assert transport._key == key


@pytest.mark.parametrize(
    "flags",
    [
        ["--provider", "anthropic"],
        ["--base-url", "https://existing-proxy.example"],
        ["-m", "anthropic/claude-sonnet-5"],
    ],
)
def test_existing_anthropic_routes_keep_their_own_key(flags: list[str]) -> None:
    transport = transport_from_args(parse_args(["tui", *flags]))
    assert isinstance(transport, AnthropicTransport)
    assert transport.model == "claude-sonnet-5"
    assert transport._client.api_key == "legacy"


def test_no_cross_deployment_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NARE_PROVIDER", "vanik-staging")
    monkeypatch.delenv("VANIK_STAGING_API_KEY")
    with pytest.raises(ValueError, match="VANIK_STAGING_API_KEY"):
        transport_from_args(parse_args(["acp"]))
    explicit = transport_from_args(parse_args(["acp", "--provider", "vanik"]))
    assert isinstance(explicit, VanikTransport) and explicit._key == "prod"
