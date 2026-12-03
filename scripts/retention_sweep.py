#!/usr/bin/env python3
"""Crypto-shred every person whose retention horizon has passed.

Run on a schedule (cron / systemd timer / k8s CronJob), e.g. hourly:

    */60 * * * *  cd /app && python -m scripts.retention_sweep

Honours DATA_RETENTION_DAYS via each person's retention_until column. Erasures
are written to the tamper-evident audit trail with reason=retention_expired.
"""
from __future__ import annotations

import asyncio

from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit_event import ActorType
from app.services.privacy_service import PrivacyService

log = get_logger("retention_sweep")


async def main() -> None:
    configure_logging()
    async with AsyncSessionFactory() as session:
        service = PrivacyService(
            session, settings, actor="retention_sweep", actor_type=ActorType.SYSTEM
        )
        erased = await service.sweep_expired()
        await session.commit()
    log.info("retention_sweep_complete", erased=len(erased))
    print(f"Retention sweep complete: {len(erased)} person(s) erased.")


if __name__ == "__main__":
    asyncio.run(main())
