# Browser egress gateway contract

**Status:** design contract only. No proxy implementation or production network isolation is claimed by this document.

## Security objective

A browser job must not have a direct route to the public internet, private networks, the control plane, or cloud metadata. Its only permitted network path is a dedicated egress gateway that makes a fresh destination decision for every connection.

Application-level Playwright routing is defense in depth, not the network boundary. The host firewall/CNI must enforce the boundary even if Chromium or the worker process is compromised.

## Trust boundaries

- **Control plane:** authenticates the tenant, creates a short-lived job capability, and remains unreachable from the browser network.
- **Browser sandbox:** receives only a job reference and narrowly scoped, short-lived proxy capability. It has no database credentials, cloud credentials, or reusable user secrets.
- **Egress gateway:** validates the capability and destination policy, performs DNS resolution itself, and is the only network component allowed to open destination connections.
- **Policy service:** provides the exact per-run manifest/tenant destination ceiling and current policy revision. The gateway fails closed if it cannot obtain authoritative policy.

## Required gateway behavior

1. Accept only authenticated browser-workload connections; reject missing, expired, replayed, wrong-tenant, or wrong-run capabilities.
2. Allow only HTTPS CONNECT destinations in the exact normalized hostname allowlist. Do not support arbitrary forward-proxy methods.
3. Normalize IDNA hostnames and ports; reject userinfo, malformed authority syntax, trailing-dot ambiguity, IP-literal destinations unless explicitly supported by policy, and non-HTTPS schemes.
4. Resolve A and AAAA records at the gateway. Reject the destination if any returned address is loopback, private, link-local, multicast, unspecified, reserved, or a cloud metadata/service range. Re-check the selected address at connection time.
5. Pin the validated resolved address for the connection. Do not re-resolve between validation and connect. Revalidate every new connection and every redirect-triggered connection.
6. Deny direct UDP, QUIC, DNS, DoH, and all egress paths that bypass the gateway. Enforce this outside the container with host firewall/CNI rules.
7. Apply per-run connection, byte, concurrency, and wall-clock budgets. Close all tunnels immediately when the capability expires, the run is cancelled, the lease is lost, or policy revision is revoked.
8. Emit bounded, redacted audit records: tenant/run IDs, normalized hostname, selected IP class (not raw sensitive URL path/query), policy revision, decision, byte counts, and reason code. Never log proxy credentials or page content.
9. Fail closed on resolver, policy, audit durability, or gateway health errors. No fallback to direct browser networking.

## Important HTTPS limitation

A plain HTTPS CONNECT proxy can authorize the tunnel destination hostname and resolved IP, but it cannot reliably enforce path-level URL policy or inspect encrypted HTTP redirects/subresources. The browser runtime must continue to enforce URL/action policy, while the network layer enforces host/IP reachability. If stronger URL-level enforcement is required, use a reviewed TLS-terminating inspection design with explicit certificate trust, privacy review, and strict secret handling; do not silently MITM user traffic.

## Adversarial acceptance tests

Run from inside the actual sandbox network namespace/container, not just from unit tests:

- public allowlisted HTTPS succeeds through the proxy;
- non-allowlisted host, arbitrary port, plain HTTP, IP literal, malformed authority, and userinfo are denied;
- localhost, RFC1918, loopback, link-local, IPv6 ULA, IPv4-mapped IPv6, multicast, unspecified, and metadata IPs are denied;
- DNS answers containing both public and prohibited addresses are denied;
- DNS rebinding and answer changes cannot alter the pinned connection target;
- redirects and page subresources cannot escape the hostname allowlist;
- direct DNS, UDP/QUIC, direct TCP, control-plane, database, and metadata access fail;
- expiry, cancellation, lease loss, policy revision change, and gateway failure terminate active tunnels;
- logs contain no proxy token, URL query, fragment, credentials, or page body.

A passing application unit test is not proof of network isolation. Hosted browser execution remains disabled until the launcher, firewall/CNI policy, gateway, and deployment-level tests are implemented and verified.