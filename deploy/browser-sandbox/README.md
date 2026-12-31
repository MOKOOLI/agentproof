# Disposable browser worker image

This directory provides a non-root Chromium-capable image base. It is **not**
a complete sandbox or a production-ready worker deployment. The repository
does not yet wire the trusted executor composition into a per-job container
launcher.

## Required deployment model

Use a disposable container or VM for each untrusted browser run. Do not run
multiple tenants' browser jobs in a shared long-lived browser container.
The worker/control plane must remain outside the browser sandbox and pass only
a short-lived, tenant-scoped job reference to the sandbox.

The current `IsolatedPlaywrightRuntimeFactory` still creates a fresh Chromium
process and non-persistent context per run, but does not itself create an OS
security boundary. This image is only a starting point for that boundary.

## Container runtime baseline

The orchestrator should apply all of the following (values are starting
limits and must be tuned with measured workloads):

- non-root UID/GID 10001 (already selected in this image)
- read-only root filesystem
- `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`
- Docker's default seccomp profile or a stricter reviewed profile; never use
  `seccomp=unconfined` or `privileged`
- memory limit (for example 1 GiB), CPU quota (for example 1 CPU), PID limit
  (for example 128), and bounded file descriptors
- bounded writable `/tmp` tmpfs and `/dev/shm`; no host paths, Docker socket,
  host PID/network namespace, devices, or persistent browser profile mounts
- one job per container/VM, hard wall-clock deadline, forced process/container
  termination after the grace period, and guaranteed cleanup
- no secrets in environment variables, command-line arguments, browser
  storage, screenshots, page text, queue messages, or audit events

## Network egress is a separate mandatory control

Do **not** treat Playwright route interception, hostname allowlists, or a
Docker bridge network as the network sandbox. A hostile page can attempt
requests from Chromium or a compromised process outside the application
request hook.

The deployment network must enforce default-deny egress at the host/CNI/firewall
layer. Permit only a dedicated egress gateway/proxy. That gateway must enforce
the exact per-run destination policy, resolve DNS itself, reject private,
loopback, link-local, multicast, and metadata-service destinations after DNS
resolution, revalidate redirects and every new connection, and defend against
DNS rebinding and alternate IP encodings. Block direct DNS, UDP/QUIC, and all
direct outbound routes from the browser workload. Do not allow the browser
container to reach the control-plane database or cloud metadata endpoints.

The proxy and firewall policy must be tested from inside the actual deployed
container/VM. A successful application-level unit test is not evidence of
network isolation.

## Example runtime constraints

The following is an illustrative fragment, not a runnable production command.
The network name must be backed by host firewall/CNI rules that permit only
the controlled egress gateway; creating a Docker network alone is insufficient.

```sh
docker run --rm \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --pids-limit=128 \
  --memory=1g \
  --cpus=1.0 \
  --shm-size=256m \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=128m \
  --network=agentproof-browser-egress \
  --user=10001:10001 \
  --ulimit nofile=4096:4096 \
  agentproof-browser-worker:<immutable-tag> <trusted-one-job-command>
```

The example intentionally omits credentials and a command: the trusted
one-job entrypoint and per-run launcher are not implemented yet. Do not copy
this fragment into production until the egress network and entrypoint are
implemented and tested.

## Release gate

Before enabling hosted execution, add and pass deployment-level tests proving:

1. the container runs as UID 10001 with a read-only root filesystem;
2. capabilities are dropped, privilege escalation is disabled, and resource
   limits are active;
3. no host files, sockets, metadata endpoints, control-plane database, or
   direct public egress are reachable;
4. only the approved proxy can be reached, including under redirects, DNS
   rebinding attempts, IPv4/IPv6 alternate forms, and browser-originated
   subresource requests;
5. timeout, cancellation, worker crash, and lease loss terminate Chromium and
   the entire per-job sandbox;
6. a fresh sandbox is created for every job and no state survives cleanup.

Until those tests and the per-job launcher exist, hosted browser execution
must remain disabled.


## Kubernetes deployment template

A Kubernetes per-job Pod and default-deny NetworkPolicy starting point is available in [`deploy/kubernetes/`](../kubernetes/README.md). It requires a deployment-owned launcher, an audited RuntimeClass, enforced CNI policy, a verified egress gateway, and external kill supervision. These manifests are not a complete sandbox and do not change the public-execution NO-GO decision.
