from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agentproof.api_rate_limits import DEFAULT_RATE_LIMITS, SQLiteBrowserRateLimiter


def test_sqlite_rate_limiter_enforces_fixed_window_and_scope(tmp_path) -> None:
    clock = [datetime(2026, 12, 31, 10, 0, 5, tzinfo=UTC)]
    limiter = SQLiteBrowserRateLimiter(
        tmp_path / "rate-limits.sqlite",
        limits={"browser.run.create": (2, 60)},
        clock=lambda: clock[0],
    )

    first = limiter.check("tenant-a", "user-a", "browser.run.create")
    second = limiter.check("tenant-a", "user-a", "browser.run.create")
    third = limiter.check("tenant-a", "user-a", "browser.run.create")
    other_user = limiter.check("tenant-a", "user-b", "browser.run.create")
    other_tenant = limiter.check("tenant-b", "user-a", "browser.run.create")

    assert first.allowed and first.remaining == 1
    assert second.allowed and second.remaining == 0
    assert not third.allowed and third.remaining == 0
    assert 1 <= third.retry_after_seconds <= 60
    assert other_user.allowed
    assert other_tenant.allowed

    clock[0] += timedelta(seconds=60)
    next_window = limiter.check("tenant-a", "user-a", "browser.run.create")
    assert next_window.allowed
    assert next_window.remaining == 1


def test_sqlite_rate_limiter_rejects_unknown_bucket_and_naive_clock(tmp_path) -> None:
    limiter = SQLiteBrowserRateLimiter(
        tmp_path / "rate-limits.sqlite",
        limits={"browser.run.create": (1, 60)},
    )
    with pytest.raises(ValueError, match="unknown rate-limit bucket"):
        limiter.check("tenant-a", "user-a", "unknown.bucket")

    naive_clock = SQLiteBrowserRateLimiter(
        tmp_path / "naive-clock.sqlite",
        limits={"browser.run.create": (1, 60)},
        clock=lambda: datetime(2026, 12, 31, 10, 0, 0),
    )
    with pytest.raises(ValueError, match="offset-aware"):
        naive_clock.check("tenant-a", "user-a", "browser.run.create")


def test_platform_worker_control_has_a_default_rate_limit() -> None:
    assert DEFAULT_RATE_LIMITS["worker.control"] == (10, 60)
