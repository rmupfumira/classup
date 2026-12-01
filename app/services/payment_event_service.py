"""Dedupe boundary for subscription payment events (Paystack, Yoco, Paynow).

``claim_payment_event`` inserts the ``payment_events`` row FIRST, inside a
savepoint of the caller's transaction. UNIQUE(provider, event_key) makes a
retried or concurrent duplicate delivery fail that insert — a concurrent
twin blocks on the index until the first transaction commits — and the
caller then returns without touching invoices or subscriptions.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.subscription import PaymentEventOutcome, PaymentEventRecord

logger = logging.getLogger(__name__)


def payload_hash(payload: bytes | str | dict | None) -> str | None:
    """SHA-256 of the raw payload, for the audit row."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        import json
        payload = json.dumps(payload, sort_keys=True, default=str)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


async def claim_payment_event(
    db: AsyncSession,
    *,
    provider: str,
    event_key: str,
    event_type: str | None = None,
    tenant_id: uuid.UUID | None = None,
    platform_invoice_id: uuid.UUID | None = None,
    amount: Decimal | None = None,
    currency: str | None = None,
    payload: bytes | str | dict | None = None,
) -> PaymentEventRecord | None:
    """Record that we are processing this event. Returns the new row, or
    None when the event was already processed (a duplicate delivery)."""
    record = PaymentEventRecord(
        id=uuid.uuid4(),
        provider=provider,
        event_key=event_key[:255],
        event_type=(event_type or None) and event_type[:50],
        tenant_id=tenant_id,
        platform_invoice_id=platform_invoice_id,
        amount=amount,
        currency=(currency or None) and currency.upper()[:3],
        payload_hash=payload_hash(payload),
        outcome=PaymentEventOutcome.IGNORED.value,
    )
    try:
        async with db.begin_nested():
            db.add(record)
            await db.flush()
    except IntegrityError as exc:
        if "uq_payment_events_provider_key" not in str(getattr(exc, "orig", exc)):
            raise
        logger.info("Duplicate %s payment event %s — already processed", provider, event_key)
        return None
    return record


def mark(record: PaymentEventRecord, outcome: PaymentEventOutcome, detail: str | None = None) -> None:
    record.outcome = outcome.value
    if detail:
        record.detail = detail[:2000]
