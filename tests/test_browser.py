from __future__ import annotations

import pytest

from agentproof.browser import _validate_url


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/",
        "https://linkedin.com/feed/",
    ],
)
def test_allows_linkedin_https_urls(url: str) -> None:
    assert _validate_url(url) == url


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
def test_rejects_non_linkedin_or_unsafe_urls(url: str) -> None:
    with pytest.raises(ValueError):
        _validate_url(url)
