# Kubernetes per-job browser sandbox contract

These manifests are a hardened starting point for a deployment-owned launcher.
They do **not** make AgentProof production-ready by themselves and are not
mounted or invoked by the library today.

## Required deployment wiring

1. Run one disposable Pod per browser run. Generate a unique name, bind it to
   one tenant/run, and delete it after success, failure, cancellation, lease
   loss, or timeout. Never reuse a Pod across jobs.
2. Require the configured sandbox RuntimeClass (the example uses `gvisor`).
   If the RuntimeClass is missing or admission rejects it, fail the job. Never
   retry without the runtime class or weaken the security context.
3. Replace the example image with a verified immutable digest. Validate the
   image signature/provenance in the deployment pipeline. The command must be
   a fixed deployment-owned one-job entrypoint; job plans cannot supply a
   command, image, volume, environment variable, or runtime option.
4. Create a unique, short-lived, read-only capability secret for the run.
   Mount only that file; do not put credentials in environment variables,
   command arguments, logs, or artifacts. Delete the Secret with the Pod.
5. Apply the browser ingress/egress policies and both gateway policies. Verify
   that the cluster CNI enforces all of them. The browser may connect only to
   the dedicated gateway on TCP/3128. The gateway policy permits only the
   designated cluster DNS resolver and public TCP/80,443, with special-use
   address ranges excluded. The proxy must still validate every resolved IP,
   redirect, and reconnect; NetworkPolicy alone cannot stop DNS rebinding.
6. Configure an external supervisor deadline. On cancellation or timeout,
   terminate the Pod, wait only a bounded grace period, force-delete it, and
   verify that the container and network namespace are gone.
7. Keep the control plane, queue, database, metadata service, and egress
   gateway credentials outside the browser Pod. The browser receives no
   Kubernetes service-account token and no host mounts/devices.

## Mandatory cluster admission and runtime checks

The Pod template sets non-root UID/GID 10001, RuntimeDefault seccomp,
no privilege escalation, no capabilities, read-only root filesystem,
bounded CPU/memory/ephemeral storage, bounded tmpfs, no host namespaces, and
no service-account token. Enforce equivalent restrictions in admission policy
(e.g. ValidatingAdmissionPolicy or Gatekeeper/Kyverno) so a future launcher
cannot accidentally omit them.

The RuntimeClass is a hard requirement. Confirm its handler is backed by an
audited sandbox runtime and that node configuration, kernel, and runtime
versions are patched. A Kubernetes NetworkPolicy is only as strong as the CNI
implementation and its configuration. The gateway egress policy is defense in
depth: confirm the CNI's IPv4/IPv6 IPBlock behavior and DNS selector semantics
for the actual cluster. Verify policy enforcement from inside a real sandbox
and gateway; do not infer it from successful manifest application. The gateway
must reject loopback, private, link-local, multicast, shared, reserved, and
metadata IPs after every resolution and before every connection.

## Required adversarial deployment tests

Run these tests from inside a disposable browser Pod in a staging cluster:

- direct IPv4/IPv6 TCP to public addresses is blocked from the browser Pod;
- the gateway cannot connect to private, link-local, metadata, multicast, or
  reserved destinations even when a hostname resolves or redirects there;
- UDP, QUIC, DNS (UDP/TCP 53), and arbitrary ports are blocked;
- only the designated gateway address and TCP/3128 are reachable;
- loopback, RFC1918, link-local, multicast, IPv4-mapped IPv6, and cloud
  metadata destinations cannot be reached through the gateway;
- redirect chains and DNS rebinding cannot escape the per-run destination
  policy; the gateway re-resolves and validates every connection;
- the Pod cannot access the Kubernetes API, control plane, queue, database,
  node services, host paths, or metadata endpoints;
- CPU, memory, PID, storage, and wall-clock limits are actually enforced;
- cancellation, worker death, and lease loss remove the entire Pod and its
  temporary Secret within the documented deadline;
- two sequential runs receive distinct Pods and no browser state, files,
  cookies, cache, or credentials survive between them.

Record cluster version, CNI and version, RuntimeClass handler, image digest,
admission policy revision, test output, and cleanup latency with each release
candidate. A manifest diff or unit test is not deployment evidence.

## Fail-closed rule

Do not enable hosted browser execution unless the deployment has a verified
per-job launcher, enforced network isolation, egress gateway integration,
external kill supervision, and passing adversarial tests. If the RuntimeClass,
NetworkPolicy enforcement, gateway, or supervisor is unavailable, refuse to
start the browser job. Keep the public service NO-GO until the production
readiness gates are independently evidenced.


## Namespace and selector contract

Create the two namespaces as deployment-owned resources before applying these
policies. The sandbox namespace must be labelled
`agentproof.io/network-zone=browser-sandboxes`; the gateway namespace must be
labelled `agentproof.io/network-zone=egress`. The sandbox Pod template carries
`agentproof.io/run-sandbox=true`; gateway Pods must carry
`agentproof.io/role=egress-gateway`. These labels are security selectors, not
decorative metadata: a typo or missing label can leave a policy unmatched.
Restrict who can create, mutate, or remove these namespaces and labels with
Kubernetes RBAC and admission policy. Do not let tenant identities or job
payloads set them.

The gateway egress NetworkPolicy is intentionally limited to the designated
cluster DNS pods and TCP/80,443 destinations outside the listed IPv4/IPv6
special-use ranges. It is only a coarse network-layer backstop: the list is
not a substitute for a maintained IANA special-purpose address registry, and
NetworkPolicy behavior for IPBlocks, service translation, and IPv6 varies by
CNI. The gateway must independently deny all non-global-unicast destinations
using a maintained IP classification library, resolve and pin destinations
itself, and repeat validation after redirects and before each new connection.
Test the effective policy from the actual cluster; never infer enforcement
from these YAML files alone.


## Namespace security and aggregate resource bounds

Apply `namespaces.yaml` before the NetworkPolicies. Both namespaces enable
Pod Security Admission in `restricted` enforce, audit, and warn modes. The
sandbox namespace also carries the exact network-zone label selected by the
gateway policies. Namespace creation and label mutation must be restricted to
deployment administrators; a tenant or job must never be able to relabel a
namespace or create workloads in the gateway namespace.

Apply `browser-sandbox-quota.yaml` to bound aggregate sandbox Pod count,
CPU, memory, and ephemeral storage. The values are conservative starting
points, not capacity guarantees; tune them with measured browser workloads.
The LimitRange caps per-container resources even if a future launcher submits
a malformed Pod. Tenant-specific concurrency and usage quotas still belong
in the trusted control plane and must be enforced before Pod creation.


## Applying the static policy base

The Kustomize base includes namespace security labels, aggregate resource
bounds, and the sandbox/gateway NetworkPolicies:

```sh
kubectl apply -k deploy/kubernetes/
```

This deliberately does **not** apply `browser-sandbox-pod.yaml`: it contains
a placeholder image digest and a per-run Secret name and is input to the
future trusted launcher only. The Kustomize base also does not deploy an
egress proxy or launcher. Verify that the gateway is deployed and healthy
before admitting any browser jobs; a missing gateway must cause execution to
fail closed, not trigger a direct-network fallback.


## Enforced admission guardrail (Kubernetes 1.30+)

The namespace Pod Security Admission labels are a baseline, but they do not
enforce every AgentProof-specific invariant. Kubernetes 1.30+ clusters can
additionally install `browser-sandbox-admission-policy.yaml`:

```sh
kubectl apply -f deploy/kubernetes/browser-sandbox-admission-policy.yaml
kubectl get validatingadmissionpolicy agentproof-browser-sandbox
kubectl get validatingadmissionpolicybinding agentproof-browser-sandbox
```

The policy is scoped to namespaces labelled
`agentproof.io/network-zone=browser-sandboxes`, rejects admission if its
evaluation fails, and uses the `Deny` action. It rejects mutable image tags,
non-approved commands, hostPath volumes, missing capability Secrets, and
security-context/resource-limit drift. Install only after confirming the
cluster supports `admissionregistration.k8s.io/v1`; test approved and
intentionally-invalid Pods in staging first.

This is defense in depth, not proof of runtime isolation. It does not replace
CNI enforcement tests, RuntimeClass verification, gateway destination checks,
or an external kill supervisor. The example Pod manifest intentionally keeps
its placeholder image digest and Secret name; a deployment-owned launcher must
supply a verified digest and a Secret named `agentproof-run-<run-id>`.


## Python per-job launcher adapter

`agentproof.kubernetes_sandbox.KubernetesSandboxLauncher` provides a
deployment-owned kubectl adapter for the fixed Pod template. Configure it
with a deployment-pinned image digest and the pre-created, pre-labelled
sandbox namespace. Supply only a trusted 128-bit run identifier and the
opaque capability bytes minted by the control plane:

```python
launcher = KubernetesSandboxLauncher(
    namespace="agentproof-browser-sandboxes",
    image_digest="registry.example/agentproof/browser@sha256:<64-lowercase-hex>",
    max_runtime_seconds=300,
)
result = launcher.execute(
    run_id=trusted_run_id_hex,
    capability=opaque_run_capability,
    cancelled=read_cancel_requested,
    lease_valid=check_worker_lease,
)
```

The adapter exposes both synchronous `execute()` and async-worker-safe `execute_async()`. The async form runs bounded kubectl calls off the event loop and, when cancelled (including after a lost queue lease), signals the lifecycle thread and waits for Pod/Secret cleanup before propagating cancellation. Use `execute_async()` from an asyncio worker executor. The adapter invokes kubectl without a shell, creates the per-run Secret before
the Pod, polls only Pod phase, and removes both objects on success, failure,
timeout, cancellation, and lease loss. Deletion is bounded, escalates to
force-delete if graceful deletion fails, and verifies that each object is
gone. It never fetches container logs or includes kubectl output in raised
errors, reducing accidental capability disclosure.

This is a concrete launcher adapter, but it is not enabled by the worker
composition automatically. Deployments must provide a least-privilege
kubeconfig, verify namespace labels, RuntimeClass, admission and CNI behavior,
and wire the trusted cancellation and lease callbacks. The Kubernetes RBAC
identity should be restricted to create/get/delete Pods and Secrets in the
single sandbox namespace; do not grant namespace, policy, deployment, or
cluster-admin permissions. Test against a disposable staging cluster before
enabling any hosted workload.
