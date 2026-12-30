# Ephemeral Playwright runtime isolation

`IsolatedPlaywrightRuntimeFactory` is the first concrete browser lifecycle adapter for the trusted executor.

## Isolation guarantees in this adapter

- Each invocation starts a fresh Chromium browser process.
- Each invocation creates a fresh, non-persistent browser context and page.
- No persistent user-data directory, storage-state file, extension, or cookie jar is loaded.
- Downloads are disabled and service workers are blocked for the context.
- The context and browser process are closed when the async context exits, including when execution raises.
- The job tenant/run identity is checked against the authoritative run before Chromium is launched.
- The runtime builder must return a `PolicyGatedBrowserRuntime` bound to the exact page and tenant/run identity. `TrustedBrowserExecutor` separately verifies the pinned manifest-bound policy engine.

Example composition:

```python
from agentproof import IsolatedPlaywrightRuntimeFactory, TrustedBrowserExecutor

def build_runtime(job, run, manifest, page):
    # Construct the tenant policy and ManifestBoundAgentProof from the
    # pinned manifest permissions and the current tenant policy.
    # Return PolicyGatedBrowserRuntime(page, engine, ...)
    ...

runtime_factory = IsolatedPlaywrightRuntimeFactory(build_runtime)
executor = TrustedBrowserExecutor(
    run_store, registry, plan_store, runtime_factory
)
```

Install the optional browser dependency with `pip install 'agentproof[browser]'`.

## Security boundary and remaining deployment work

This adapter is a per-run lifecycle/isolation primitive, **not a complete hostile-web sandbox**.

- The injected runtime builder remains responsible for creating the current tenant policy and the `ManifestBoundAgentProof` permission ceiling. The trusted executor rejects a runtime that is not bound to the pinned manifest.
- The runtime's request interception enforces the declared exact HTTPS hostname allowlist for browser requests. It is not a network firewall and does not, by itself, guarantee protection against DNS rebinding, private-network routing, browser vulnerabilities, or every Chromium side channel.
- Hosted workers must additionally run Chromium in a hardened container/VM with an unprivileged user, seccomp/AppArmor or equivalent, resource limits, restricted filesystem, and infrastructure-level egress controls that deny loopback, link-local, private, and cloud metadata destinations unless explicitly and safely required.
- Do not mount host credentials, developer home directories, persistent browser profiles, Docker sockets, or unrelated tenant data into the worker.
- Marketplace package artifacts remain inert data; this factory does not import or execute publisher code.
- The local LinkedIn proof of concept intentionally uses a user-managed persistent profile and is separate from this hosted per-run isolation factory.

A successful unit test of this adapter does not constitute a security certification or a production deployment approval.