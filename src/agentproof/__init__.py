"""AgentProof: policy enforcement primitives for AI agent tool calls."""
from agentproof.approvals import (
    ApprovalGrant,
    ApprovalManager,
    ApprovalReceipt,
    ApprovalStore,
    InMemoryApprovalStore,
)
from agentproof.audit import AuditEvent, AuditLog
from agentproof.engine import AgentProof, evaluate_policy
from agentproof.execution_evidence import ExecutionEvidence, create_execution_evidence
from agentproof.middleware import EnforcementResult, authorize_and_execute
from agentproof.models import Decision, DecisionStatus, Principal, ToolAction
from agentproof.policy import Policy, PolicyRule, RuleEffect
from agentproof.sqlite_store import SQLiteApprovalStore
from agentproof.signed_receipts import (
    SignedApprovalReceipt,
    sign_approval_receipt,
    verify_signed_approval_receipt,
)
from agentproof.postgres_store import PostgresApprovalStore
from agentproof.approver import ApproverIdentity, AuthenticatedApprovalService
from agentproof.simulation import (
    PolicyChange,
    PolicySimulationReport,
    simulate_policy_change,
)

__all__ = [
    "AgentProof",
    "ApprovalGrant",
    "ApprovalManager",
    "ApprovalReceipt",
    "ApprovalStore",
    "ApproverIdentity",
    "AuthenticatedApprovalService",
    "AuditEvent",
    "AuditLog",
    "Decision",
    "DecisionStatus",
    "EnforcementResult",
    "ExecutionEvidence",
    "InMemoryApprovalStore",
    "Policy",
    "PolicyChange",
    "PolicyRule",
    "PolicySimulationReport",
    "PostgresApprovalStore",
    "Principal",
    "RuleEffect",
    "SQLiteApprovalStore",
    "SignedApprovalReceipt",
    "sign_approval_receipt",
    "verify_signed_approval_receipt",
    "ToolAction",
    "authorize_and_execute",
    "create_execution_evidence",
    "evaluate_policy",
    "simulate_policy_change",
]
__version__ = "0.1.0"
