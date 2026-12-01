"""Throwaway school for the absence-report e2e tests (never the demo data).

    python tests/test_responsive/_absence_seed.py create   -> prints JSON
    python tests/test_responsive/_absence_seed.py delete <tenant_id> <plan_id>

Run as a subprocess so its asyncio loop never meets Playwright's.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import date, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
os.environ.setdefault("SQLALCHEMY_ECHO", "false")

PASSWORD = "password123"


async def create() -> dict:
    from app.database import async_session_factory
    from app.models import ParentStudent, SchoolClass, Student, TeacherClass, Tenant, User
    from app.models.subscription import SubscriptionPlan, TenantSubscription
    from app.models.user import Role
    from app.utils.security import hash_password

    tag = uuid.uuid4().hex[:8]
    tid = uuid.uuid4()
    pw = hash_password(PASSWORD)
    async with async_session_factory() as db:
        tenant = Tenant(
            id=tid, name=f"E2E Absence {tag}", slug=f"e2e-absence-{tag}", email=f"office-{tag}@e2e-absence.example.com",
            education_type="PRIMARY_SCHOOL", is_active=True, onboarding_completed=True,
            settings={"timezone": "Africa/Harare", "education_type": "PRIMARY_SCHOOL",
                      "features": {"attendance_tracking": True, "messaging": True}},
        )
        plan = SubscriptionPlan(id=uuid.uuid4(), name=f"E2E absence {tag}", price_monthly=Decimal("1.00"),
                                trial_days=30, is_active=False,
                                features={"attendance_tracking": True, "messaging": True})
        db.add_all([tenant, plan])
        await db.flush()
        cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Form 3B", is_active=True,
                          grade_level="Grade 3")

        def user(first, last, role):
            return User(id=uuid.uuid4(), tenant_id=tid, email=f"{first.lower()}-{tag}@e2e-absence.example.com",
                        password_hash=pw, first_name=first, last_name=last, role=role,
                        is_active=True, language="en")

        admin = user("Ada", "Office", Role.SCHOOL_ADMIN.value)
        teacher = user("Chipo", "Chimanimani", Role.TEACHER.value)
        parent = user("Rufaro", "Moyo", Role.PARENT.value)
        db.add_all([
            cls, admin, teacher, parent,
            TenantSubscription(id=uuid.uuid4(), tenant_id=tid, plan_id=plan.id, status="ACTIVE",
                               current_period_start=date.today() - timedelta(days=1),
                               current_period_end=date.today() + timedelta(days=30)),
        ])
        await db.flush()
        rudo = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Rudo", last_name="Moyo",
                       class_id=cls.id, is_active=True)
        peer = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Tatenda", last_name="Banda",
                       class_id=cls.id, is_active=True)
        db.add_all([rudo, peer, TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=cls.id,
                                             is_primary=True)])
        await db.flush()
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=rudo.id,
                             relationship_type="PARENT", is_primary=True))
        await db.commit()
        return {"tenant_id": str(tid), "plan_id": str(plan.id), "class_id": str(cls.id),
                "student_id": str(rudo.id), "password": PASSWORD,
                "parent_email": parent.email, "teacher_email": teacher.email}


async def delete(tenant_id: str, plan_id: str) -> None:
    from sqlalchemy import delete as sql_delete
    from app.database import async_session_factory
    from app.models import AuditLog, Tenant
    from app.models.subscription import SubscriptionPlan, TenantSubscription

    async with async_session_factory() as db:
        tid = uuid.UUID(tenant_id)
        await db.execute(sql_delete(AuditLog).where(AuditLog.tenant_id == tid))
        # F-20: platform invoices no longer cascade from the subscription.
        from sqlalchemy import delete as _sa_delete
        from app.models.subscription import PlatformInvoice as _PlatformInvoice
        await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.tenant_id == tid))
        await db.execute(sql_delete(TenantSubscription).where(TenantSubscription.tenant_id == tid))
        await db.execute(sql_delete(Tenant).where(Tenant.id == tid))
        await db.execute(sql_delete(SubscriptionPlan).where(SubscriptionPlan.id == uuid.UUID(plan_id)))
        await db.commit()


def main() -> None:
    import logging
    logging.disable(logging.CRITICAL)
    if sys.argv[1] == "create":
        print("SEED " + json.dumps(asyncio.run(create())))
    else:
        asyncio.run(delete(sys.argv[2], sys.argv[3]))
        print("DELETED")


if __name__ == "__main__":
    main()
