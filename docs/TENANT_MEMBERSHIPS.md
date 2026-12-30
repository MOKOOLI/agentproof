# Trusted tenant membership directory

AgentProof's OIDC adapter validates tokens but deliberately does not accept
tenant, publisher, or role authority from JWT claims. This migration and
repository provide the trusted PostgreSQL membership lookup used by the
adapter.

## Apply

Apply `migrations/0013_tenant_memberships.sql` through the deployment's
migration job after the existing migrations. The migration is idempotent for
repeatable bootstrap/test environments. Production migrations remain
deployment-managed; the application must not create or alter schema at startup.

## Resolve identity

Pass `PostgresMembershipStore.resolve_identity` as the OIDC membership
resolver. The stored `user_id` is deliberately the OIDC `subject`, matching
the OIDC adapter's subject-binding invariant. Roles and publisher identity
come only from this table.

A subject with exactly one active membership resolves automatically. If it
has multiple active tenant memberships, resolution fails closed with
`AmbiguousMembershipError`; configure a trusted tenant selector and pass its
result as `tenant_id`. Never select the first membership or accept a tenant
selector from an untrusted request header.

## Provisioning and revocation

`provision_membership` and `revoke_membership` are repository-level
administrative primitives, not public API routes. Call them only from a
separately authenticated administrative control plane. Provisioning/reactivation
accepts only the supported roles: `member`, `viewer`, `publisher`,
`operator`, `tenant_admin`, and `platform_admin`.

Revocation is checked on every OIDC-authenticated request, so it takes effect
without waiting for token expiry. Re-provisioning an existing revoked row is
an explicit reactivation and role replacement.

## Database access boundary

This table is intentionally not tenant-RLS scoped because identity lookup
precedes tenant selection. Restrict SELECT/INSERT/UPDATE to a dedicated
authentication service role using deployment-managed GRANTs. Do not grant
this role broad access to browser execution data. Runtime browser workers
must not receive membership provisioning privileges. The repository does
not create database roles or grants automatically.

## Validation

The PostgreSQL integration test creates an isolated schema, applies the
migration twice, validates active lookup, role/publisher resolution, ambiguous
tenant rejection, revocation, and explicit reactivation. It uses a disposable
CI PostgreSQL service and never modifies production data.
