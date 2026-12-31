from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "kubernetes"


def _documents(name: str) -> list[dict[str, object]]:
    parsed = list(yaml.safe_load_all((DEPLOY / name).read_text(encoding="utf-8")))
    return [item for item in parsed if isinstance(item, dict)]


def test_browser_pod_template_has_hard_security_defaults() -> None:
    documents = _documents("browser-sandbox-pod.yaml")
    assert len(documents) == 1
    pod = documents[0]
    spec = pod["spec"]
    assert isinstance(spec, dict)
    assert spec["runtimeClassName"] == "gvisor"
    assert spec["automountServiceAccountToken"] is False
    assert spec["hostNetwork"] is False
    assert spec["hostPID"] is False
    assert spec["hostIPC"] is False

    security = spec["securityContext"]
    assert isinstance(security, dict)
    assert security["runAsNonRoot"] is True
    assert security["runAsUser"] == 10001
    assert security["runAsGroup"] == 10001
    assert security["seccompProfile"] == {"type": "RuntimeDefault"}

    containers = spec["containers"]
    assert isinstance(containers, list) and len(containers) == 1
    container = containers[0]
    assert isinstance(container, dict)
    container_security = container["securityContext"]
    assert isinstance(container_security, dict)
    assert container_security["allowPrivilegeEscalation"] is False
    assert container_security["privileged"] is False
    assert container_security["readOnlyRootFilesystem"] is True
    assert container_security["capabilities"] == {"drop": ["ALL"]}

    resources = container["resources"]
    assert isinstance(resources, dict)
    assert resources["limits"] == {
        "cpu": "1",
        "memory": "1Gi",
        "ephemeral-storage": "512Mi",
    }
    assert "REPLACE_WITH_VERIFIED_64_HEX_DIGEST" in str(container["image"])
    assert "@sha256:" in str(container["image"])
    assert container["imagePullPolicy"] == "IfNotPresent"
    assert container["command"] == ["/opt/agentproof/bin/one-job"]
    assert container["args"] == ["--capability-file", "/run/agentproof/capability"]
    assert container["env"] == [
        {"name": "HOME", "value": "/tmp/home"},
        {"name": "TMPDIR", "value": "/tmp"},
        {"name": "PLAYWRIGHT_BROWSERS_PATH", "value": "/ms-playwright"},
    ]
    mounts = container["volumeMounts"]
    assert isinstance(mounts, list)
    capability_mounts = [item for item in mounts if item["name"] == "capability"]
    assert capability_mounts == [
        {"name": "capability", "mountPath": "/run/agentproof", "readOnly": True}
    ]
    volumes = spec["volumes"]
    assert isinstance(volumes, list)
    capability_volumes = [item for item in volumes if item["name"] == "capability"]
    assert len(capability_volumes) == 1
    assert capability_volumes[0]["secret"]["defaultMode"] == 0o400
    assert capability_volumes[0]["secret"]["secretName"] == "REPLACE_WITH_PER_RUN_SECRET_NAME"
    assert all("hostPath" not in item for item in volumes)
    assert all(item.get("name") != "host-root" for item in volumes)
    assert spec["enableServiceLinks"] is False
    assert spec["restartPolicy"] == "Never"
    assert spec["terminationGracePeriodSeconds"] <= 5


def test_browser_network_policy_is_default_deny_with_gateway_exception() -> None:
    documents = _documents("browser-sandbox-network-policy.yaml")
    assert len(documents) == 2
    default_deny, gateway_only = documents

    deny_spec = default_deny["spec"]
    assert isinstance(deny_spec, dict)
    assert deny_spec["policyTypes"] == ["Ingress", "Egress"]
    assert deny_spec["ingress"] == []
    assert deny_spec["egress"] == []

    allow_spec = gateway_only["spec"]
    assert isinstance(allow_spec, dict)
    assert allow_spec["policyTypes"] == ["Egress"]
    rules = allow_spec["egress"]
    assert isinstance(rules, list) and len(rules) == 1
    rule = rules[0]
    assert isinstance(rule, dict)
    assert rule["ports"] == [{"protocol": "TCP", "port": 3128}]
    peers = rule["to"]
    assert isinstance(peers, list) and len(peers) == 1
    peer = peers[0]
    assert isinstance(peer, dict)
    assert peer["namespaceSelector"]["matchLabels"] == {
        "agentproof.io/network-zone": "egress"
    }
    assert peer["podSelector"]["matchLabels"] == {
        "agentproof.io/role": "egress-gateway"
    }


def test_egress_gateway_accepts_only_sandbox_ingress_on_proxy_port() -> None:
    documents = _documents("egress-gateway-network-policy.yaml")
    assert len(documents) == 1
    policy = documents[0]
    spec = policy["spec"]
    assert isinstance(spec, dict)
    assert spec["policyTypes"] == ["Ingress"]
    assert spec["podSelector"]["matchLabels"] == {
        "agentproof.io/role": "egress-gateway"
    }
    rules = spec["ingress"]
    assert isinstance(rules, list) and len(rules) == 1
    rule = rules[0]
    assert rule["ports"] == [{"protocol": "TCP", "port": 3128}]
    peer = rule["from"][0]
    assert peer["namespaceSelector"]["matchLabels"] == {
        "agentproof.io/network-zone": "browser-sandboxes"
    }
    assert peer["podSelector"]["matchLabels"] == {
        "agentproof.io/run-sandbox": "true"
    }


def test_egress_gateway_egress_is_limited_to_dns_and_public_web() -> None:
    documents = _documents("egress-gateway-egress-network-policy.yaml")
    assert len(documents) == 1
    policy = documents[0]
    spec = policy["spec"]
    assert isinstance(spec, dict)
    assert spec["policyTypes"] == ["Egress"]
    assert spec["podSelector"]["matchLabels"] == {
        "agentproof.io/role": "egress-gateway"
    }
    rules = spec["egress"]
    assert isinstance(rules, list) and len(rules) == 2

    dns_rule, public_web_rule = rules
    assert dns_rule["ports"] == [
        {"protocol": "UDP", "port": 53},
        {"protocol": "TCP", "port": 53},
    ]
    dns_peer = dns_rule["to"][0]
    assert dns_peer["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "kube-system"
    }
    assert dns_peer["podSelector"]["matchLabels"] == {"k8s-app": "kube-dns"}

    assert public_web_rule["ports"] == [
        {"protocol": "TCP", "port": 80},
        {"protocol": "TCP", "port": 443},
    ]
    peers = public_web_rule["to"]
    assert len(peers) == 2
    ipv4 = next(peer["ipBlock"] for peer in peers if peer["ipBlock"]["cidr"] == "0.0.0.0/0")
    ipv6 = next(peer["ipBlock"] for peer in peers if peer["ipBlock"]["cidr"] == "::/0")
    for blocked in (
        "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    ):
        assert blocked in ipv4["except"]
    for blocked in ("::1/128", "fc00::/7", "fe80::/10", "ff00::/8"):
        assert blocked in ipv6["except"]



def test_pod_namespace_and_labels_match_network_policy_contract() -> None:
    pod = _documents("browser-sandbox-pod.yaml")[0]
    metadata = pod["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["labels"]["agentproof.io/run-sandbox"] == "true"

    sandbox_policies = _documents("browser-sandbox-network-policy.yaml")
    assert all(item["metadata"]["namespace"] == "agentproof-sandboxes" for item in sandbox_policies)
    for policy in sandbox_policies:
        selector = policy["spec"]["podSelector"]["matchLabels"]
        assert selector == {"agentproof.io/run-sandbox": "true"}

    gateway_ingress = _documents("egress-gateway-network-policy.yaml")[0]
    gateway_egress = _documents("egress-gateway-egress-network-policy.yaml")[0]
    assert gateway_ingress["metadata"]["namespace"] == "agentproof-egress"
    assert gateway_egress["metadata"]["namespace"] == "agentproof-egress"
    assert gateway_ingress["spec"]["podSelector"] == gateway_egress["spec"]["podSelector"]


def test_gateway_egress_policy_blocks_metadata_and_special_use_ranges() -> None:
    policy = _documents("egress-gateway-egress-network-policy.yaml")[0]
    rules = policy["spec"]["egress"]
    assert len(rules) == 2
    dns, web = rules
    assert {item["protocol"] for item in dns["ports"]} == {"UDP", "TCP"}
    assert all(item["port"] == 53 for item in dns["ports"])
    assert {item["port"] for item in web["ports"]} == {80, 443}
    assert all(item["protocol"] == "TCP" for item in web["ports"])

    ipv4 = next(peer["ipBlock"] for peer in web["to"] if peer["ipBlock"]["cidr"] == "0.0.0.0/0")
    ipv6 = next(peer["ipBlock"] for peer in web["to"] if peer["ipBlock"]["cidr"] == "::/0")
    assert "169.254.0.0/16" in ipv4["except"]  # includes cloud metadata addresses
    assert "100.64.0.0/10" in ipv4["except"]  # shared address space
    assert "127.0.0.0/8" in ipv4["except"]
    assert "fc00::/7" in ipv6["except"]
    assert "fe80::/10" in ipv6["except"]
    assert "ff00::/8" in ipv6["except"]


def test_namespaces_enforce_restricted_pod_security_and_network_labels() -> None:
    documents = _documents("namespaces.yaml")
    assert len(documents) == 2
    namespaces = {item["metadata"]["name"]: item for item in documents}
    sandbox = namespaces["agentproof-sandboxes"]["metadata"]["labels"]
    gateway = namespaces["agentproof-egress"]["metadata"]["labels"]
    assert sandbox["agentproof.io/network-zone"] == "browser-sandboxes"
    assert gateway["agentproof.io/network-zone"] == "egress"
    for labels in (sandbox, gateway):
        assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
        assert labels["pod-security.kubernetes.io/audit"] == "restricted"
        assert labels["pod-security.kubernetes.io/warn"] == "restricted"


def test_sandbox_resource_quota_and_limit_range_are_bounded() -> None:
    documents = _documents("browser-sandbox-quota.yaml")
    assert len(documents) == 2
    quota, limit_range = documents
    assert quota["kind"] == "ResourceQuota"
    assert quota["metadata"]["namespace"] == "agentproof-sandboxes"
    assert quota["spec"]["hard"] == {
        "pods": "50",
        "requests.cpu": "25",
        "requests.memory": "25Gi",
        "requests.ephemeral-storage": "12Gi",
        "limits.cpu": "50",
        "limits.memory": "50Gi",
        "limits.ephemeral-storage": "25Gi",
    }
    assert limit_range["kind"] == "LimitRange"
    assert limit_range["metadata"]["namespace"] == "agentproof-sandboxes"
    container_limit = limit_range["spec"]["limits"][0]
    assert container_limit["type"] == "Container"
    assert container_limit["min"]["cpu"] == "100m"
    assert container_limit["max"]["cpu"] == "2"
    assert container_limit["max"]["memory"] == "2Gi"
    assert container_limit["max"]["ephemeral-storage"] == "1Gi"


def test_kustomize_base_applies_only_deployment_owned_policy_resources() -> None:
    manifest = yaml.safe_load(
        (DEPLOY / "kustomization.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(manifest, dict)
    assert manifest["apiVersion"] == "kustomize.config.k8s.io/v1beta1"
    resources = manifest["resources"]
    assert resources == [
        "namespaces.yaml",
        "browser-sandbox-quota.yaml",
        "browser-sandbox-network-policy.yaml",
        "egress-gateway-network-policy.yaml",
        "egress-gateway-egress-network-policy.yaml",
    ]
    # The Pod manifest is a template containing per-run placeholders and must
    # never be applied as a shared, static Pod.
    assert "browser-sandbox-pod.yaml" not in resources
