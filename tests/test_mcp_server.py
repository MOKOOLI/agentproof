import pytest
from mcp import Client

from examples.mcp_server import create_demo_server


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
    from agentproof import AgentProof, Policy

    server = create_demo_server(engine=AgentProof(Policy()))

    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_document", {"document_id": "42"})

    assert "BLOCKED: DENY" in result.content[0].text
