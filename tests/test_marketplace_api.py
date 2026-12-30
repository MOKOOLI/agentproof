from __future__ import annotations

import io
import zipfile
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentproof.manifest import AgentManifest
from agentproof.marketplace_api import MarketplaceIdentity, create_marketplace_router
from agentproof.registry import SQLiteAgentRegistry


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict(
        {
            "schema_version": 1,
            "slug": "web-research",
            "name": "Web Research",
            "version": "1.0.0",
            "description": "Read-only web research agent.",
            "publisher_id": "publisher-one",
            "runtime": "python3.12",
            "entrypoint": "agent.main:run",
            "permissions": {
                "actions": ["browser.read"],
                "domains": ["docs.example.com"],
                "data_access": ["public_web"],
            },
        }
    )


def package_bytes(manifest: AgentManifest) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("agentproof.yaml", manifest.canonical_json())
        archive.writestr("agent.py", "def run(): return {}")
    return output.getvalue()


@pytest.fixture
def client(tmp_path):
    registry = SQLiteAgentRegistry(tmp_path / "marketplace.sqlite")
    identity = MarketplaceIdentity(
        user_id="user-1",
        publisher_id="publisher-one",
        tenant_id="tenant-one",
        roles=("publisher",),
    )
    app = FastAPI()
    app.include_router(create_marketplace_router(registry, lambda request: identity))
    return TestClient(app), registry, identity


def test_publish_and_list_derive_publisher_from_authenticated_identity(client) -> None:
    test_client, registry, _ = client
    manifest = make_manifest()
    response = test_client.post(
        "/v1/marketplace/agents",
        content=package_bytes(manifest),
        headers={
            "Content-Type": "application/zip",
            "X-AgentProof-Manifest": manifest.canonical_json(),
        },
    )

    assert response.status_code == 201
    assert response.json()["publisher_id"] == "publisher-one"
    listed = test_client.get("/v1/marketplace/agents")
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    filtered = test_client.get(
        "/v1/marketplace/agents?query=web&publisher_id=publisher-one"
    )
    assert filtered.status_code == 200
    assert filtered.json()["count"] == 1
    assert test_client.get("/v1/marketplace/agents?query=%20").status_code == 400
    assert registry.get("web-research", "1.0.0") is not None


def test_publish_rejects_non_publisher_role(client) -> None:
    _, registry, _ = client
    app = FastAPI()
    app.include_router(
        create_marketplace_router(
            registry,
            lambda request: MarketplaceIdentity(user_id="user-2", roles=("viewer",)),
        )
    )
    response = TestClient(app).post(
        "/v1/marketplace/agents",
        content=b"not a zip",
        headers={"Content-Type": "application/zip", "X-AgentProof-Manifest": "{}"},
    )
    assert response.status_code == 403


def test_publish_rejects_manifest_publisher_spoofing(client) -> None:
    test_client, _, _ = client
    manifest = make_manifest()
    raw = manifest.canonical_json().replace("publisher-one", "attacker")
    response = test_client.post(
        "/v1/marketplace/agents",
        content=package_bytes(manifest),
        headers={"Content-Type": "application/zip", "X-AgentProof-Manifest": raw},
    )
    assert response.status_code == 403


def test_publish_rejects_wrong_content_type(client) -> None:
    test_client, _, _ = client
    response = test_client.post(
        "/v1/marketplace/agents",
        content=b"anything",
        headers={"Content-Type": "application/json", "X-AgentProof-Manifest": "{}"},
    )
    assert response.status_code == 415


def test_consent_uses_authenticated_tenant_and_user(client) -> None:
    test_client, _, _ = client
    manifest = make_manifest()
    published = test_client.post(
        "/v1/marketplace/agents",
        content=package_bytes(manifest),
        headers={
            "Content-Type": "application/zip",
            "X-AgentProof-Manifest": manifest.canonical_json(),
        },
    ).json()
    consent = test_client.post(
        "/v1/marketplace/agents/web-research/versions/1.0.0/consent",
        json={"manifest_digest": published["manifest_digest"], "tenant_id": "attacker"},
    )
    assert consent.status_code == 422

    accepted = test_client.post(
        "/v1/marketplace/agents/web-research/versions/1.0.0/consent",
        json={"manifest_digest": published["manifest_digest"]},
    )
    assert accepted.status_code == 200
    assert accepted.json()["tenant_id"] == "tenant-one"
    assert accepted.json()["granted_by"] == "user-1"

    installations = test_client.get("/v1/marketplace/installations")
    assert installations.status_code == 200
    assert installations.json()["count"] == 1
    assert installations.json()["items"][0]["slug"] == "web-research"


def test_download_requires_consent_and_returns_digest_header(client) -> None:
    publisher_client, registry, _ = client
    manifest = make_manifest()
    published = publisher_client.post(
        "/v1/marketplace/agents",
        content=package_bytes(manifest),
        headers={
            "Content-Type": "application/zip",
            "X-AgentProof-Manifest": manifest.canonical_json(),
        },
    ).json()

    consumer_app = FastAPI()
    consumer_app.include_router(
        create_marketplace_router(
            registry,
            lambda request: MarketplaceIdentity(
                user_id="consumer-1", tenant_id="tenant-one", roles=("viewer",)
            ),
        )
    )
    consumer = TestClient(consumer_app)
    artifact_url = "/v1/marketplace/agents/web-research/versions/1.0.0/artifact"
    denied = consumer.get(artifact_url)
    assert denied.status_code == 403

    consent = consumer.post(
        "/v1/marketplace/agents/web-research/versions/1.0.0/consent",
        json={"manifest_digest": published["manifest_digest"]},
    )
    assert consent.status_code == 200

    response = consumer.get(artifact_url)
    assert response.status_code == 200
    assert response.headers["x-agentproof-sha256"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_upload_streaming_stops_at_size_limit_without_buffering_remaining_chunks() -> None:
    from agentproof.marketplace_api import _read_limited_body

    class FakeRequest:
        def __init__(self) -> None:
            self.yielded = 0

        async def stream(self) -> AsyncIterator[bytes]:
            for chunk in (b"1234", b"5678", b"remaining"):
                self.yielded += 1
                yield chunk

    request = FakeRequest()

    async def read():
        return await _read_limited_body(request, 6)

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        import asyncio

        asyncio.run(read())

    assert error.value.status_code == 413
    assert request.yielded == 2


def test_identity_resolver_claims_are_type_checked(client) -> None:
    _, registry, _ = client
    app = FastAPI()
    app.include_router(
        create_marketplace_router(
            registry,
            lambda request: MarketplaceIdentity(
                user_id="user-1",
                publisher_id="publisher-one",
                roles=["publisher"],  # type: ignore[arg-type]
            ),
        )
    )
    response = TestClient(app).get("/v1/marketplace/agents")
    assert response.status_code == 401
