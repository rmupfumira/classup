"""When a leaver's parent loses access to that child.

Owner ruling: 12 months after leaving, or until the fees are cleared,
whichever is later. Enforced in one place: while the current role is
PARENT, every ORM query over ``parent_students`` skips links that have
lapsed, so no caller has to remember the rule. Nothing is deleted;
re-enrolling the child restores access immediately.
"""

from datetime import date, timedelta

from sqlalchemy import and_, event, or_, select
from sqlalchemy.orm import Session, aliased, with_loader_criteria

from app.models.billing import BillingInvoice, InvoiceStatus
from app.models.enrollment import StudentEnrollment
from app.models.student import ParentStudent, Student
from app.models.user import Role
from app.utils.tenant_context import get_current_user_role

ACCESS_DAYS = 365
OWING = (InvoiceStatus.SENT.value, InvoiceStatus.PARTIALLY_PAID.value, InvoiceStatus.OVERDUE.value)


def link_is_live():
    """Condition on ParentStudent: this link has not lapsed. Use it where
    the viewer isn't the parent (emails, notifications, the WhatsApp bot)."""
    leaver, stint = aliased(Student), aliased(StudentEnrollment)
    stints = select(stint.id).where(stint.student_id == leaver.id)
    recent = stints.where(or_(
        stint.end_date.is_(None), stint.end_date >= date.today() - timedelta(days=ACCESS_DAYS)))
    owes = select(BillingInvoice.id).where(
        BillingInvoice.student_id == leaver.id, BillingInvoice.deleted_at.is_(None),
        BillingInvoice.status.in_(OWING), BillingInvoice.balance > 0)
    lapsed = select(leaver.id).where(and_(
        leaver.id == ParentStudent.student_id,
        leaver.is_active.is_(False),
        stints.correlate(leaver).exists(),  # no history: leaving date unknown, keep access
        ~recent.correlate(leaver).exists(),
        ~owes.correlate(leaver).exists(),
    ))
    return ~lapsed.correlate(ParentStudent).exists()


async def live_parent_ids(db, student_id) -> list:
    """Parents who may be told about this student."""
    return list((await db.execute(select(ParentStudent.parent_id).where(
        ParentStudent.student_id == student_id, link_is_live(),
    ))).scalars())


@event.listens_for(Session, "do_orm_execute")
def _hide_lapsed_links(state) -> None:
    if state.is_select and get_current_user_role() == Role.PARENT.value:
        state.statement = state.statement.options(
            with_loader_criteria(ParentStudent, link_is_live(), include_aliases=True))
