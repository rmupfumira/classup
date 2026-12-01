#!/usr/bin/env python3
"""Minimal reference data for a fresh CI database (after alembic upgrade).

Subscription plans are created by the super admin in production, so a
fresh migration has none; the subscription middleware then fails to
auto-enrol test schools into a trial. This adds one active plan with no
feature flags (so it never changes a test school's features). Idempotent.
Not shipped in the Docker image.
"""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.database import async_session_factory, engine  # noqa: E402
from app.models.subscription import SubscriptionPlan  # noqa: E402


async def main() -> None:
    try:
        async with async_session_factory() as db:
            existing = (await db.execute(select(SubscriptionPlan.id).limit(1))).first()
            if existing:
                print("ci_seed: subscription plan already present")
                return
            db.add(SubscriptionPlan(
                name="CI Trial",
                description="CI-only plan",
                price_monthly=Decimal("0"),
                trial_days=30,
                features=None,
                is_active=True,
                display_order=0,
            ))
            await db.commit()
            print("ci_seed: added CI subscription plan")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
