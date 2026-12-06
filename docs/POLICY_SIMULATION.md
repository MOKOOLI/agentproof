# Policy simulation

AgentProof can compare a current policy with a proposed policy against a caller-supplied corpus of representative `ToolAction` objects.

~~~python
from agentproof import Policy, simulate_policy_change

current = Policy.from_yaml("policies/current.yaml")
candidate = Policy.from_yaml("policies/candidate.yaml")
report = simulate_policy_change(current, candidate, actions)

for change in report.newly_allowed:
    print("NEW ALLOW", change.action.action, change.action.resource)
for change in report.newly_denied:
    print("NEW DENY", change.action.action, change.action.resource)
for change in report.approval_requirement_changes:
    print("APPROVAL CHANGE", change.action.action, change.action.resource)
~~~

## Semantics

- A status change is any transition among `ALLOW`, `DENY`, and `REQUIRE_APPROVAL`.
- Newly allowed means the old decision was not ALLOW and the proposed decision is ALLOW.
- Newly denied means the old decision was not DENY and the proposed decision is DENY.
- Approval requirement changes identify transitions into or out of REQUIRE_APPROVAL.
- The same matching and deny-overrides semantics as the runtime engine are used.
- Simulation does not execute tools, mutate either policy, or append audit events.

## Important limitations

Simulation is only as comprehensive as the action corpus provided by the caller. A small or biased corpus can miss dangerous cases. It does not prove that every production request, resource, role combination, or adversarial input has been covered. Treat newly allowed actions as security-sensitive and review them before deployment.

This is a deterministic comparison primitive, not a formal verification system or a substitute for integration and penetration testing.
