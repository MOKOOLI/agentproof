from __future__ import annotations

import pytest

from agentproof.browser_relay import _is_loopback_peer, _safe_linkedin_url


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
