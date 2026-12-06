"""A runnable MCP server demonstrating AgentProof enforcement.

Run with: python -m pip install -e ".[mcp]" && python examples/mcp_server.py
"""
from __future__ import annotations

from uuid import uuid4

from mcp.server import MCPServer

from agentproof import (
    AgentProof,
    Policy,
    PolicyRule,
    Principal,
    RuleEffect,
    ToolAction,
    authorize_and_execute,
)


def build_demo_engine() -> AgentProof:
    """Create a deliberately narrow policy for the demonstration tools."""
    return AgentProof(
        Policy(
            (
                PolicyRule(
                    id="allow-document-read",
                    effect=RuleEffect.ALLOW,
                    action="document.read",
                    resource="document:*",
                    agents=("docs-agent",),
                    principals=("demo-operator",),
                    roles=("reader",),
                ),
                PolicyRule(
                    id="hold-document-delete",
                    effect=RuleEffect.REQUIRE_APPROVAL,
                    action="document.delete",
                    resource="document:*",
                    agents=("docs-agent",),
                    principals=("demo-operator",),
                    roles=("reader",),
                ),
            )
        )
    )


def create_demo_server(
    engine: AgentProof | None = None,
    documents: dict[str, str] | None = None,
) -> MCPServer:
    """Create an MCP server whose mutating tool is held for human approval.

    The demo principal is fixed for clarity. Real deployments MUST derive
    principal identity and roles from trusted authentication middleware,
    never from model-supplied tool arguments.
    """
    guard = engine if engine is not None else build_demo_engine()
    document_store = documents if documents is not None else {
        "42": "AgentProof is an authorization layer for AI agent actions."
    }
    server = MCPServer("AgentProof Demo")

    def make_action(action_name: str, document_id: str) -> ToolAction:
        return ToolAction(
            agent="docs-agent",
            principal=Principal("demo-operator", ("reader",)),
            action=action_name,
            resource=f"document:{document_id}",
            context={"mcp_tool": action_name},
            request_id=uuid4().hex,
        )

    @server.tool()
    def read_document(document_id: str) -> str:
        """Read a document when the current AgentProof policy allows it."""
        action = make_action("document.read", document_id)
        result = authorize_and_execute(
            guard,
            action,
            lambda request: document_store.get(
                request.resource.removeprefix("document:"), "DOCUMENT_NOT_FOUND"
            ),
        )
        if not result.executed:
            return f"BLOCKED: {result.decision.status}: {result.decision.reason}"
        return str(result.output)

    @server.tool()
    def delete_document(document_id: str) -> str:
        """Request document deletion; this demo policy requires human approval."""
        action = make_action("document.delete", document_id)
        result = authorize_and_execute(
            guard,
            action,
            lambda request: document_store.pop(
                request.resource.removeprefix("document:"), None
            ),
        )
        if not result.executed:
            return f"HELD: {result.decision.status}: {result.decision.reason}"
        return "DELETED" if result.output is not None else "DOCUMENT_NOT_FOUND"

    return server


def main() -> None:
    create_demo_server().run()


if __name__ == "__main__":
    main()
