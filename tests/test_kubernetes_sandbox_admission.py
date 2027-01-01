from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "deploy" / "kubernetes" / "browser-sandbox-admission-policy.yaml"


def test_browser_sandbox_admission_policy_fails_closed() -> None:
    documents = list(yaml.safe_load_all(POLICY_PATH.read_text(encoding="utf-8")))
    assert len(documents) == 2
    policy, binding = documents

    assert policy["kind"] == "ValidatingAdmissionPolicy"
    assert policy["apiVersion"] == "admissionregistration.k8s.io/v1"
    assert policy["spec"]["failurePolicy"] == "Fail"
    constraints = policy["spec"]["matchConstraints"]
    assert constraints["namespaceSelector"]["matchLabels"] == {
        "agentproof.io/network-zone": "browser-sandboxes"
    }
    assert constraints["resourceRules"] == [{
        "apiGroups": [""],
        "apiVersions": ["v1"],
        "operations": ["CREATE", "UPDATE"],
        "resources": ["pods"],
    }]

    expressions = [item["expression"] for item in policy["spec"]["validations"]]
    required_fragments = (
        "runtimeClassName == 'gvisor'",
        "automountServiceAccountToken == false",
        "!object.spec.hostNetwork",
        "runAsNonRoot == true",
        "runAsUser == 10001",
        "containers.size() == 1",
        "initContainers.size() == 0",
        "ephemeralContainers.size() == 0",
        "imagePullSecrets.size() == 0",
        "volumes.size() == 3",
        "!has(c.envFrom)",
        "c.volumeMounts.size() == 3",
        "image.matches('^.+@sha256:",
        "allowPrivilegeEscalation == false",
        "readOnlyRootFilesystem == true",
        "capabilities.drop == ['ALL']",
        "!has(v.hostPath)",
    )
    for fragment in required_fragments:
        assert any(fragment in expression for expression in expressions)

    assert binding["kind"] == "ValidatingAdmissionPolicyBinding"
    assert binding["spec"]["policyName"] == "agentproof-browser-sandbox"
    assert binding["spec"]["validationActions"] == ["Deny"]
