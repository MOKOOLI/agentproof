from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentproof.platform import create_platform


def test_platform_requires_trusted_configuration_before_connecting() -> None:
    with pytest.raises(ValueError, match="dsn"):
        create_platform(
            dsn=" ",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )


def test_platform_rejects_missing_identity_resolver_before_connecting() -> None:
    with pytest.raises(ValueError, match="identity_resolver"):
        create_platform(
            dsn="postgresql://unused",
            identity_resolver=None,  # type: ignore[arg-type]
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )


def test_platform_rejects_untrusted_tenant_enumerator_before_connecting() -> None:
    with pytest.raises(ValueError, match="tenant_ids"):
        create_platform(
            dsn="postgresql://unused",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=["tenant-a"],  # type: ignore[arg-type]
            worker_id="worker-1",
        )
