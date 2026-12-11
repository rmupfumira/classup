"""Audit rows for academic writes that matter after the fact (design §6.3):
mark changes once a subject has been submitted (``academics.marks.update``),
report card amendments and publications (``academics.report_cards.*``).

Same table, shape and guarantees as ``finance_audit.record`` (one row,
written in a savepoint, never blocks or rolls back the change; before /
after keep changed fields only). Reads are never audited.
"""

from __future__ import annotations

from typing import Any

from app.services import finance_audit


async def record(db, action: str, *, resource_type: str, resource_id: Any, summary: str,
                 before=None, after=None, items=None, student_id=None, extra=None) -> bool:
    return await finance_audit.record(
        db, action, resource_type=resource_type, resource_id=resource_id, summary=summary,
        before=before, after=after, items=items, student_id=student_id, extra=extra)


def cell_value(marks, status) -> str:
    """One mark-sheet cell in school words: "72", "Absent", "Exempt", "—"."""
    if status == "ABSENT":
        return "Absent"
    if status == "EXEMPT":
        return "Exempt"
    if marks is None:
        return "—"
    return f"{marks:g}" if isinstance(marks, float) else str(marks)
