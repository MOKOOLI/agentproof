"""MCP server examples and OAuth identity integration for AgentProof.

Install the optional dependency with: pip install agentproof[mcp]
"""
from __future__ import annotations

from uuid import uuid4

from pydantic import AnyHttpUrl
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings

from agentproof import (
    AgentProof,
    Policy,
    PolicyRule,
    Principal,
    RuleEffect,
    ToolAction,
    authorize_and_execute,
)


def principal_from_access_token(token: AccessToken) -> tuple[str, Principal]:
    """Resolve an AgentProof identity only from claims returned by a trusted verifier.

    The verifier must validate token signature/introspection, issuer, expiry,
    audience/resource, and claim provenance before returning this AccessToken.
    Required claims: iss, sub, agent_id. The optional roles claim must be a
    list of non-empty strings. OAuth scopes are deliberately not treated as
    application roles.
    """
    claims = token.claims or {}
    issuer = claims.get("iss")
    subject = token.subject
    agent_id = claims.get("agent_id")
    roles_claim = claims.get("roles", [])

    if not isinstance(issuer, str) or not issuer.strip():
        raise ValueError("verified access token must include a non-empty iss claim")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("verified access token must include a non-empty subject")
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError("verified access token must include a non-empty agent_id claim")
    if not isinstance(roles_claim, list) or any(
        not isinstance(role, str) or not role.strip() for role in roles_claim
    ):
        raise ValueError("verified access token roles claim must be a list of non-empty strings")

    principal_id = f"{issuer}::{subject}"
    principal = Principal(principal_id, tuple(sorted(set(roles_claim))))
    return agent_id, principal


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
    """Create an unauthenticated local MCP demo; not for production use."""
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


def create_authenticated_server(
    engine: AgentProof,
    token_verifier: TokenVerifier,
    *,
    issuer_url: str,
    resource_server_url: str,
    required_scopes: tuple[str, ...] = ("agentproof:tools",),
    validate_token_resource: bool = True,
    documents: dict[str, str] | None = None,
) -> MCPServer:
    """Create an OAuth-protected MCP server using verified request identities.

    The caller supplies the real token verifier (JWT/JWKS or introspection).
    The verifier, not this package, is responsible for cryptographic token
    validation. Every tool resolves identity from the verifier-produced
    AccessToken; model-supplied arguments and arbitrary request headers are
    never used as principal, agent, or role claims.
    """
    if not required_scopes:
        raise ValueError("at least one required OAuth scope must be configured")

    auth = AuthSettings(
        issuer_url=AnyHttpUrl(issuer_url),
        resource_server_url=AnyHttpUrl(resource_server_url),
        required_scopes=list(required_scopes),
        validate_token_resource=validate_token_resource,
    )
    server = MCPServer(
        "AgentProof Protected MCP",
        token_verifier=token_verifier,
        auth=auth,
    )
    document_store = documents if documents is not None else {
        "42": "AgentProof protected document."
    }

    def make_action(action_name: str, document_id: str, token: AccessToken) -> ToolAction:
        agent_id, principal = principal_from_access_token(token)
        claims = token.claims or {}
        issuer = claims["iss"]
        return ToolAction(
            agent=agent_id,
            principal=principal,
            action=action_name,
            resource=f"document:{document_id}",
            context={
                "mcp_tool": action_name,
                "oauth_issuer": issuer,
                "oauth_client_id": token.client_id,
                "oauth_scopes": list(token.scopes),
            },
            request_id=uuid4().hex,
        )

    @server.tool()
    def read_document(document_id: str) -> str:
        """Read a document after OAuth authentication and AgentProof authorization."""
        token = get_access_token()
        if token is None:
            raise PermissionError("authenticated OAuth access token is required")
        action = make_action("document.read", document_id, token)
        result = authorize_and_execute(
            engine,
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
        """Delete a document only if AgentProof explicitly allows the action."""
        token = get_access_token()
        if token is None:
            raise PermissionError("authenticated OAuth access token is required")
        action = make_action("document.delete", document_id, token)
        result = authorize_and_execute(
            engine,
            action,
            lambda request: document_store.pop(
                request.resource.removeprefix("document:"), None
            ),
        )
        if not result.executed:
            return f"BLOCKED: {result.decision.status}: {result.decision.reason}"
        return "DELETED" if result.output is not None else "DOCUMENT_NOT_FOUND"


    return server


def main() -> None:
    create_demo_server().run()


if __name__ == "__main__":
    main()
