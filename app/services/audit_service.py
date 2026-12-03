"""Tamper-evident audit trail service.

Writes append-only, hash-chained ``AuditEvent`` rows. Two integrity properties:

1. **Durability independent of the request.** Audit writes use their *own*
   committed transaction, so a denied/failed request that rolls back its work
   still leaves an audit record (you must be able to see failed logins and
   denied access). This is why ``record`` opens its own session.

2. **Tamper-evidence.** Each event hashes ``prev_hash || canonical(fields)``.
   Appends are serialized with a Postgres advisory lock so the chain has no
   races; ``verify_chain`` recomputes every link to detect edits/deletes.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit_event import ActorType, AuditEvent, AuditOutcome

log = get_logger(__name__)

# Arbitrary fixed key so concurrent audit appends serialize against each other
# (and only each other) via pg_advisory_xact_lock.
_AUDIT_LOCK_KEY = 487213991


def _genesis_hash() -> str:
    return hashlib.sha256(settings.AUDIT_CHAIN_SEED.encode("utf-8")).hexdigest()


def _canonical(fields: dict[str, Any]) -> str:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)


def compute_hash(prev_hash: str, fields: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(fields)).encode("utf-8")).hexdigest()


def _hashable(ev: dict[str, Any]) -> dict[str, Any]:
    """The subset of fields covered by the chain hash (stable across reads)."""
    return {
        "occurred_at": ev["occurred_at"],
        "actor_type": ev["actor_type"],
        "actor_id": ev["actor_id"],
        "actor_role": ev["actor_role"],
        "action": ev["action"],
        "resource_type": ev["resource_type"],
        "resource_id": ev["resource_id"],
        "outcome": ev["outcome"],
        "client_ip": ev["client_ip"],
        "request_id": ev["request_id"],
        "user_agent": ev["user_agent"],
        "metadata": ev["metadata"],
    }


async def record(
    *,
    action: str,
    outcome: AuditOutcome | str = AuditOutcome.SUCCESS,
    actor_type: ActorType | str = ActorType.SYSTEM,
    actor_id: str | None = None,
    actor_role: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    client_ip: str | None = None,
    request_id: str | None = None,
    user_agent: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append one audit event in its own committed transaction. Never raises into
    the caller — an audit backend hiccup must not break the business request."""
    actor_type = ActorType(actor_type) if isinstance(actor_type, str) else actor_type
    outcome = AuditOutcome(outcome) if isinstance(outcome, str) else outcome
    occurred_at = datetime.now(UTC)
    fields = {
        "occurred_at": occurred_at.isoformat(),
        "actor_type": actor_type.value,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "outcome": outcome.value,
        "client_ip": client_ip,
        "request_id": request_id,
        "user_agent": (user_agent or None),
        "metadata": metadata,
    }
    try:
        async with AsyncSessionFactory() as session:
            # Serialize chain appends across all workers/requests.
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:k)"), {"k": _AUDIT_LOCK_KEY}
            )
            last = await session.scalar(
                select(AuditEvent).order_by(AuditEvent.seq.desc()).limit(1)
            )
            prev_hash = last.hash if last else _genesis_hash()
            event_hash = compute_hash(prev_hash, _hashable(fields))
            session.add(
                AuditEvent(
                    occurred_at=occurred_at,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    outcome=outcome,
                    client_ip=client_ip,
                    request_id=request_id,
                    user_agent=(user_agent or None),
                    meta=metadata,
                    prev_hash=prev_hash,
                    hash=event_hash,
                )
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - audit must never break the request
        log.error("audit_record_failed", action=action, error=str(exc))


class AuditQueryService:
    """Read-side: filtered listing + chain verification + export."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        action: str | None = None,
        actor_id: str | None = None,
        outcome: str | None = None,
        resource_id: str | None = None,
    ) -> list[AuditEvent]:
        stmt = select(AuditEvent).order_by(AuditEvent.seq.desc())
        if action:
            stmt = stmt.where(AuditEvent.action == action)
        if actor_id:
            stmt = stmt.where(AuditEvent.actor_id == actor_id)
        if outcome:
            stmt = stmt.where(AuditEvent.outcome == AuditOutcome(outcome))
        if resource_id:
            stmt = stmt.where(AuditEvent.resource_id == resource_id)
        stmt = stmt.limit(limit).offset(offset)
        return list((await self.session.scalars(stmt)).all())

    async def iter_chronological(self):
        """Yield all events in chain order (seq ascending), for verify/export."""
        stmt = select(AuditEvent).order_by(AuditEvent.seq.asc())
        for ev in (await self.session.scalars(stmt)).all():
            yield ev

    async def verify_chain(self) -> dict[str, Any]:
        """Recompute every link; report the first break (if any)."""
        prev_hash = _genesis_hash()
        checked = 0
        async for ev in self.iter_chronological():
            fields = {
                "occurred_at": ev.occurred_at.isoformat(),
                "actor_type": ev.actor_type.value,
                "actor_id": ev.actor_id,
                "actor_role": ev.actor_role,
                "action": ev.action,
                "resource_type": ev.resource_type,
                "resource_id": ev.resource_id,
                "outcome": ev.outcome.value,
                "client_ip": ev.client_ip,
                "request_id": ev.request_id,
                "user_agent": ev.user_agent,
                "metadata": ev.meta,
            }
            expected = compute_hash(prev_hash, fields)
            if ev.prev_hash != prev_hash or ev.hash != expected:
                return {
                    "ok": False,
                    "checked": checked,
                    "broken_seq": ev.seq,
                    "detail": "hash mismatch — audit chain tampered or corrupted",
                }
            prev_hash = ev.hash
            checked += 1
        return {"ok": True, "checked": checked, "broken_seq": None}
