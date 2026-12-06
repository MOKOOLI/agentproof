import pytest
import httpx2
from mcp import Client
from mcp.server.auth.provider import AccessToken

from agentproof import AgentProof, Policy, PolicyRule, RuleEffect, ToolAction
from agentproof.mcp_server import (
    create_authenticated_server,
    create_demo_server,
    principal_from_access_token,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_read_tool_executes_when_policy_allows():
    server = create_demo_server(documents={"42": "classified demo text"})
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_document", {"document_id": "42"})
    assert result.is_error is False
    assert result.content[0].text == "classified demo text"


@pytest.mark.anyio
async def test_mcp_delete_tool_is_held_and_does_not_mutate_store():
    documents = {"42": "must remain"}
    server = create_demo_server(documents=documents)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("delete_document", {"document_id": "42"})
    assert result.is_error is False
    assert "HELD: REQUIRE_APPROVAL" in result.content[0].text
    assert documents["42"] == "must remain"


@pytest.mark.anyio
async def test_mcp_tool_fails_closed_when_policy_has_no_allow_rule():
    server = create_demo_server(engine=AgentProof(Policy()))
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_document", {"document_id": "42"})
    assert "BLOCKED: DENY" in result.content[0].text


def verified_token(**overrides):
    fields = {
        "token": "opaque-test-token",
        "client_id": "trusted-mcp-client",
        "scopes": ["agentproof:tools"],
        "subject": "user-123",
        "resource": "https://mcp.example.com/mcp",
        "claims": {
            "iss": "https://identity.example.com",
            "agent_id": "research-agent",
            "roles": ["reader", "approver", "reader"],
        },
    }
    fields.update(overrides)
    return AccessToken(**fields)


def test_verified_access_token_maps_to_namespaced_principal_and_agent():
    agent, principal = principal_from_access_token(verified_token())
    assert agent == "research-agent"
    assert principal.id == "https://identity.example.com::user-123"
    assert principal.roles == ("approver", "reader")


@pytest.mark.parametrize(
    ("token", "message"),
    [
        (verified_token(subject=None), "subject"),
        (
            verified_token(claims={"agent_id": "research-agent", "roles": ["reader"]}),
            "iss",
        ),
        (
            verified_token(
                claims={"iss": "https://identity.example.com", "roles": ["reader"]}
            ),
            "agent_id",
        ),
        (
            verified_token(
                claims={
                    "iss": "https://identity.example.com",
                    "agent_id": "research-agent",
                    "roles": "admin",
                }
            ),
            "roles",
        ),
    ],
)
def test_incomplete_or_malformed_verified_identity_is_rejected(token, message):
    with pytest.raises(ValueError, match=message):
        principal_from_access_token(token)


def test_oauth_client_id_is_not_used_as_human_principal():
    token = verified_token(subject="human-42")
    _, principal = principal_from_access_token(token)
    assert principal.id != token.client_id
    assert "human-42" in principal.id


def test_verified_identity_is_used_for_policy_evaluation():
    agent, principal = principal_from_access_token(verified_token())
    engine = AgentProof(
        Policy(
            (
                PolicyRule(
                    id="trusted-reader",
                    effect=RuleEffect.ALLOW,
                    action="document.read",
                    resource="document:42",
                    agents=(agent,),
                    principals=(principal.id,),
                    roles=("reader",),
                ),
            )
        )
    )
    action = ToolAction(
        agent=agent,
        principal=principal,
        action="document.read",
        resource="document:42",
    )
    assert engine.authorize(action).allowed


class RejectAllTokens:
    async def verify_token(self, token: str) -> AccessToken | None:
        return None


@pytest.mark.anyio
async def test_authenticated_mcp_http_rejects_missing_bearer_token():
    server = create_authenticated_server(
        AgentProof(Policy()),
        RejectAllTokens(),
        issuer_url="https://identity.example.com",
        resource_server_url="https://mcp.example.com/mcp",
        required_scopes=("agentproof:tools",),
    )
    app = server.streamable_http_app()
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="https://mcp.example.com",
        ) as client:
            response = await client.post("/mcp", json={})
            metadata = await client.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 401
    assert "www-authenticate" in response.headers
    assert metadata.status_code == 200
    assert metadata.json()["resource"] == "https://mcp.example.com/mcp"
