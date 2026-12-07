from __future__ import annotations

import pytest

from agentproof.browser_relay import (\n    _is_allowed_browser_request,\n    _is_loopback_peer,\n    _safe_linkedin_url,\n)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_accepts_loopback_peers(host: str) -> None:
    assert _is_loopback_peer(host)


@pytest.mark.parametrize("host", [None, "192.168.1.2", "10.0.0.1", "example.com"])
def test_rejects_non_loopback_peers(host: str | None) -> None:
    assert not _is_loopback_peer(host)


@pytest.mark.parametrize(
    "url",
    ["https://www.linkedin.com/feed/", "https://linkedin.com/in/example/"],
)
def test_allows_linkedin_navigation(url: str) -> None:
    assert _safe_linkedin_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://www.linkedin.com/",
        "https://evil.example/",
        "https://linkedin.com.evil.example/",
        "https://user:pass@www.linkedin.com/",
        "file:///etc/passwd",
    ],
)
def test_rejects_unsafe_navigation(url: str) -> None:
    with pytest.raises(ValueError):
        _safe_linkedin_url(url)


def test_relay_actions_are_default_denied_without_an_explicit_policy() -> None:
    from agentproof.engine import AgentProof
    from agentproof.models import Principal
    from agentproof.policy import Policy

    from agentproof.browser_relay import _authorize_local_browser_action

    decision = _authorize_local_browser_action(
        AgentProof(Policy()),
        Principal("local-browser-owner"),
        "browser.navigate",
        "https://www.linkedin.com/feed/",
    )

    assert decision.denied


def test_cli_policy_explicitly_allows_only_linkedin_read_only_actions() -> None:
    from agentproof.engine import AgentProof
    from agentproof.models import Principal

    from agentproof.browser_relay import (
        _authorize_local_browser_action,
        _local_linkedin_policy,
    )

    engine = AgentProof(_local_linkedin_policy())
    principal = Principal("local-browser-owner")

    navigation = _authorize_local_browser_action(
        engine, principal, "browser.navigate", "https://www.linkedin.com/feed/"
    )
    reading = _authorize_local_browser_action(
        engine, principal, "browser.read", "https://www.linkedin.com/feed/"
    )

    assert navigation.allowed
    assert reading.allowed


def test_browser_relay_blocks_external_document_navigation_but_allows_subresources() -> None:
    assert _is_allowed_browser_request(
        "https://www.linkedin.com/feed/", navigation=True
    )
    assert not _is_allowed_browser_request(
        "https://attacker.example/redirect", navigation=True
    )
    assert _is_allowed_browser_request(
        "https://static.example-cdn.test/asset.js", navigation=False
    )
