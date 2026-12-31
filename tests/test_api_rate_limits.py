from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agentproof.api_rate_limits import SQLiteBrowserRateLimiter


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
    try:
        limiter.check("tenant-a", "user-a", "unknown.bucket")
    except ValueError as exc:
        assert "unknown rate-limit bucket" in str(exc)
    else:
        raise AssertionError("unknown rate-limit bucket was accepted")
