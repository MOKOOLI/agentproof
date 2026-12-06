"""AgentProof: policy enforcement primitives for AI agent tool calls."""
from agentproof.approvals import (
    ApprovalGrant,
    ApprovalManager,
    ApprovalReceipt,
    ApprovalStore,
    InMemoryApprovalStore,
)
from agentproof.audit import AuditEvent, AuditLog
from agentproof.engine import AgentProof
from agentproof.middleware import EnforcementResult, authorize_and_execute
from agentproof.models import Decision, DecisionStatus, Principal, ToolAction
from agentproof.policy import Policy, PolicyRule, RuleEffect
from agentproof.sqlite_store import SQLiteApprovalStore
from agentproof.approver import (
    ApproverIdentity,
    AuthenticatedApprovalService,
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
    "InMemoryApprovalStore",
    "Policy",
    "PolicyRule",
    "Principal",
    "RuleEffect",
    "SQLiteApprovalStore",
    "ToolAction",
    "authorize_and_execute",
]
__version__ = "0.1.0"
