"""Shared fixtures for the WS-C orchestrator tests (pipeline, capabilities,
composer): a school with a verified parent, children, a class, billing,
attendance, reports, announcements and events; a scripted fake LLM that
implements the port (no network); claims on unique random phones.

Every family gets its own tenant and a random phone; ``cleanup`` removes
the tenant (cascade) and the platform rows created for its phone.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text as sql_text

from app.models import (
    Announcement,
    AttendanceRecord,
    BillingInvoice,
    BillingPayment,
    DailyReport,
    ParentStudent,
    ReportTemplate,
    SchoolClass,
    SchoolEvent,
    Student,
    TeacherClass,
    Tenant,
    User,
    WhatsAppInboundMessage,
)
from app.models.user import Role
from app.services.wa_bot.context import ChildRef, TurnContext, WindowState, child_handle
from app.services.wa_bot.llm.port import LLMError, LLMResult, ToolCall, Usage
from app.utils.security import hash_password


def random_phone() -> str:
    return "27" + "".join(random.choice("0123456789") for _ in range(9))


@dataclass
class Family:
    tenant: Tenant
    parent: User
    other_parent: User
    teacher: User
    admin: User
    school_class: SchoolClass
    children: list[Student]
    other_child: Student
    phone: str
    invoices: list[BillingInvoice] = field(default_factory=list)
    reports: list[DailyReport] = field(default_factory=list)

    @property
    def tenant_id(self) -> uuid.UUID:
        return self.tenant.id


async def make_family(db, *, n_children: int = 1, ai: bool = False, billing: bool = True,
                      verified: bool = True, opted_in: bool = True, language: str = "en",
                      with_data: bool = True, contact: bool = True) -> Family:
    tid = uuid.uuid4()
    slug = f"wsc-{tid.hex[:10]}"
    features = {"whatsapp_enabled": True, "billing": billing,
                "whatsapp_contact_school": contact}
    if ai:
        features["whatsapp_ai_enabled"] = True
    tenant = Tenant(
        id=tid, name=f"WSC School {tid.hex[:6]}", slug=slug, email=f"office@{slug}.test",
        phone="+27 21 555 0100", address="1 School Road",
        education_type="PRIMARY_SCHOOL",
        settings={"features": features, "education_type": "PRIMARY_SCHOOL",
                  "timezone": "Africa/Johannesburg"},
        is_active=True, onboarding_completed=True,
    )
    db.add(tenant)
    await db.flush()
    phone = random_phone()

    def _user(role: str, first: str, last: str, **kw) -> User:
        return User(id=uuid.uuid4(), tenant_id=tid, email=f"{first.lower()}-{uuid.uuid4().hex[:8]}@{slug}.test",
                    password_hash=hash_password("x"), first_name=first, last_name=last,
                    role=role, is_active=True, **kw)

    admin = _user(Role.SCHOOL_ADMIN.value, "Ada", "Admin")
    teacher = _user(Role.TEACHER.value, "Grace", "Ndlovu")
    parent = _user(Role.PARENT.value, "Amara", "Moyo", whatsapp_phone=f"+{phone}",
                   whatsapp_opted_in=opted_in, language=language,
                   whatsapp_verified_at=datetime.now(UTC) if verified else None)
    other_parent = _user(Role.PARENT.value, "Sipho", "Dube")
    db.add_all([admin, teacher, parent, other_parent])
    await db.flush()
    school_class = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Grade 3A", is_active=True)
    db.add(school_class)
    await db.flush()
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=school_class.id,
                        is_primary=True))
    names = ["Zaria", "Thabo", "Lindi", "Neo"]
    children = [Student(id=uuid.uuid4(), tenant_id=tid, first_name=names[i], last_name="Moyo",
                        class_id=school_class.id, is_active=True)
                for i in range(n_children)]
    other_child = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Themba", last_name="Dube",
                          class_id=school_class.id, is_active=True)
    db.add_all([*children, other_child])
    await db.flush()
    for ch in children:
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=ch.id,
                             relationship_type="PARENT", is_primary=True))
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=other_parent.id, student_id=other_child.id,
                         relationship_type="PARENT", is_primary=True))
    await db.flush()
    fam = Family(tenant=tenant, parent=parent, other_parent=other_parent, teacher=teacher,
                 admin=admin, school_class=school_class, children=children,
                 other_child=other_child, phone=phone)
    if with_data:
        await _seed_data(db, fam)
    await db.commit()
    return fam


async def _seed_data(db, fam: Family) -> None:
    tid, today = fam.tenant_id, date.today()
    now = datetime.now(UTC)
    for idx, child in enumerate([*fam.children, fam.other_child]):
        for n, (status, due_days, total, paid) in enumerate((
            ("OVERDUE", -10, Decimal("1500.00"), Decimal("0.00")),
            ("PARTIALLY_PAID", 20, Decimal("800.00"), Decimal("300.00")),
            ("PAID", -40, Decimal("500.00"), Decimal("500.00")),
        )):
            inv = BillingInvoice(
                id=uuid.uuid4(), tenant_id=tid, student_id=child.id,
                invoice_number=f"INV-{today.year}-{uuid.uuid4().hex[:6].upper()}",
                billing_period_start=today - timedelta(days=60), billing_period_end=today,
                due_date=today + timedelta(days=due_days), subtotal=total, total_amount=total,
                amount_paid=paid, balance=total - paid, status=status, created_by=fam.admin.id,
                created_at=now - timedelta(days=30 - n), sent_at=now - timedelta(days=30 - n),
            )
            db.add(inv)
            fam.invoices.append(inv)
            await db.flush()
            if paid:
                db.add(BillingPayment(
                    id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=child.id,
                    amount=paid, payment_method="EFT", reference_number=f"REF{idx}{n}",
                    payment_date=today - timedelta(days=5 + n), recorded_by=fam.admin.id,
                ))
        for d, status in ((1, "PRESENT"), (2, "LATE"), (3, "ABSENT")):
            db.add(AttendanceRecord(
                id=uuid.uuid4(), tenant_id=tid, student_id=child.id,
                class_id=fam.school_class.id, date=today - timedelta(days=d), status=status,
                recorded_by=fam.admin.id,
            ))
    template = ReportTemplate(id=uuid.uuid4(), tenant_id=tid, name="Term Report",
                              report_type="REPORT_CARD", frequency="TERMLY", sections=[],
                              is_active=True)
    db.add(template)
    await db.flush()
    for child in [*fam.children, fam.other_child]:
        rep = DailyReport(
            id=uuid.uuid4(), tenant_id=tid, student_id=child.id, class_id=fam.school_class.id,
            template_id=template.id, report_date=today - timedelta(days=3),
            report_data={"sections": {}}, status="FINALIZED", finalized_at=now,
            created_by=fam.admin.id,
        )
        db.add(rep)
        fam.reports.append(rep)
    from app.models import FileEntity, PhotoShare, PhotoShareFile

    share = PhotoShare(id=uuid.uuid4(), tenant_id=tid, class_id=fam.school_class.id,
                       caption="Art day", shared_by=fam.teacher.id)
    db.add(share)
    await db.flush()
    for n, ctype in enumerate(("image/jpeg", "image/png", "application/pdf")):
        fe = FileEntity(id=uuid.uuid4(), tenant_id=tid,
                        storage_path=f"{tid}/PHOTO/{uuid.uuid4()}/p{n}", original_name=f"p{n}",
                        content_type=ctype, file_size=10, file_category="PHOTO",
                        uploaded_by=fam.teacher.id)
        db.add(fe)
        await db.flush()
        db.add(PhotoShareFile(id=uuid.uuid4(), photo_share_id=share.id, file_entity_id=fe.id,
                              display_order=n))
    db.add(Announcement(
        id=uuid.uuid4(), tenant_id=tid, title="Sports day", body="Bring a hat.",
        level="SCHOOL", severity="INFO", is_pinned=False, created_by=fam.admin.id,
    ))
    db.add(SchoolEvent(
        id=uuid.uuid4(), tenant_id=tid, created_by=fam.admin.id, title="Parents evening",
        event_type="PARENT_MEETING", scope="SCHOOL", starts_at=now + timedelta(days=4),
        timezone="Africa/Johannesburg", rsvp_required=False,
    ))
    await db.flush()


async def cleanup(fam: Family) -> None:
    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as db:
            await db.execute(sql_text(
                "DELETE FROM ai_tool_calls WHERE tenant_id = :t OR user_id IN "
                "(SELECT id FROM users WHERE tenant_id = :t)"), {"t": fam.tenant_id})
            await db.execute(sql_text(
                "DELETE FROM whatsapp_bot_turns WHERE tenant_id = :t OR inbound_message_id IN "
                "(SELECT id FROM whatsapp_inbound_messages WHERE from_phone = :p)"),
                {"p": fam.phone, "t": fam.tenant_id})
            await db.execute(sql_text(
                "DELETE FROM whatsapp_outbound_messages WHERE to_phone = :p OR tenant_id = :t"),
                {"p": fam.phone, "t": fam.tenant_id})
            await db.execute(sql_text(
                "DELETE FROM whatsapp_inbound_messages WHERE from_phone = :p OR tenant_id = :t"),
                {"p": fam.phone, "t": fam.tenant_id})
            await db.execute(sql_text("DELETE FROM tenants WHERE id = :t"), {"t": fam.tenant_id})
            await db.commit()


def make_context(fam: Family, *, children: Sequence[Student] | None = None,
                 features: frozenset[str] | None = None, locale: str = "en",
                 inbound_id: uuid.UUID | None = None,
                 claim_id: uuid.UUID | None = None) -> TurnContext:
    from app.services.whatsapp_bot import BotMode

    kids = list(fam.children if children is None else children)
    kids.sort(key=lambda s: (s.first_name.lower(), s.last_name.lower(), str(s.id)))
    now = datetime.now(UTC)
    return TurnContext(
        inbound_id=inbound_id or uuid.uuid4(), claim_id=claim_id or uuid.uuid4(),
        claim_version=1, tenant_id=fam.tenant_id, user_id=fam.parent.id, role="PARENT",
        locale=locale, mode=BotMode.AI,
        features=features if features is not None else frozenset(
            {"whatsapp_enabled", "billing", "whatsapp_ai_enabled"}),
        children=tuple(ChildRef(handle=child_handle(i), student_id=s.id, tenant_id=fam.tenant_id,
                                first_name=s.first_name, class_name="Grade 3A")
                       for i, s in enumerate(kids)),
        active_child=None, pending=None,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
    )


# ---------------------------------------------------------------------------
# Inbound rows and claims
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FakeClaim:
    inbound_id: uuid.UUID
    claim_id: uuid.UUID
    claim_version: int
    from_phone: str
    attempt: int
    claimed_at: datetime


def payload(phone: str, message: dict, *, ts: int | None = None) -> dict:
    m = {"from": phone, "timestamp": str(ts or int(datetime.now(UTC).timestamp())),
         "id": f"wamid.C{uuid.uuid4().hex}", **message}
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [
        {"field": "messages", "value": {"messaging_product": "whatsapp",
                                        "metadata": {"phone_number_id": "PNID"},
                                        "messages": [m]}}]}]}


def text_msg(body: str) -> dict:
    return {"type": "text", "text": {"body": body}}


def button_msg(button_id: str, title: str = "x") -> dict:
    return {"type": "interactive", "interactive": {
        "type": "button_reply", "button_reply": {"id": button_id, "title": title}}}


def list_msg(row_id: str, title: str = "x") -> dict:
    return {"type": "interactive", "interactive": {
        "type": "list_reply", "list_reply": {"id": row_id, "title": title}}}


async def store_and_claim(phone: str, message: dict, *, age: timedelta = timedelta(0),
                          status: str = "PROCESSING") -> FakeClaim:
    """Insert an inbound row as the gateway would and claim it (status
    PROCESSING, claim id set) as the WS-A dispatcher would."""
    from app.database import get_db_context
    from app.services.wa_bot.inbound_steps import dedupe_key
    from app.services.whatsapp_service import parse_webhook_messages
    from app.utils.rls import rls_bypass

    sent = datetime.now(UTC) - age
    body = payload(phone, message, ts=int(sent.timestamp()))
    parsed = parse_webhook_messages(body)[0]
    claim_id = uuid.uuid4()
    row = WhatsAppInboundMessage(
        id=uuid.uuid4(), from_phone=phone, message_type=parsed["message_type"],
        text=parsed.get("text"), meta_message_id=dedupe_key(parsed), raw_payload=body,
        status=status, claim_id=claim_id, claim_version=1, claimed_at=datetime.now(UTC),
        lease_until=datetime.now(UTC) + timedelta(seconds=60), provider_ts=sent,
        created_at=sent,
    )
    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as db:
            db.add(row)
            await db.commit()
    return FakeClaim(inbound_id=row.id, claim_id=claim_id, claim_version=1, from_phone=phone,
                     attempt=1, claimed_at=datetime.now(UTC))


def real_claim(claim):
    """A ``claims.Claim`` for a ``FakeClaim`` (what ``commit_plan`` takes)."""
    from app.services.wa_bot import claims

    return claims.Claim(inbound_id=claim.inbound_id, claim_id=claim.claim_id,
                        claim_version=claim.claim_version, from_phone=claim.from_phone,
                        attempt=claim.attempt, claimed_at=claim.claimed_at)


async def commit(claim, plan) -> bool:
    """``claims.commit_plan`` for a test claim (effects and conversation
    state are written only here, under the fence)."""
    from app.services.wa_bot import claims

    return await claims.commit_plan(real_claim(claim), plan)


async def inbound_row(inbound_id: uuid.UUID) -> WhatsAppInboundMessage:
    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as db:
            return await db.get(WhatsAppInboundMessage, inbound_id)


async def audit_rows(claim_id: uuid.UUID) -> list[Any]:
    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as db:
            return list((await db.execute(sql_text(
                "SELECT tool_name, outcome, source, error_class, duration_ms, claim_id, "
                "whatsapp_message_id FROM ai_tool_calls WHERE claim_id = :c ORDER BY created_at"),
                {"c": claim_id})).mappings().all())


# ---------------------------------------------------------------------------
# Fake LLM (implements the port; no network)
# ---------------------------------------------------------------------------

def tool_use(name: str, tool_input: dict, call_id: str | None = None) -> ToolCall:
    return ToolCall(id=call_id or f"toolu_{uuid.uuid4().hex[:10]}", name=name, input=tool_input)


def result(*calls: ToolCall, text: str = "", stop: str | None = None) -> LLMResult:
    content = []
    if text:
        content.append({"type": "text", "text": text})
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": dict(c.input)}
                for c in calls]
    return LLMResult(stop=stop or ("tool_use" if calls else "end_turn"), text=text,
                     tool_calls=tuple(calls), usage=Usage(input_tokens=100, output_tokens=20),
                     assistant_content=tuple(content))


Step = LLMResult | LLMError | Callable[[dict], LLMResult]


class FakeLLM:
    """Scripted ``LLMClient``. Each step is an ``LLMResult``, an
    ``LLMError`` to raise, or a callable taking the request (to build a
    reply from the tool results seen so far). Records every request."""

    def __init__(self, steps: Sequence[Step], model: str = "claude-haiku-4-5") -> None:
        self.model = model
        self.steps = list(steps)
        self.requests: list[dict] = []

    async def run(self, *, system_blocks, messages, tools, tool_choice, max_tokens=1024):
        request = {"system_blocks": list(system_blocks), "messages": [dict(m) for m in messages],
                   "tools": list(tools), "tool_choice": dict(tool_choice)}
        self.requests.append(request)
        if not self.steps:
            raise AssertionError("FakeLLM: no scripted step left")
        step = self.steps.pop(0)
        if isinstance(step, LLMError):
            raise step
        if callable(step) and not isinstance(step, LLMResult):
            return step(request)
        return step


def last_tool_results(request: dict) -> dict[str, dict]:
    """tool_use_id → parsed tool result from the request's last user turn."""
    import json

    out = {}
    for block in request["messages"][-1]["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            out[block["tool_use_id"]] = json.loads(block["content"])
    return out


def ai_config(**over) -> SimpleNamespace:
    from app.services.ai_config import AIConfig

    base = dict(api_key="test-key", model="claude-haiku-4-5", daily_message_cap_per_user=200,
                max_conversation_turns=10, daily_message_cap_per_tenant=2000,
                global_daily_message_cap=20000, global_daily_model_call_cap=100000,
                global_daily_token_cap=50_000_000)
    base.update(over)
    return AIConfig(**base)
