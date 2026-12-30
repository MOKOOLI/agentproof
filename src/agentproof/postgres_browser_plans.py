"""Tenant-scoped immutable PostgreSQL browser plans."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from agentproof.browser_runs import BrowserRunStatus
from agentproof.browser_worker import BrowserStep


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_PLAN_BYTES = 65_536
_MAX_STEPS = 100


@dataclass(frozen=True, slots=True)
class BrowserPlan:
    tenant_id: str
    run_id: str
    manifest_digest: str
    plan_digest: str
    steps: tuple[BrowserStep, ...]
    created_by: str
    created_at: str


class PostgresBrowserPlanStore:
    """Immutable plan storage bound to one tenant, run, and manifest digest."""

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or connect_timeout <= 0:
            raise ValueError("connect_timeout must be a positive integer")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError("PostgresBrowserPlanStore requires psycopg; install agentproof[postgres]") from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect

    @staticmethod
    def _identity(tenant_id: str, run_id: str, user_id: str) -> None:
        for name, value in (("tenant_id", tenant_id), ("run_id", run_id), ("user_id", user_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

    @staticmethod
    def _encode(steps: tuple[BrowserStep, ...]) -> tuple[str, str]:
        if not isinstance(steps, tuple) or not 1 <= len(steps) <= _MAX_STEPS:
            raise ValueError("plan must contain between 1 and 100 steps")
        if any(not isinstance(step, BrowserStep) for step in steps):
            raise ValueError("plan contains an unsupported step")
        if steps[0].action != "navigate":
            raise ValueError("the first browser plan step must navigate")
        payload: list[dict[str, str]] = []
        for step in steps:
            if step.action == "navigate":
                if not isinstance(step.url, str) or not step.url.startswith("https://"):
                    raise ValueError("navigation plan URLs must use HTTPS")
                payload.append({"action": "navigate", "url": step.url})
            elif step.action == "read_page" and step.url is None:
                payload.append({"action": "read_page"})
            else:
                raise ValueError("plan contains an invalid step shape")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if len(encoded.encode("utf-8")) > _MAX_PLAN_BYTES:
            raise ValueError("browser plan exceeds 64 KiB")
        return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def save_plan_in_transaction(
        self,
        cursor: Any,
        tenant_id: str,
        run_id: str,
        steps: tuple[BrowserStep, ...],
        *,
        authenticated_user_id: str,
        expected_manifest_digest: str,
    ) -> BrowserPlan:
        """Insert an immutable plan using the caller's tenant-scoped transaction."""
        self._identity(tenant_id, run_id, authenticated_user_id)
        if not isinstance(expected_manifest_digest, str) or not _SHA256.fullmatch(expected_manifest_digest):
            raise ValueError("expected_manifest_digest must be a lowercase SHA-256 digest")
        encoded, plan_digest = self._encode(steps)
        cursor.execute(
            """SELECT created_by, agent_slug, agent_version, status
            FROM agentproof_browser_runs
            WHERE tenant_id=%s AND run_id=%s FOR SHARE""",
            (tenant_id, run_id),
        )
        run = cursor.fetchone()
        if run is None:
            raise KeyError("browser run not found")
        if run[0] != authenticated_user_id:
            raise PermissionError("only the run creator may submit its browser plan")
        if run[3] != BrowserRunStatus.QUEUED.value:
            raise ValueError("browser plan can only be saved for a queued run")
        cursor.execute(
            """INSERT INTO agentproof_browser_plans
            (tenant_id,run_id,manifest_digest,plan_digest,plan_json,created_by)
            VALUES (%s,%s,%s,%s,%s::jsonb,%s)""",
            (tenant_id, run_id, expected_manifest_digest, plan_digest, encoded, authenticated_user_id),
        )
        cursor.execute(
            """SELECT created_at FROM agentproof_browser_plans
            WHERE tenant_id=%s AND run_id=%s""",
            (tenant_id, run_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("inserted browser plan could not be retrieved")
        return BrowserPlan(
            tenant_id,
            run_id,
            expected_manifest_digest,
            plan_digest,
            steps,
            authenticated_user_id,
            row[0].isoformat(),
        )

    def save_plan(
        self,
        tenant_id: str,
        run_id: str,
        steps: tuple[BrowserStep, ...],
        *,
        authenticated_user_id: str,
        expected_manifest_digest: str,
    ) -> BrowserPlan:
        self._identity(tenant_id, run_id, authenticated_user_id)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    (tenant_id,),
                )
                return self.save_plan_in_transaction(
                    cursor,
                    tenant_id,
                    run_id,
                    steps,
                    authenticated_user_id=authenticated_user_id,
                    expected_manifest_digest=expected_manifest_digest,
                )

    def load_plan(self, tenant_id: str, run_id: str) -> BrowserPlan:
        self._identity(tenant_id, run_id, "trusted-loader")
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('agentproof.tenant_id', %s, true)", (tenant_id,))
                cursor.execute(
                    """SELECT manifest_digest,plan_digest,plan_json,created_by,created_at
                    FROM agentproof_browser_plans WHERE tenant_id=%s AND run_id=%s""",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
        if row is None:
            raise KeyError("trusted browser plan not found")
        payload = row[2]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, list) or not 1 <= len(payload) <= _MAX_STEPS:
            raise ValueError("stored browser plan is malformed")
        steps_list: list[BrowserStep] = []
        for item in payload:
            if not isinstance(item, dict) or set(item) - {"action", "url"}:
                raise ValueError("stored browser plan contains unknown fields")
            if item.get("action") == "navigate" and set(item) == {"action", "url"}:
                steps_list.append(BrowserStep("navigate", item["url"]))
            elif item.get("action") == "read_page" and set(item) == {"action"}:
                steps_list.append(BrowserStep("read_page"))
            else:
                raise ValueError("stored browser plan contains an invalid step")
        steps = tuple(steps_list)
        encoded, computed_digest = self._encode(steps)
        if computed_digest != row[1].strip():
            raise RuntimeError("stored browser plan digest mismatch")
        return BrowserPlan(tenant_id, run_id, row[0].strip(), computed_digest, steps,
                           row[3], row[4].isoformat())
