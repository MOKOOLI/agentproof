from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_outbox import PostgresBrowserOutboxDispatcher
from agentproof.browser_queue import PostgresBrowserJobQueue
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_browser_plans import PostgresBrowserPlanStore
from agentproof.browser_worker import BrowserStep
from agentproof.postgres_browser_approvals import PostgresBrowserApprovalStore
from agentproof.postgres_browser_resume import PostgresBrowserApprovalResumeStore
from agentproof.browser_runs import BrowserRunStatus
from agentproof.egress_policy import EgressPolicyError, EgressTarget, GatewayCapability
from agentproof.postgres_egress_capabilities import PostgresEgressCapabilityStore
from agentproof.approval_gate import (
    ApprovalBinding,
    CurrentBrowserAction,
    validate_approved_browser_action,
)
from agentproof.models import Decision, DecisionStatus

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")

MIGRATION = (
    Path(__file__).parents[1] / "migrations" / "0001_browser_control_plane.sql"
)


def test_browser_control_plane_migration_is_idempotent_and_outbox_is_atomic() -> None:
    assert DSN is not None
    schema = f"agentproof_migration_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        migration_sql = MIGRATION.read_text(encoding="utf-8")
        approval_binding_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0004_browser_approval_binding.sql"
        ).read_text(encoding="utf-8")
        resume_attempts_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0005_browser_resume_attempts.sql"
        ).read_text(encoding="utf-8")
        resume_lease_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0007_browser_resume_lease_binding.sql"
        ).read_text(encoding="utf-8")
        browser_plans_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0003_browser_plans.sql"
        ).read_text(encoding="utf-8")
        resume_cursor_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0008_browser_resume_cursors.sql"
        ).read_text(encoding="utf-8")
        resume_execution_grants_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0009_browser_resume_execution_grants.sql"
        ).read_text(encoding="utf-8")
        resume_paused_attempts_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0010_browser_resume_paused_attempts.sql"
        ).read_text(encoding="utf-8")
        egress_capability_migration = (
            Path(__file__).parents[1]
            / "migrations"
            / "0011_egress_capability_nonces.sql"
        ).read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration_sql)
                cursor.execute(migration_sql)
                cursor.execute(browser_plans_migration)
                cursor.execute(browser_plans_migration)
                cursor.execute(approval_binding_migration)
                cursor.execute(approval_binding_migration)
                cursor.execute(resume_attempts_migration)
                cursor.execute(resume_attempts_migration)
                cursor.execute(resume_lease_migration)
                cursor.execute(resume_lease_migration)
                cursor.execute(resume_cursor_migration)
                cursor.execute(resume_cursor_migration)
                cursor.execute(resume_execution_grants_migration)
                cursor.execute(resume_execution_grants_migration)
                cursor.execute(resume_paused_attempts_migration)
                cursor.execute(resume_paused_attempts_migration)
                cursor.execute(egress_capability_migration)
                cursor.execute(egress_capability_migration)
                cursor.execute("SELECT to_regclass('agentproof_browser_jobs')")
                assert cursor.fetchone()[0] is not None
                queue_attempt_migration = (
                    Path(__file__).parents[1]
                    / "migrations"
                    / "0006_attempt_aware_browser_jobs.sql"
                ).read_text(encoding="utf-8")
                cursor.execute(queue_attempt_migration)
                cursor.execute(queue_attempt_migration)

        run_store = PostgresBrowserRunStore(scoped_dsn)
        run_a = run_store.create_run(
            "tenant-a", "user-1", "research", "1.0.0", max_actions=2
        )
        run_b = run_store.create_run("tenant-b", "user-2", "research", "1.0.0")
        assert run_a.status is BrowserRunStatus.QUEUED
        assert run_b.status is BrowserRunStatus.QUEUED

        dispatcher = PostgresBrowserOutboxDispatcher(scoped_dsn)
        # A queued run is not dispatched until its immutable plan exists.
        assert dispatcher.dispatch_pending("tenant-a") == 0

        # Egress capabilities are consumed once in the durable tenant ledger.
        egress_target = EgressTarget.from_resolution(
            "www.example.com",
            ["8.8.8.8"],
            allowed_hosts=["www.example.com"],
        )
        egress_capability = GatewayCapability.issue(
            signing_key=b"e" * 32,
            tenant_id="tenant-a",
            run_id=run_a.run_id,
            policy_revision="policy-1",
            target=egress_target,
        )
        egress_store = PostgresEgressCapabilityStore(run_store)
        egress_store.consume(
            egress_capability,
            signing_key=b"e" * 32,
            tenant_id="tenant-a",
            run_id=run_a.run_id,
            policy_revision="policy-1",
        )
        with pytest.raises(EgressPolicyError, match="already been consumed"):
            egress_store.consume(
                egress_capability,
                signing_key=b"e" * 32,
                tenant_id="tenant-a",
                run_id=run_a.run_id,
                policy_revision="policy-1",
            )

        # Two simultaneous consumers must not both obtain the same capability.
        concurrent_capability = GatewayCapability.issue(
            signing_key=b"e" * 32,
            tenant_id="tenant-a",
            run_id=run_a.run_id,
            policy_revision="policy-1",
            target=egress_target,
        )
        start_barrier = Barrier(2)

        def consume_concurrently() -> str:
            start_barrier.wait(timeout=5)
            try:
                egress_store.consume(
                    concurrent_capability,
                    signing_key=b"e" * 32,
                    tenant_id="tenant-a",
                    run_id=run_a.run_id,
                    policy_revision="policy-1",
                )
            except EgressPolicyError:
                return "rejected"
            return "consumed"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: consume_concurrently(), range(2)))
        assert sorted(outcomes) == ["consumed", "rejected"]
        assert run_store.get_run("tenant-b", run_a.run_id) is None
        assert len(run_store.list_runs("tenant-a", created_by="user-1")) == 1

        plan_store = PostgresBrowserPlanStore(scoped_dsn)
        plan = plan_store.save_plan(
            "tenant-a",
            run_a.run_id,
            (BrowserStep("navigate", "https://example.com/"),),
            authenticated_user_id="user-1",
            expected_manifest_digest="b" * 64,
        )
        running = run_store.transition("tenant-a", run_a.run_id, BrowserRunStatus.RUNNING)
        assert running.status is BrowserRunStatus.RUNNING
        run_store.append_event(
            "tenant-a", run_a.run_id, "worker.step_started",
            {"index": 0, "action": "navigate"},
        )
        awaiting = run_store.pause_for_approval(
            "tenant-a", run_a.run_id,
            {
                "index": 0, "action": "browser.navigate", "resource": "example.com",
                "plan_digest": plan.plan_digest, "manifest_digest": "b" * 64,
                "policy_revision": "c" * 64,
            },
        )
        assert awaiting.status is BrowserRunStatus.AWAITING_APPROVAL
        approval_store = PostgresBrowserApprovalStore(run_store)
        approval = approval_store.request(
            "tenant-a", run_a.run_id, "user-1",
            step_index=0, action="browser.navigate", resource="example.com",
        )
        duplicate = approval_store.request(
            "tenant-a", run_a.run_id, "user-1",
            step_index=0, action="browser.navigate", resource="example.com",
        )
        assert duplicate.approval_id == approval.approval_id
        assert approval.plan_digest == plan.plan_digest
        assert approval.manifest_digest == "b" * 64
        assert approval.policy_revision == "c" * 64
        with pytest.raises(PermissionError):
            approval_store.decide(
                "tenant-a", approval.approval_id, "user-1",
                decision="approved", expected_request_digest=approval.request_digest,
            )
        decided = approval_store.decide(
            "tenant-a", approval.approval_id, "admin-1",
            decision="approved", expected_request_digest=approval.request_digest,
        )
        assert decided.status == "approved"
        resume_store = PostgresBrowserApprovalResumeStore(run_store, plan_store=plan_store)
        with pytest.raises(ValueError, match="digest"):
            resume_store.consume_approved(
                "tenant-a", approval.approval_id, "admin-2",
                expected_request_digest="0" * 64,
            )
        with pytest.raises(PermissionError):
            resume_store.consume_approved(
                "tenant-a", approval.approval_id, "user-1",
                expected_request_digest=approval.request_digest,
            )
        resumed = resume_store.consume_approved(
            "tenant-a", approval.approval_id, "admin-2",
            expected_request_digest=approval.request_digest,
        )
        assert resumed.status == "queued"
        assert resumed.step_index == 0
        assert resumed.plan_digest == plan.plan_digest
        duplicate_resume = resume_store.consume_approved(
            "tenant-a", approval.approval_id, "admin-2",
            expected_request_digest=approval.request_digest,
        )
        assert duplicate_resume.attempt_id == resumed.attempt_id
        queued = run_store.get_run("tenant-a", run_a.run_id)
        assert queued is not None and queued.status is BrowserRunStatus.QUEUED
        with run_store._tenant_connection("tenant-a") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM agentproof_browser_resume_outbox "
                    "WHERE tenant_id = %s AND attempt_id = %s AND status = 'pending'",
                    ("tenant-a", resumed.attempt_id),
                )
                assert cursor.fetchone()[0] == 1
        assert approval_store.get("tenant-b", approval.approval_id) is None

        assert dispatcher.dispatch_pending("tenant-a") == 2
        assert dispatcher.dispatch_pending("tenant-a") == 0

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT tenant_id, run_id, status, job_kind, attempt_id
                    FROM agentproof_browser_jobs
                    ORDER BY job_kind
                    """
                )
                jobs = cursor.fetchall()
                assert len(jobs) == 2
                assert ("tenant-a", run_a.run_id, "pending", "run", None) in jobs
                assert (
                    "tenant-a", run_a.run_id, "pending", "resume", resumed.attempt_id
                ) in jobs
        queue = PostgresBrowserJobQueue(scoped_dsn)
        resume_job = queue.get_resume("tenant-a", resumed.attempt_id)
        assert resume_job is not None
        assert resume_job.job_kind == "resume"
        assert resume_job.attempt_id == resumed.attempt_id
        duplicate_resume_job = queue.enqueue_resume(
            "tenant-a", run_a.run_id, resumed.attempt_id
        )
        assert duplicate_resume_job.job_id == resume_job.job_id
        assert queue.enqueue("tenant-a", run_a.run_id).job_kind == "run"
        # A resume attempt can only be claimed using the exact active queue lease.
        first_claim = queue.claim("resume-worker")
        second_claim = queue.claim("resume-worker")
        claimed_job = (
            first_claim
            if first_claim is not None and first_claim.job_kind == "resume"
            else second_claim
        )
        assert claimed_job is not None and claimed_job.job_kind == "resume"
        assert claimed_job.attempt_id == resumed.attempt_id
        assert claimed_job.lease_token is not None
        claimed_attempt = resume_store.claim_for_lease(
            "tenant-a", resumed.attempt_id, claimed_job.job_id,
            "resume-worker", claimed_job.lease_token,
        )
        assert claimed_attempt.status == "claimed"
        assert claimed_attempt.lease_owner == "resume-worker"
        assert claimed_attempt.lease_token == claimed_job.lease_token
        assert resume_store.assert_active_lease(
            "tenant-a", resumed.attempt_id, claimed_job.job_id,
            "resume-worker", claimed_job.lease_token,
        )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_browser_resume_attempts "
                    "SET lease_expires_at = NOW() - INTERVAL '1 second' "
                    "WHERE tenant_id = %s AND attempt_id = %s",
                    ("tenant-a", resumed.attempt_id),
                )
        with pytest.raises(PermissionError, match="attempt lease is expired"):
            resume_store.assert_active_lease(
                "tenant-a", resumed.attempt_id, claimed_job.job_id,
                "resume-worker", claimed_job.lease_token,
            )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_browser_resume_attempts "
                    "SET lease_expires_at = (SELECT lease_expires_at "
                    "FROM agentproof_browser_jobs WHERE job_id = %s) "
                    "WHERE tenant_id = %s AND attempt_id = %s",
                    (claimed_job.job_id, "tenant-a", resumed.attempt_id),
                )
        with pytest.raises(PermissionError, match="identity"):
            resume_store.claim_for_lease(
                "tenant-a", resumed.attempt_id, claimed_job.job_id,
                "stale-worker", "wrong-token",
            )
        with pytest.raises(PermissionError, match="already claimed by this lease"):
            resume_store.claim_for_lease(
                "tenant-a", resumed.attempt_id, claimed_job.job_id,
                "resume-worker", claimed_job.lease_token,
            )
        # Queue retry may replace a lease before its original expiry. The new
        # active queue token must fence and replace the old attempt token.
        run_job = (
            first_claim
            if first_claim is not None and first_claim.job_kind == "run"
            else second_claim
        )
        assert run_job is not None and run_job.lease_token is not None
        assert queue.acknowledge(
            run_job.job_id, "resume-worker", run_job.lease_token
        )
        assert queue.fail(
            claimed_job.job_id, "resume-worker", claimed_job.lease_token,
            error="transient", retryable=True, retry_delay_seconds=1,
        )
        with pytest.raises(PermissionError, match="lease"):
            resume_store.assert_active_lease(
                "tenant-a", resumed.attempt_id, claimed_job.job_id,
                "resume-worker", claimed_job.lease_token,
            )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_browser_jobs SET available_at = NOW() "
                    "WHERE job_id = %s",
                    (claimed_job.job_id,),
                )
        retry_claim = queue.claim("resume-worker-retry")
        assert retry_claim is not None and retry_claim.job_kind == "resume"
        assert retry_claim.lease_token is not None
        assert retry_claim.lease_token != claimed_job.lease_token
        rebound_attempt = resume_store.claim_for_lease(
            "tenant-a", resumed.attempt_id, retry_claim.job_id,
            "resume-worker-retry", retry_claim.lease_token,
        )
        assert rebound_attempt.status == "claimed"
        assert rebound_attempt.lease_owner == "resume-worker-retry"
        assert rebound_attempt.lease_token == retry_claim.lease_token
        assert resume_store.assert_active_lease(
            "tenant-a", resumed.attempt_id, retry_claim.job_id,
            "resume-worker-retry", retry_claim.lease_token,
        )
        cursor_evidence = resume_store.derive_and_persist_cursor(
            "tenant-a",
            resumed.attempt_id,
            job_id=retry_claim.job_id,
            worker_id="resume-worker-retry",
            lease_token=retry_claim.lease_token,
        )
        assert cursor_evidence.step_index == resumed.step_index
        assert cursor_evidence.plan_digest == plan.plan_digest
        assert resume_store.load_cursor(
            "tenant-a", resumed.attempt_id
        ) == cursor_evidence
        approval_binding = ApprovalBinding(
            tenant_id=decided.tenant_id,
            run_id=decided.run_id,
            attempt_id=resumed.attempt_id,
            requested_by=decided.requested_by,
            decided_by=decided.decided_by or "",
            status=decided.status,
            step_index=decided.step_index,
            action=decided.action,
            resource=decided.resource,
            plan_digest=decided.plan_digest or "",
            manifest_digest=decided.manifest_digest or "",
            policy_revision=decided.policy_revision or "",
        )
        current_action = CurrentBrowserAction(
            tenant_id="tenant-a",
            run_id=run_a.run_id,
            requester_id="user-1",
            step_index=resumed.step_index,
            action=resumed.action,
            resource=resumed.resource,
            plan_digest=resumed.plan_digest,
            manifest_digest=resumed.manifest_digest,
            policy_revision=resumed.policy_revision,
        )
        authorization = validate_approved_browser_action(
            Decision(
                status=DecisionStatus.REQUIRE_APPROVAL,
                reason="fresh policy still requires approval",
                approval_required=True,
            ),
            approval_binding,
            current_action,
        )
        # Resume bootstrap/context reconstruction runs while the run is active;
        # the approved step's one-time grant is consumed at its later action boundary.
        running_again = run_store.transition(
            "tenant-a", run_a.run_id, BrowserRunStatus.RUNNING
        )
        assert running_again.status is BrowserRunStatus.RUNNING
        with pytest.raises(PermissionError, match="authorization digest"):
            from dataclasses import replace
            resume_store.consume_execution_grant(
                replace(authorization, approval_digest="f" * 64),
                job_id=retry_claim.job_id,
                worker_id="resume-worker-retry",
                lease_token=retry_claim.lease_token,
            )
        consumed_grant = resume_store.consume_execution_grant(
            authorization,
            job_id=retry_claim.job_id,
            worker_id="resume-worker-retry",
            lease_token=retry_claim.lease_token,
        )
        assert consumed_grant.attempt_id == resumed.attempt_id
        assert consumed_grant.action == "browser.navigate"
        assert consumed_grant.lease_owner == "resume-worker-retry"
        with pytest.raises(PermissionError, match="already consumed"):
            resume_store.consume_execution_grant(
                authorization,
                job_id=retry_claim.job_id,
                worker_id="resume-worker-retry",
                lease_token=retry_claim.lease_token,
            )
        with pytest.raises(PermissionError, match="queue lease"):
            resume_store.persist_cursor(
                cursor_evidence,
                job_id=retry_claim.job_id,
                worker_id="stale-worker",
                lease_token="stale-token",
            )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
                    cursor.execute(
                        "UPDATE agentproof_browser_resume_cursors "
                        "SET resource = 'tampered.example' "
                        "WHERE tenant_id = %s AND attempt_id = %s",
                        ("tenant-a", resumed.attempt_id),
                    )
        with pytest.raises(PermissionError, match="checkpoint digest is invalid"):
            from dataclasses import replace
            resume_store.persist_cursor(
                replace(cursor_evidence, checkpoint_digest="e" * 64),
                job_id=retry_claim.job_id,
                worker_id="resume-worker-retry",
                lease_token=retry_claim.lease_token,
            )
        with pytest.raises(PermissionError, match="identity"):
            resume_store.assert_active_lease(
                "tenant-a", resumed.attempt_id, retry_claim.job_id,
                "resume-worker", claimed_job.lease_token,
            )
        with pytest.raises(PermissionError, match="identity"):
            resume_store.claim_for_lease(
                "tenant-a", resumed.attempt_id, retry_claim.job_id,
                "resume-worker", claimed_job.lease_token,
            )
        with pytest.raises(PermissionError, match="queue lease identity"):
            resume_store.finish_attempt(
                "tenant-a",
                resumed.attempt_id,
                job_id=retry_claim.job_id,
                worker_id="stale-worker",
                lease_token="stale-token",
                outcome="succeeded",
            )
        still_claimed = resume_store.get("tenant-a", resumed.attempt_id)
        assert still_claimed is not None and still_claimed.status == "claimed"
        with pytest.raises(ValueError, match="durable cancellation request"):
            resume_store.finish_attempt(
                "tenant-a",
                resumed.attempt_id,
                job_id=retry_claim.job_id,
                worker_id="resume-worker-retry",
                lease_token=retry_claim.lease_token,
                outcome="cancelled",
            )
        budgeted = run_store.consume_action_budget("tenant-a", run_a.run_id)
        assert budgeted.actions_used == 1
        run_store.append_event("tenant-a", run_a.run_id, "page.read", {"chars": 12})
        cancel_requested = run_store.request_cancel("tenant-a", run_a.run_id)
        assert cancel_requested.cancel_requested is True
        cancelled = resume_store.finish_attempt(
            "tenant-a",
            resumed.attempt_id,
            job_id=retry_claim.job_id,
            worker_id="resume-worker-retry",
            lease_token=retry_claim.lease_token,
            outcome="cancelled",
        )
        assert cancelled.status is BrowserRunStatus.CANCELLED
        finished_attempt = resume_store.get("tenant-a", resumed.attempt_id)
        assert finished_attempt is not None
        assert finished_attempt.status == "failed"
        assert finished_attempt.lease_owner is None
        assert finished_attempt.lease_token is None
        with pytest.raises(PermissionError, match="lease"):
            resume_store.assert_active_lease(
                "tenant-a", resumed.attempt_id, retry_claim.job_id,
                "resume-worker-retry", retry_claim.lease_token,
            )
        events = run_store.list_events("tenant-a", run_a.run_id)
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        assert events[-1].payload["to"] == "cancelled"
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM agentproof_browser_run_events "
                    "WHERE tenant_id = %s AND run_id = %s",
                    ("tenant-a", run_a.run_id),
                )
                assert cursor.fetchone()[0] == len(events)
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT tenant_id, run_id, status
                    FROM agentproof_browser_outbox
                    ORDER BY tenant_id
                    """
                )
                assert cursor.fetchall() == [
                    ("tenant-a", run_a.run_id, "delivered"),
                    ("tenant-b", run_b.run_id, "pending"),
                ]
                cursor.execute(
                    """
                    SELECT tenant_id, attempt_id, status
                    FROM agentproof_browser_resume_outbox
                    """
                )
                assert cursor.fetchall() == [
                    ("tenant-a", resumed.attempt_id, "delivered")
                ]
                cursor.execute(
                    """
                    SELECT event_type, payload->>'agent_slug'
                    FROM agentproof_browser_run_events
                    WHERE tenant_id = %s AND run_id = %s
                    """,
                    ("tenant-a", run_a.run_id),
                )
                assert cursor.fetchone() == ("run.created", "research")
        # Exercise the renewed-approval transaction across queue, attempt,
        # run, checkpoint event, and pending approval rows. The transaction
        # must leave no claimed attempt behind if the worker crashes before ack.
        run_c = run_store.create_run(
            "tenant-a", "user-1", "research", "1.0.0", max_actions=3
        )
        plan_c = plan_store.save_plan(
            "tenant-a",
            run_c.run_id,
            (
                BrowserStep("navigate", "https://example.com/"),
                BrowserStep("read_page"),
            ),
            authenticated_user_id="user-1",
            expected_manifest_digest="b" * 64,
        )
        run_store.transition("tenant-a", run_c.run_id, BrowserRunStatus.RUNNING)
        run_store.append_event(
            "tenant-a", run_c.run_id, "worker.step_started",
            {"index": 0, "action": "navigate"},
        )
        run_store.pause_for_approval(
            "tenant-a", run_c.run_id,
            {
                "index": 0, "action": "browser.navigate", "resource": "example.com",
                "plan_digest": plan_c.plan_digest, "manifest_digest": "b" * 64,
                "policy_revision": "c" * 64,
            },
        )
        original_approval = approval_store.request(
            "tenant-a", run_c.run_id, "user-1",
            step_index=0, action="browser.navigate", resource="example.com",
        )
        approval_store.decide(
            "tenant-a", original_approval.approval_id, "admin-1",
            decision="approved",
            expected_request_digest=original_approval.request_digest,
        )
        attempt_c = resume_store.consume_approved(
            "tenant-a", original_approval.approval_id, "admin-2",
            expected_request_digest=original_approval.request_digest,
        )
        pause_job = queue.enqueue_resume("tenant-a", run_c.run_id, attempt_c.attempt_id)
        pause_claim = queue.claim("pause-worker")
        assert pause_claim is not None
        assert pause_claim.job_id == pause_job.job_id
        assert pause_claim.lease_token is not None
        resume_store.claim_for_lease(
            "tenant-a", attempt_c.attempt_id, pause_claim.job_id,
            "pause-worker", pause_claim.lease_token,
        )
        run_store.transition("tenant-a", run_c.run_id, BrowserRunStatus.RUNNING)
        renewed = approval_store.pause_and_request(
            "tenant-a",
            run_c.run_id,
            "user-1",
            step_index=1,
            action="browser.read",
            resource="example.com",
            plan_digest=plan_c.plan_digest,
            manifest_digest="b" * 64,
            policy_revision="d" * 64,
            resume_store=resume_store,
            attempt_id=attempt_c.attempt_id,
            job_id=pause_claim.job_id,
            worker_id="pause-worker",
            lease_token=pause_claim.lease_token,
        )
        assert renewed.status == "pending"
        assert renewed.step_index == 1
        paused_run = run_store.get_run("tenant-a", run_c.run_id)
        assert paused_run is not None
        assert paused_run.status is BrowserRunStatus.AWAITING_APPROVAL
        paused_attempt = resume_store.get("tenant-a", attempt_c.attempt_id)
        assert paused_attempt is not None and paused_attempt.status == "paused"
        assert paused_attempt.lease_owner is None
        assert paused_attempt.lease_token is None
        pause_events = run_store.list_events("tenant-a", run_c.run_id)
        assert any(
            event.event_type == "worker.approval_required"
            and event.payload.get("index") == 1
            and event.payload.get("action") == "browser.read"
            for event in pause_events
        )
        assert any(
            event.event_type == "approval.resume_attempt_finished"
            and event.payload.get("outcome") == "paused"
            for event in pause_events
        )

        # Simulate the worker dying after the transaction commits but before
        # queue acknowledgement. A replacement lease must not reclaim the
        # paused attempt and can safely acknowledge the stale delivery.
        assert queue.fail(
            pause_claim.job_id,
            "pause-worker",
            pause_claim.lease_token,
            error="simulated_worker_crash_after_pause",
            retryable=True,
            retry_delay_seconds=1,
        )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_browser_jobs SET available_at = NOW() WHERE job_id = %s",
                    (pause_claim.job_id,),
                )
        pause_retry = queue.claim("pause-worker-retry")
        assert pause_retry is not None and pause_retry.job_id == pause_claim.job_id
        assert pause_retry.lease_token is not None
        retry_attempt = resume_store.get("tenant-a", attempt_c.attempt_id)
        assert retry_attempt is not None and retry_attempt.status == "paused"
        with pytest.raises(ValueError, match="not claimable"):
            resume_store.claim_for_lease(
                "tenant-a", attempt_c.attempt_id, pause_retry.job_id,
                "pause-worker-retry", pause_retry.lease_token,
            )
        assert queue.acknowledge(
            pause_retry.job_id, "pause-worker-retry", pause_retry.lease_token
        )

    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_browser_idempotency_migration_is_repeatable_and_tenant_isolated() -> None:
    assert DSN is not None
    suffix = uuid4().hex[:12]
    schema = f"agentproof_idempotency_{suffix}"
    rls_role = f"agentproof_rls_test_{suffix}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            # The CI connection is a database administrator. Exercise RLS as a
            # separate non-owner role; superusers and BYPASSRLS roles bypass policies.
            cursor.execute(f'CREATE ROLE "{rls_role}" NOLOGIN')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        root = Path(__file__).parents[1]
        control_plane = (root / "migrations" / "0001_browser_control_plane.sql").read_text(
            encoding="utf-8"
        )
        idempotency = (
            root / "migrations" / "0014_browser_run_idempotency.sql"
        ).read_text(encoding="utf-8")
        rate_limits = (
            root / "migrations" / "0015_api_rate_limits.sql"
        ).read_text(encoding="utf-8")
        execution_gate = (
            root / "migrations" / "0016_browser_execution_kill_switch.sql"
        ).read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(control_plane)
                cursor.execute(idempotency)
                cursor.execute(idempotency)
                cursor.execute(rate_limits)
                cursor.execute(rate_limits)
                cursor.execute(execution_gate)
                cursor.execute(execution_gate)
                cursor.execute(
                    "SELECT enabled FROM agentproof_control_plane_flags "
                    "WHERE flag_key='browser_execution_enabled'"
                )
                assert cursor.fetchone() == (False,)

        run_store = PostgresBrowserRunStore(scoped_dsn)
        run = run_store.create_run("tenant-a", "user-a", "research", "1.0.0")
        other_run = run_store.create_run("tenant-a", "user-a", "research", "1.0.0")
        key_digest = "a" * 64
        request_digest = "b" * 64
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{rls_role}"')
                cursor.execute(
                    f'GRANT SELECT, INSERT ON "{schema}".agentproof_browser_idempotency TO "{rls_role}"'
                )
                cursor.execute(
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{schema}".agentproof_api_rate_limits TO "{rls_role}"'
                )
                cursor.execute(
                    f'GRANT SELECT ON "{schema}".agentproof_control_plane_flags TO "{rls_role}"'
                )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET LOCAL ROLE "{rls_role}"')
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    ("tenant-a",),
                )
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_idempotency
                        (tenant_id, user_id, key_digest, request_digest, run_id, expires_at)
                    VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 day')
                    """,
                    ("tenant-a", "user-a", key_digest, request_digest, run.run_id),
                )
                cursor.execute(
                    "SELECT user_id, key_digest, request_digest, run_id "
                    "FROM agentproof_browser_idempotency"
                )
                assert cursor.fetchone() == (
                    "user-a", key_digest, request_digest, run.run_id
                )
                cursor.execute(
                    """
                    INSERT INTO agentproof_api_rate_limits
                        (tenant_id, user_id, bucket, window_started_at, request_count)
                    VALUES (%s, %s, %s, NOW(), 1)
                    """,
                    ("tenant-a", "user-a", "browser.run.create"),
                )
                cursor.execute(
                    "SELECT user_id, bucket, request_count FROM agentproof_api_rate_limits"
                )
                assert cursor.fetchone() == ("user-a", "browser.run.create", 1)

        # FORCE ROW LEVEL SECURITY must hide the record when the tenant context changes.
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET LOCAL ROLE "{rls_role}"')
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    ("tenant-b",),
                )
                cursor.execute("SELECT COUNT(*) FROM agentproof_browser_idempotency")
                assert cursor.fetchone()[0] == 0
                cursor.execute("SELECT COUNT(*) FROM agentproof_api_rate_limits")
                assert cursor.fetchone()[0] == 0
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        """
                        INSERT INTO agentproof_api_rate_limits
                            (tenant_id, user_id, bucket, window_started_at, request_count)
                        VALUES (%s, %s, %s, NOW(), 1)
                        """,
                        ("tenant-a", "attacker", "browser.run.create"),
                    )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET LOCAL ROLE "{rls_role}"')
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    ("tenant-b",),
                )
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        """
                        INSERT INTO agentproof_browser_idempotency
                            (tenant_id, user_id, key_digest, request_digest, run_id, expires_at)
                        VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 day')
                        """,
                        ("tenant-a", "attacker", "c" * 64, "d" * 64, other_run.run_id),
                    )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET LOCAL ROLE "{rls_role}"')
                cursor.execute(
                    "SELECT enabled FROM agentproof_control_plane_flags "
                    "WHERE flag_key='browser_execution_enabled'"
                )
                assert cursor.fetchone() == (False,)
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        "UPDATE agentproof_control_plane_flags SET enabled=TRUE "
                        "WHERE flag_key='browser_execution_enabled'"
                    )
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
                cursor.execute(f'DROP ROLE IF EXISTS "{rls_role}"')
