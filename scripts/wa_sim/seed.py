"""Reset and seed the synthetic simulation database (design §21.5).

    python -m scripts.wa_sim.seed

1. Drops and recreates ``classup_wa_sim`` (local only), runs migrations.
2. Creates a restricted app role (NOSUPERUSER NOBYPASSRLS) so the app under
   simulation is bound by row-level security, as in production.
3. Seeds two synthetic schools and families with fixed ids (uuid5) and
   dates relative to today, publishes policy documents through the real
   knowledge API, and writes the ``dev_synthetic_db`` marker.
4. Writes ``scripts/wa_sim/out/sim.env`` (gitignored): the app role URL,
   a fresh development Meta app secret and the mock settings.

All names, phones and amounts are invented.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from scripts.wa_sim.common import (
    MOCK_PORT,
    OUT,
    PHONE_NUMBER_ID,
    ROOT,
    SIM_DB,
    SIM_ENV,
    SIM_ROLE,
    check_database_url,
    check_environment,
    owner_url,
    sid,
)

# --- the synthetic world -------------------------------------------------------

SUNRISE = "Sunrise Primary (synthetic)"
HILLVIEW = "Hillview College (synthetic)"

PHONES = {
    "amara": "27820000101",      # two children at Sunrise
    "naledi": "27820000102",     # one child at Sunrise, one at Hillview
    "johan": "27820000103",      # Afrikaans-speaking parent at Sunrise (ZA)
    "peter": "27820000104",      # opted out
    "ruth": "27820000105",       # phone known, WhatsApp never linked
    "unknown": "27820000199",    # nobody
}

HANDBOOK_V1 = (
    "School hours. Gates open at 07:00. Classes run from 07:45 to 14:00 Monday to Thursday "
    "and from 07:45 to 12:30 on Fridays.\n\n"
    "Absence. Phone or WhatsApp the school office before 08:30 on the day your child is absent. "
    "A doctor's note is required after three consecutive days of absence."
)
HANDBOOK_V2 = (
    "School hours. Gates open at 07:00. Classes run from 07:45 to 14:00 Monday to Thursday "
    "and from 07:45 to 13:00 on Fridays. Aftercare runs until 17:30.\n\n"
    "Absence. Phone or WhatsApp the school office before 08:30 on the day your child is absent. "
    "A doctor's note is required after three consecutive days of absence.\n\n"
    "Uniform. Learners wear the navy school jersey, grey trousers or skirt and black school "
    "shoes. Every item must be labelled with the learner's name. On Fridays learners may wear "
    "the house T-shirt.\n\n"
    "Medication. Staff may not give any medication unless a parent has completed the medication "
    "form at the office. Learners with fever must stay at home until they have been fever-free "
    "for 24 hours.\n\n"
    "Lunch boxes. Lunch boxes are labelled with the learner's name. Nut products are not allowed "
    "because some learners have severe allergies."
)
FEES_POLICY = (
    "School fees are due on the 7th of each month. Parents may pay by EFT using the learner's "
    "invoice number as the reference, or in cash at the office between 08:00 and 12:00.\n\n"
    "Late payment. If fees are more than 30 days overdue the school sends a reminder and may "
    "arrange a payment plan with the parent. Contact the bursar to agree a payment plan; "
    "school trips can still be paid separately.\n\n"
    "Sibling discount. The second and further children of the same family receive a 10% "
    "discount on tuition."
)
SPORTS_NOTICE = (
    "Sports day. On the Friday of sports day school closes at 12:00 instead of the normal "
    "Friday time. Learners wear their house T-shirt and bring a hat and water bottle."
)
TRANSPORT_POLICY = (
    "Transport. The school bus collects learners from the Main Road stop at 06:50 and drops "
    "them off at 14:20 (Fridays 13:20). Bus fees are billed separately each term. Learners who "
    "miss the bus must be brought to school by a parent."
)


def _run(cmd: list[str], env: dict[str, str]) -> None:
    r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    if r.returncode:
        sys.stderr.write(r.stdout[-3000:] + r.stderr[-3000:])
        raise SystemExit(f"failed: {' '.join(cmd)}")


async def reset_database(url: str, role_password: str) -> None:
    import asyncpg

    admin = url.replace("postgresql+asyncpg://", "postgresql://").rsplit("/", 1)[0] + "/postgres"
    c = await asyncpg.connect(admin)
    try:
        await c.execute(f"DROP DATABASE IF EXISTS {SIM_DB} WITH (FORCE)")
        await c.execute(f"CREATE DATABASE {SIM_DB}")
        exists = await c.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", SIM_ROLE)
        verb = "ALTER" if exists else "CREATE"
        await c.execute(f"{verb} ROLE {SIM_ROLE} LOGIN PASSWORD '{role_password}' "
                        "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE")
    finally:
        await c.close()


async def grant_app_role(url: str) -> None:
    import asyncpg

    c = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await c.execute(f"GRANT CONNECT ON DATABASE {SIM_DB} TO {SIM_ROLE}")
        await c.execute(f"GRANT USAGE ON SCHEMA public TO {SIM_ROLE}")
        await c.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                        f"TO {SIM_ROLE}")
        await c.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {SIM_ROLE}")
    finally:
        await c.close()


async def seed() -> dict[str, str]:
    from sqlalchemy import select

    from app.database import async_session_factory
    from app.models import (
        AttendanceRecord,
        BillingInvoice,
        BillingPayment,
        ParentStudent,
        SchoolClass,
        SchoolEvent,
        Student,
        SystemSettings,
        TeacherClass,
        Tenant,
        User,
    )
    from app.models.subscription import SubscriptionPlan, TenantSubscription
    from app.models.user import Role
    from app.utils.security import hash_password

    today = date.today()
    now = datetime.now(UTC)
    pw = hash_password("sim-not-a-real-password")
    created: dict[str, str] = {}

    async with async_session_factory() as db:
        plan = SubscriptionPlan(
            id=sid("plan"), name="Sim Growth", description="synthetic",
            price_monthly=Decimal("0"), currency="ZAR", trial_days=30, is_active=True,
            features={"whatsapp_enabled": True, "whatsapp_ai_enabled": True, "billing": True,
                      "attendance_tracking": True, "messaging": True},
        )
        db.add(plan)
        await db.flush()

        def school(key: str, name: str, country: str, currency: str) -> Tenant:
            features = {"whatsapp_enabled": True, "whatsapp_ai_enabled": True, "billing": True,
                        "attendance_tracking": True, "whatsapp_contact_school": True}
            t = Tenant(id=sid("tenant", key), name=name, slug=f"sim-{key}",
                       email=f"office@sim-{key}.test", phone="+27 21 555 0100",
                       address="1 School Road", education_type="PRIMARY_SCHOOL",
                       settings={"features": features, "education_type": "PRIMARY_SCHOOL",
                                 "timezone": "Africa/Johannesburg", "country": country,
                                 "billing_currency": currency},
                       is_active=True, onboarding_completed=True)
            db.add(t)
            return t

        sunrise = school("sunrise", SUNRISE, "ZA", "ZAR")
        hillview = school("hillview", HILLVIEW, "ZW", "USD")
        await db.flush()
        for t in (sunrise, hillview):
            db.add(TenantSubscription(id=sid("sub", t.slug), tenant_id=t.id, plan_id=plan.id,
                                      status="ACTIVE", billing_frequency="MONTHLY",
                                      current_period_start=today - timedelta(days=10),
                                      current_period_end=today + timedelta(days=20)))

        def user(key: str, tenant: Tenant, role: str, first: str, last: str, *,
                 phone: str | None = None, wa: bool = True, opted_in: bool = True,
                 language: str = "en") -> User:
            u = User(id=sid("user", key, tenant.slug), tenant_id=tenant.id,
                     email=f"{key}@{tenant.slug}.test", password_hash=pw, first_name=first,
                     last_name=last, role=role, is_active=True, language=language,
                     phone=f"+{phone}" if phone else None,
                     whatsapp_phone=f"+{phone}" if (phone and wa) else None,
                     whatsapp_opted_in=bool(phone and wa and opted_in),
                     whatsapp_verified_at=now - timedelta(days=30) if (phone and wa) else None)
            db.add(u)
            return u

        admin_s = user("admin", sunrise, Role.SCHOOL_ADMIN.value, "Ada", "Admin")
        admin2_s = user("admin2", sunrise, Role.SCHOOL_ADMIN.value, "Ben", "Bursar")
        teacher_s = user("teacher", sunrise, Role.TEACHER.value, "Grace", "Ndlovu")
        admin_h = user("admin", hillview, Role.SCHOOL_ADMIN.value, "Hope", "Admin")
        amara = user("amara", sunrise, Role.PARENT.value, "Amara", "Moyo", phone=PHONES["amara"])
        naledi_s = user("naledi", sunrise, Role.PARENT.value, "Naledi", "Khumalo",
                        phone=PHONES["naledi"])
        naledi_h = user("naledi", hillview, Role.PARENT.value, "Naledi", "Khumalo",
                        phone=PHONES["naledi"])
        johan = user("johan", sunrise, Role.PARENT.value, "Johan", "Botha", phone=PHONES["johan"],
                     language="af")
        peter = user("peter", sunrise, Role.PARENT.value, "Peter", "Ncube", phone=PHONES["peter"],
                     opted_in=False)
        ruth = user("ruth", sunrise, Role.PARENT.value, "Ruth", "Banda", phone=PHONES["ruth"],
                    wa=False)
        sipho_dube = user("sipho-dube", sunrise, Role.PARENT.value, "Sipho", "Dube")
        await db.flush()

        classes = {}
        for key, tenant, name in (("g3", sunrise, "Grade 3A"), ("g1", sunrise, "Grade 1B"),
                                  ("f2", hillview, "Form 2 Blue")):
            c = SchoolClass(id=sid("class", key), tenant_id=tenant.id, name=name, is_active=True)
            db.add(c)
            classes[key] = c
        await db.flush()
        db.add(TeacherClass(id=sid("tc", "g3"), teacher_id=teacher_s.id,
                            class_id=classes["g3"].id, is_primary=True))

        students = {}
        for key, tenant, first, last, cls in (
            ("zaria", sunrise, "Zaria", "Moyo", "g3"),
            ("lerato", sunrise, "Lerato", "Moyo", "g1"),
            ("sipho", sunrise, "Sipho", "Khumalo", "g3"),
            ("tariro", hillview, "Tariro", "Khumalo", "f2"),
            ("anri", sunrise, "Anri", "Botha", "g3"),
            ("kayla", sunrise, "Kayla", "Ncube", "g1"),
            ("joy", sunrise, "Joy", "Banda", "g1"),
            ("themba", sunrise, "Themba", "Dube", "g3"),
        ):
            s = Student(id=sid("student", key), tenant_id=tenant.id, first_name=first,
                        last_name=last, class_id=classes[cls].id, is_active=True,
                        grade_level=classes[cls].name)
            db.add(s)
            students[key] = s
        await db.flush()
        for parent, kids in ((amara, ("zaria", "lerato")), (naledi_s, ("sipho",)),
                             (naledi_h, ("tariro",)), (johan, ("anri",)), (peter, ("kayla",)),
                             (ruth, ("joy",)), (sipho_dube, ("themba",))):
            for k in kids:
                db.add(ParentStudent(id=sid("ps", str(parent.id), k), parent_id=parent.id,
                                     student_id=students[k].id, relationship_type="PARENT",
                                     is_primary=True))
        await db.flush()

        # Invoices: (student, number, status, due offset, total, paid)
        for skey, number, status, due, total, paid in (
            ("zaria", "INV-2026-0041", "OVERDUE", -12, "1500.00", "0.00"),
            ("zaria", "INV-2026-0042", "PARTIALLY_PAID", 18, "800.00", "300.00"),
            ("zaria", "INV-2026-0035", "PAID", -40, "500.00", "500.00"),
            ("zaria", "INV-2026-0030", "CANCELLED", -50, "200.00", "0.00"),
            ("lerato", "INV-2026-0043", "SENT", 10, "950.00", "0.00"),
            ("sipho", "INV-2026-0044", "PAID", -5, "1200.00", "1200.00"),
            ("tariro", "INV-2026-0007", "SENT", 14, "300.00", "0.00"),
            ("anri", "INV-2026-0045", "OVERDUE", -3, "1100.00", "0.00"),
            ("themba", "INV-2026-0046", "OVERDUE", -20, "2400.00", "0.00"),
        ):
            st = students[skey]
            admin = admin_h if st.tenant_id == hillview.id else admin_s
            inv = BillingInvoice(
                id=sid("inv", number, skey), tenant_id=st.tenant_id, student_id=st.id,
                invoice_number=number, billing_period_start=today - timedelta(days=60),
                billing_period_end=today, due_date=today + timedelta(days=due),
                subtotal=Decimal(total), total_amount=Decimal(total), amount_paid=Decimal(paid),
                balance=Decimal(total) - Decimal(paid), status=status, created_by=admin.id,
                created_at=now - timedelta(days=45), sent_at=now - timedelta(days=44),
            )
            db.add(inv)
            await db.flush()
            if Decimal(paid):
                db.add(BillingPayment(
                    id=sid("pay", number), tenant_id=st.tenant_id, invoice_id=inv.id,
                    student_id=st.id, amount=Decimal(paid), payment_method="EFT",
                    reference_number=f"SIM-{number}", payment_date=today - timedelta(days=6),
                    recorded_by=admin.id))

        # Attendance: today and the two previous days
        for skey, rows in (("zaria", ((0, "PRESENT"), (1, "PRESENT"), (2, "LATE"))),
                           ("lerato", ((0, "ABSENT"), (1, "LATE"), (2, "PRESENT"))),
                           ("sipho", ((0, "PRESENT"),)), ("tariro", ((0, "PRESENT"),)),
                           ("anri", ((0, "LATE"),)), ("themba", ((0, "ABSENT"),))):
            st = students[skey]
            for d, status in rows:
                db.add(AttendanceRecord(
                    id=sid("att", skey, str(d)), tenant_id=st.tenant_id, student_id=st.id,
                    class_id=st.class_id, date=today - timedelta(days=d), status=status,
                    recorded_by=(admin_h if st.tenant_id == hillview.id else admin_s).id))

        for key, tenant, title, scope, cls, student, days in (
            ("evening", sunrise, "Parents evening", "SCHOOL", None, None, 4),
            ("outing", sunrise, "Grade 1B zoo outing", "CLASS", "g1", None, 9),
            ("dube-meeting", sunrise, "Meeting about Themba", "STUDENT", None, "themba", 2),
            ("hill-sports", hillview, "Inter-house athletics", "SCHOOL", None, None, 6),
        ):
            db.add(SchoolEvent(
                id=sid("event", key), tenant_id=tenant.id,
                created_by=(admin_h if tenant is hillview else admin_s).id, title=title,
                event_type="PARENT_MEETING" if "eeting" in title or "evening" in title else "OUTING",
                scope=scope, class_id=classes[cls].id if cls else None,
                student_id=students[student].id if student else None,
                starts_at=now + timedelta(days=days), timezone="Africa/Johannesburg",
                location="School hall", rsvp_required=False))

        existing = (await db.execute(select(SystemSettings).where(
            SystemSettings.key == "dev_synthetic_db"))).scalar_one_or_none()
        if existing is None:
            db.add(SystemSettings(id=sid("marker"), key="dev_synthetic_db",
                                  value={"seeded_at": now.isoformat(), "by": "scripts.wa_sim.seed"}))
        await db.commit()
        created.update(sunrise=str(sunrise.id), hillview=str(hillview.id),
                       admin=str(admin_s.id), admin2=str(admin2_s.id))
    return created


async def publish_knowledge(ids: dict[str, str]) -> list[dict]:
    """Publish the policy documents through the real knowledge API, as the
    Sunrise admin (a second admin approves when two are required)."""
    import uuid

    import httpx

    from app.database import async_session_factory
    from app.main import app
    from app.models import User
    from app.utils.security import create_access_token

    async with async_session_factory() as db:
        admin = await db.get(User, uuid.UUID(ids["admin"]))
        admin2 = await db.get(User, uuid.UUID(ids["admin2"]))

    def client(u):
        token = create_access_token(u.id, u.tenant_id, u.role, u.first_name)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://sim", cookies={"access_token": token},
                                 headers={"Authorization": f"Bearer {token}"})

    base = "/api/v1/knowledge"
    published = []
    async with client(admin) as c, client(admin2) as c2:
        async def ok(r):
            assert r.status_code == 200, r.text
            return r.json()["data"]

        async def release(version_id: str):
            await ok(await c.post(f"{base}/versions/{version_id}/submit"))
            r = await c.post(f"{base}/versions/{version_id}/approve")
            if r.status_code == 403:
                r = await c2.post(f"{base}/versions/{version_id}/approve")
            await ok(r)
            await ok(await c.post(f"{base}/versions/{version_id}/publish"))

        docs = {}
        for key, title, category, body in (
            ("handbook", "Parent Handbook", "General", HANDBOOK_V1),
            ("fees", "School Fees Policy", "Fees", FEES_POLICY),
            ("sports", "Sports Day Notice", "Events", SPORTS_NOTICE),
            ("transport", "Transport Policy", "Transport", TRANSPORT_POLICY),
        ):
            v = await ok(await c.post(f"{base}/documents", json={
                "title": title, "language": "en", "category": category, "body": body}))
            await release(v["id"])
            docs[key] = v["document_id"]
            published.append({"title": title, "version": 1})
        # Version 2 of the handbook supersedes version 1 (Friday 12:30 → 13:00).
        v2 = await ok(await c.post(f"{base}/documents/{docs['handbook']}/versions",
                                   json={"body": HANDBOOK_V2}))
        await release(v2["id"])
        published.append({"title": "Parent Handbook", "version": 2})
    return published


def main() -> int:
    check_environment()
    url = owner_url()
    check_database_url(url)
    role_password = secrets.token_hex(16)
    app_secret = secrets.token_hex(24)
    asyncio.run(reset_database(url, role_password))
    env = {**os.environ, "DATABASE_URL": url, "APP_ENV": "development"}
    env.pop("RAILWAY_ENVIRONMENT", None)
    _run([sys.executable, "-m", "alembic", "upgrade", "head"], env)
    asyncio.run(grant_app_role(url))

    os.environ["DATABASE_URL"] = url        # the app modules below read it at import
    os.environ["APP_ENV"] = "development"
    ids = asyncio.run(seed())
    published = asyncio.run(publish_knowledge(ids))

    app_url = url.split("://", 1)[0] + f"://{SIM_ROLE}:{role_password}@" + url.split("@", 1)[1]
    OUT.mkdir(parents=True, exist_ok=True)
    SIM_ENV.write_text("\n".join([
        "# Generated by scripts/wa_sim/seed.py — synthetic data, development only.",
        f"DATABASE_URL={app_url}",
        f"WA_SIM_OWNER_URL={url}",
        "DB_RLS_ENFORCE=true",
        "APP_ENV=development",
        "WA_PIPELINE_V2=true",
        "WA_DISPATCH_IN_WEB=true",
        f"WHATSAPP_API_URL=http://127.0.0.1:{MOCK_PORT}",
        f"WHATSAPP_PHONE_NUMBER_ID={PHONE_NUMBER_ID}",
        "WHATSAPP_ACCESS_TOKEN=sim-token-not-real",
        "WHATSAPP_VERIFY_TOKEN=sim-verify",
        f"WHATSAPP_APP_SECRET={app_secret}",
        f"SIM_SUNRISE={ids['sunrise']}",
        f"SIM_HILLVIEW={ids['hillview']}",
    ]) + "\n", encoding="utf-8")
    print(f"seeded {SIM_DB}: 2 schools, 9 parents/staff, 8 learners, "
          f"{len(published)} knowledge versions published; wrote {SIM_ENV.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
