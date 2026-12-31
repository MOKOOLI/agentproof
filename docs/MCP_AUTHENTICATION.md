# MCP OAuth Identity Integration

**Status:** Implemented integration surface; production token verification remains the host application's responsibility.

AgentProof's authenticated MCP server uses the official MCP Python SDK v2 resource-server support. The SDK validates bearer tokens through an injected TokenVerifier; AgentProof then maps only the verifier-produced AccessToken into an application identity.

## Identity contract

A trusted verifier must return an AccessToken with these verified values:

- subject: the end-user or workload subject.
- claims["iss"]: the issuer, used to namespace subjects because sub is only unique within an issuer.
- claims["agent_id"]: the agent identity assigned by a trusted issuer or identity broker.
- claims["roles"]: optional list of application roles.
- client_id: retained as the OAuth client identity in audit context; it is not substituted for the human/workload principal.
- scopes: OAuth scopes are recorded separately and are not silently converted into application roles.

Missing issuer, subject, or agent identity and malformed roles fail closed with an error. The resolver does not trust tool arguments, model output, or arbitrary HTTP headers as identity claims.

## Configure an authenticated MCP server

~~~python
from agentproof import AgentProof, Policy
from agentproof.mcp_server import create_authenticated_server
from my_identity_provider import ProductionTokenVerifier

engine = AgentProof(Policy.from_yaml("policy.yaml"))

server = create_authenticated_server(
    engine,
    ProductionTokenVerifier(),
    issuer_url="https://identity.example.com",
    resource_server_url="https://agents.example.com/mcp",
    required_scopes=("agentproof:tools",),
    validate_token_resource=True,
)

server.run(transport="streamable-http")
~~~

The supplied verifier must validate signature or introspection status, issuer, expiry, audience/resource, revocation as appropriate, and the provenance of the agent_id and roles claims. It must return None for invalid tokens. The MCP SDK's resource-server layer handles bearer authentication and rejects requests that do not meet the configured scope/resource requirements.

If the identity provider uses a non-URL audience identifier rather than an RFC 8707 resource indicator, configure validate_token_resource=False only when the verifier itself checks the exact expected audience. Do not disable both checks.

## Important boundaries

- AgentProof does not issue OAuth tokens, host a login page, verify JWT signatures, fetch JWKS, introspect tokens, or implement an identity provider.
- The authenticated server protects Streamable HTTP. MCP SDK documentation explicitly notes that stdio and in-memory clients do not traverse the HTTP authorization middleware. Their security boundary is the process/host.
- The standalone demo server remains unauthenticated and is for local demonstration only.
- An authenticated user is not automatically an authorized approver. Human approval needs a separate authenticated approver workflow and an action-bound grant.
- The agent_id claim must be issued or mapped by a trusted identity system. Never let the model choose it.
- A valid OAuth token proves only the identity and scopes established by the trusted verifier. AgentProof policy still decides whether the exact tool action is permitted.

## Tests

Unit tests exercise the mapping from verified SDK AccessToken objects to issuer-namespaced principals and agent identities, malformed-claim rejection, separation of OAuth client identity from principal identity, and policy evaluation. The existing in-memory MCP protocol tests do not prove HTTP OAuth enforcement because the SDK's in-memory client bypasses that layer.
