# Execution evidence

AgentProof can represent a tool wrapper's observed execution outcome separately
from an authorization decision and from a consumed approval receipt.

## What the record means

`create_execution_evidence()` creates a normalized record containing:

- a canonical action digest and policy version;
- an `ALLOW` decision marker;
- a unique event ID and executor identifier;
- start and completion timestamps;
- an outcome (`succeeded` or `failed`);
- an optional SHA-256 digest of a successful result, or an exception type.

Do not put raw tool output, credentials, personal data, or exception messages in
this record. If a result digest is useful, compute it in the trusted host wrapper
from a deliberately selected, canonical, non-sensitive representation.

## Trust boundary — read carefully

An execution evidence record is an assertion by the component that creates it.
It is **not** remote attestation, cryptographic proof of a downstream side
effect, or proof that a third-party system durably committed a change. A wrapper
could be buggy or compromised, and an asynchronous operation may complete later.

The host integration must:

1. authorize the exact action immediately before execution;
2. call the executor only after an `ALLOW` decision;
3. create the evidence only after the executor returns or raises;
4. identify the trusted executor and protect its runtime and credentials;
5. persist and protect records using an independently controlled audit system.

The helper rejects `DENY` and `REQUIRE_APPROVAL` decisions. It does not itself
run the executor, re-evaluate policy, persist evidence, sign records, or provide
tamper-proof storage. Signed approval receipts remain a separate artifact:
they attest that a matching approval grant was consumed, not that a tool ran.

## Example

```python
from datetime import UTC, datetime

from agentproof import DecisionStatus
from agentproof.execution_evidence import create_execution_evidence

started = datetime.now(UTC)
result = trusted_executor(action)  # call only after a fresh ALLOW decision
completed = datetime.now(UTC)

evidence = create_execution_evidence(
    action,
    policy_version="policy-v12",
    decision=DecisionStatus.ALLOW,
    outcome="succeeded",
    executor_id="payments-service",
    started_at=started,
    completed_at=completed,
    # Optional: SHA-256 of a canonical, non-sensitive result summary.
    result_digest=result_summary_sha256,
)
audit_sink.append(evidence.to_dict())
```

For failures, create a `failed` record with a stable exception class name and
then re-raise the original exception in the host wrapper. Do not treat evidence
generation as a reason to suppress execution errors.
