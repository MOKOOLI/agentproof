# Marketplace agent manifest v1

An agent package must include an `agentproof.yaml` manifest. The manifest is
publisher-controlled input and is treated as untrusted data.

## Example

```yaml
schema_version: 1
slug: web-research
name: Web Research
version: 1.2.3
description: Read-only web research agent.
publisher_id: trusted-publisher
runtime: python3.12
entrypoint: agent.main:run
permissions:
  actions:
    - browser.read
    - browser.navigate
  domains:
    - www.example.com
    - docs.example.org
  data_access:
    - public_web
```

## Contract

- `schema_version` is exactly integer `1`.
- `slug` is lowercase and URL-safe.
- `version` follows semantic versioning.
- `publisher_id` is an immutable publisher identifier; the platform must
  verify it against the authenticated publisher account rather than trusting
  the value in this file.
- `runtime` is one of the explicitly supported runtime identifiers.
- `entrypoint` uses `module:callable` syntax. Validation does not import or
  execute the entrypoint.
- `permissions.actions`, `permissions.domains`, and
  `permissions.data_access` are explicit lists. Domain entries are exact
  hostnames: wildcards, schemes, ports, paths, and localhost are rejected.
- Unknown fields are rejected to prevent silent permission ambiguity.
- Duplicate permissions are rejected.

## Security boundary

Manifest validation is structural validation, not a trust score, malware scan,
or security certification. A valid manifest grants no permissions by itself.
The platform must bind the manifest to an authenticated publisher, pin an
immutable package version, calculate a package-level digest, run static and
sandboxed checks, display requested permissions, obtain installation consent,
and enforce every action through AgentProof policy at execution time.

The current Python helper computes a deterministic SHA-256 digest of the
canonical manifest only. It is not a digest of the complete package and must
not be used as package provenance evidence. A future registry must hash the
complete immutable artifact and sign the registry attestation.
