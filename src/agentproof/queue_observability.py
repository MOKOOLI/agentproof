"""Low-cardinality queue snapshots for operational monitoring.

Snapshots intentionally aggregate across tenants. Never add tenant IDs, run IDs,
URLs, browser content, or credentials to metric labels.
"""
from __future__ import annotations

from dataclasses import dataclass

from agentproof.browser_queue import PostgresBrowserJobQueue


@dataclass(frozen=True, slots=True)
class QueueStats:
    pending: int
    leased: int
    succeeded: int
    dead: int
    run_pending: int
    resume_pending: int
    expired_leases: int
    oldest_pending_seconds: float | None
    oldest_run_pending_seconds: float | None
    oldest_resume_pending_seconds: float | None


class ObservablePostgresBrowserJobQueue(PostgresBrowserJobQueue):
    """PostgreSQL queue with tenant-agnostic aggregate operational snapshots.

    The query returns a single row regardless of queue size and uses only
    bounded dimensions (status and the fixed run/resume job kinds).
    """

    def stats(self) -> QueueStats:
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT
                        COUNT(*) FILTER (WHERE status = 'pending'),
                        COUNT(*) FILTER (WHERE status = 'leased'),
                        COUNT(*) FILTER (WHERE status = 'succeeded'),
                        COUNT(*) FILTER (WHERE status = 'dead'),
                        COUNT(*) FILTER (
                            WHERE status = 'pending' AND job_kind = 'run'
                        ),
                        COUNT(*) FILTER (
                            WHERE status = 'pending' AND job_kind = 'resume'
                        ),
                        COUNT(*) FILTER (
                            WHERE status = 'leased' AND lease_expires_at <= NOW()
                        ),
                        EXTRACT(EPOCH FROM (
                            NOW() - MIN(available_at) FILTER (WHERE status = 'pending')
                        )),
                        EXTRACT(EPOCH FROM (
                            NOW() - MIN(available_at) FILTER (
                                WHERE status = 'pending' AND job_kind = 'run'
                            )
                        )),
                        EXTRACT(EPOCH FROM (
                            NOW() - MIN(available_at) FILTER (
                                WHERE status = 'pending' AND job_kind = 'resume'
                            )
                        ))
                    FROM {self.table_name}
                    """
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("queue statistics query returned no aggregate row")
        ages = tuple(None if value is None else max(0.0, float(value)) for value in row[7:])
        return QueueStats(
            pending=int(row[0]),
            leased=int(row[1]),
            succeeded=int(row[2]),
            dead=int(row[3]),
            run_pending=int(row[4]),
            resume_pending=int(row[5]),
            expired_leases=int(row[6]),
            oldest_pending_seconds=ages[0],
            oldest_run_pending_seconds=ages[1],
            oldest_resume_pending_seconds=ages[2],
        )
