"""Report service for managing reports and templates."""

import logging
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import Date, and_, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.config import get_settings
from app.models.grade_level import GradeLevel
from app.models.report import DailyReport, ReportStatus, ReportTemplate, ReportTemplateGradeLevel
from app.models.parent_access import live_parent_ids
from app.models.school_class import SchoolClass, TeacherClass
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import Role
from app.schemas.report import (
    ReportCreate,
    ReportTemplateCreate,
    ReportTemplateUpdate,
    ReportUpdate,
)
from app.services.pdf_share import audit_emailed_pdf
from app.utils.default_templates import get_default_templates_for_education_type
from app.exceptions import ValidationException
from app.utils.access_scope import teacher_class_ids, viewer_student_ids
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

logger = logging.getLogger(__name__)


def _scope_reports_to_viewer(query):
    """Restrict a DailyReport query to what the current user may see.

    Teachers: reports in their assigned classes, for their current
    students or written since they took the class, plus their current
    students' finalised reports from earlier classes. Parents: finalised
    reports for their own linked children only. Admins: unrestricted
    within the tenant (the tenant filter is applied by the caller).
    """
    role = get_current_user_role()
    if role == Role.TEACHER.value:
        uid = get_current_user_id()
        current = DailyReport.student_id.in_(viewer_student_ids())
        # Classes are reused every year: without the date, a new class
        # teacher would inherit the previous group's reports.
        since_taking_over = select(TeacherClass.id).where(
            TeacherClass.teacher_id == uid,
            TeacherClass.class_id == DailyReport.class_id,
            cast(TeacherClass.assigned_at, Date) <= DailyReport.report_date,
        ).correlate(DailyReport).exists()
        query = query.where(or_(
            and_(
                DailyReport.class_id.in_(teacher_class_ids(uid)),
                or_(current, since_taking_over),
            ),
            and_(current, DailyReport.status == ReportStatus.FINALIZED.value),
        ))
    elif role == Role.PARENT.value:
        query = query.where(
            DailyReport.student_id.in_(
                select(ParentStudent.student_id).where(
                    ParentStudent.parent_id == get_current_user_id()
                )
            ),
            DailyReport.status == ReportStatus.FINALIZED.value,
        )
    return query


class ReportService:
    """Service for managing reports and templates."""

    # ============== Template Methods ==============

    async def get_templates(
        self,
        db: AsyncSession,
        is_active: bool | None = None,
        report_type: str | None = None,
        grade_level_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ReportTemplate], int]:
        """Get all report templates for the current tenant."""
        tenant_id = get_tenant_id()

        # Build query with grade_levels relationship loaded
        query = (
            select(ReportTemplate)
            .options(selectinload(ReportTemplate.grade_levels))
            .where(
                ReportTemplate.tenant_id == tenant_id,
                ReportTemplate.deleted_at.is_(None),
            )
        )

        if is_active is not None:
            query = query.where(ReportTemplate.is_active == is_active)

        if report_type:
            query = query.where(ReportTemplate.report_type == report_type)

        # Filter by grade_level_id if provided
        if grade_level_id:
            query = query.join(ReportTemplateGradeLevel).where(
                ReportTemplateGradeLevel.grade_level_id == grade_level_id
            )

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination and ordering
        query = query.order_by(
            ReportTemplate.display_order,
            ReportTemplate.name,
        )
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        templates = list(result.scalars().all())

        return templates, total

    async def get_template(
        self,
        db: AsyncSession,
        template_id: uuid.UUID,
    ) -> ReportTemplate | None:
        """Get a specific report template."""
        tenant_id = get_tenant_id()

        query = (
            select(ReportTemplate)
            .options(selectinload(ReportTemplate.grade_levels))
            .where(
                ReportTemplate.id == template_id,
                ReportTemplate.tenant_id == tenant_id,
                ReportTemplate.deleted_at.is_(None),
            )
        )

        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def get_templates_for_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> list[ReportTemplate]:
        """Get all applicable templates for a specific student.

        Uses the FK-based grade_level_id from the student's class if available,
        falls back to legacy string-based matching for backward compatibility.
        """
        tenant_id = get_tenant_id()

        # Get student with class relationship
        student_query = (
            select(Student)
            .options(selectinload(Student.school_class))
            .where(
                Student.id == student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )
        student_result = await db.execute(student_query)
        student = student_result.scalar_one_or_none()

        if not student:
            return []

        # Get all active templates with grade_levels loaded
        query = (
            select(ReportTemplate)
            .options(selectinload(ReportTemplate.grade_levels))
            .where(
                ReportTemplate.tenant_id == tenant_id,
                ReportTemplate.is_active == True,
                ReportTemplate.deleted_at.is_(None),
            )
            .order_by(ReportTemplate.display_order)
        )

        result = await db.execute(query)
        all_templates = list(result.scalars().all())

        # Get grade_level_id from student's class
        student_grade_level_id = None
        if student.school_class and student.school_class.grade_level_id:
            student_grade_level_id = student.school_class.grade_level_id

        # Filter to applicable templates
        applicable = []
        for template in all_templates:
            # If template has FK-based grade_levels, use that
            if template.grade_levels:
                # Universal template if no grade levels specified (empty list won't reach here)
                grade_level_ids = [gl.id for gl in template.grade_levels]
                if student_grade_level_id and student_grade_level_id in grade_level_ids:
                    applicable.append(template)
                # If no student grade level but template requires one, skip
            elif not template.applies_to_grade_level:
                # Universal template (no FK grade levels AND no legacy string)
                applicable.append(template)
            else:
                # Fall back to legacy string-based matching
                if template.applies_to_student(student.age_group, student.grade_level):
                    applicable.append(template)

        return applicable

    async def create_template(
        self,
        db: AsyncSession,
        data: ReportTemplateCreate,
    ) -> ReportTemplate:
        """Create a new report template."""
        tenant_id = get_tenant_id()

        template = ReportTemplate(
            tenant_id=tenant_id,
            name=data.name,
            description=data.description,
            report_type=data.report_type.value,
            frequency=data.frequency.value,
            applies_to_grade_level=data.applies_to_grade_level,  # DEPRECATED
            sections=[section.model_dump() for section in data.sections],
            display_order=data.display_order,
            is_active=data.is_active,
        )

        db.add(template)
        await db.flush()

        # Handle grade_level_ids if provided
        if data.grade_level_ids:
            await self._set_template_grade_levels(db, template.id, data.grade_level_ids, tenant_id)

        await db.commit()
        await db.refresh(template)

        # Reload with grade_levels relationship
        return await self.get_template(db, template.id)

    async def update_template(
        self,
        db: AsyncSession,
        template_id: uuid.UUID,
        data: ReportTemplateUpdate,
    ) -> ReportTemplate | None:
        """Update a report template."""
        tenant_id = get_tenant_id()
        template = await self.get_template(db, template_id)
        if not template:
            return None

        if data.name is not None:
            template.name = data.name
        if data.description is not None:
            template.description = data.description
        if data.report_type is not None:
            template.report_type = data.report_type.value
        if data.frequency is not None:
            template.frequency = data.frequency.value
        if data.applies_to_grade_level is not None:
            template.applies_to_grade_level = data.applies_to_grade_level
        if data.sections is not None:
            template.sections = [section.model_dump() for section in data.sections]
        if data.display_order is not None:
            template.display_order = data.display_order
        if data.is_active is not None:
            template.is_active = data.is_active

        # Handle grade_level_ids if provided
        if data.grade_level_ids is not None:
            await self._set_template_grade_levels(db, template_id, data.grade_level_ids, tenant_id)

        await db.commit()

        # Reload with grade_levels relationship
        return await self.get_template(db, template_id)

    async def delete_template(
        self,
        db: AsyncSession,
        template_id: uuid.UUID,
    ) -> bool:
        """Soft delete a report template."""
        template = await self.get_template(db, template_id)
        if not template:
            return False

        template.deleted_at = datetime.now(timezone.utc)
        template.is_active = False
        await db.commit()

        return True

    async def _set_template_grade_levels(
        self,
        db: AsyncSession,
        template_id: uuid.UUID,
        grade_level_ids: list[uuid.UUID],
        tenant_id: uuid.UUID,
    ) -> None:
        """Set the grade levels for a template (replaces existing).

        Also syncs the legacy applies_to_grade_level string field.
        """
        # Delete existing grade level associations
        await db.execute(
            delete(ReportTemplateGradeLevel).where(
                ReportTemplateGradeLevel.template_id == template_id
            )
        )
        await db.flush()

        # Verify grade levels belong to tenant and create new associations
        linked_codes = []
        for grade_level_id in grade_level_ids:
            # Verify grade level exists and belongs to tenant
            gl_query = select(GradeLevel).where(
                GradeLevel.id == grade_level_id,
                GradeLevel.tenant_id == tenant_id,
                GradeLevel.deleted_at.is_(None),
            )
            gl_result = await db.execute(gl_query)
            grade_level = gl_result.scalar_one_or_none()

            if grade_level:
                association = ReportTemplateGradeLevel(
                    template_id=template_id,
                    grade_level_id=grade_level_id,
                )
                db.add(association)
                linked_codes.append(grade_level.code)

        # Sync legacy applies_to_grade_level string
        template = await db.get(ReportTemplate, template_id)
        if template:
            template.applies_to_grade_level = ",".join(linked_codes) if linked_codes else None

        await db.flush()

    async def _repair_academic_grades_sections(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> None:
        """Fix REPORT_CARD templates whose ACADEMIC_GRADES sections were
        corrupted by the template editor (type changed to CHECKLIST,
        subjects/grading_system stripped out)."""
        from app.utils.default_templates import (
            PRIMARY_SCHOOL_REPORT_CARD,
            HIGH_SCHOOL_REPORT_CARD,
        )

        query = select(ReportTemplate).where(
            ReportTemplate.tenant_id == tenant_id,
            ReportTemplate.deleted_at.is_(None),
            ReportTemplate.report_type == "REPORT_CARD",
        )
        result = await db.execute(query)
        templates = list(result.scalars().all())

        # Build lookup: default section by template name
        defaults_by_name = {
            PRIMARY_SCHOOL_REPORT_CARD["name"]: PRIMARY_SCHOOL_REPORT_CARD,
            HIGH_SCHOOL_REPORT_CARD["name"]: HIGH_SCHOOL_REPORT_CARD,
        }

        for template in templates:
            if not template.sections:
                continue

            default_data = defaults_by_name.get(template.name)
            if not default_data:
                continue

            # Find the default ACADEMIC_GRADES section
            default_ag = next(
                (s for s in default_data["sections"] if s["type"] == "ACADEMIC_GRADES"),
                None,
            )
            if not default_ag:
                continue

            # Check if this template's sections are missing ACADEMIC_GRADES
            has_ag = any(s.get("type") == "ACADEMIC_GRADES" for s in template.sections)
            if has_ag:
                continue

            # Find the corrupted section (same id/title as the default AG section)
            repaired = False
            new_sections = []
            for section in template.sections:
                if section.get("id") == default_ag["id"] or section.get("title") == default_ag["title"]:
                    # Restore the full ACADEMIC_GRADES section from defaults
                    restored = {**default_ag, "display_order": section.get("display_order", default_ag["display_order"])}
                    new_sections.append(restored)
                    repaired = True
                else:
                    new_sections.append(section)

            if repaired:
                template.sections = new_sections
                from sqlalchemy.orm.attributes import flag_modified
                flag_modified(template, "sections")
                logger.info("Repaired ACADEMIC_GRADES section in template %s", template.id)

        await db.flush()

    async def ensure_default_templates(self, db: AsyncSession) -> int:
        """Create default templates if the tenant has none.

        Also repairs existing REPORT_CARD templates whose ACADEMIC_GRADES
        sections were corrupted by the template editor.

        Returns the number of templates created.
        """
        tenant_id = get_tenant_id()

        # Repair existing REPORT_CARD templates with corrupted ACADEMIC_GRADES sections
        await self._repair_academic_grades_sections(db, tenant_id)

        # Check if tenant already has any templates
        count_query = select(func.count(ReportTemplate.id)).where(
            ReportTemplate.tenant_id == tenant_id,
            ReportTemplate.deleted_at.is_(None),
        )
        count = (await db.execute(count_query)).scalar() or 0

        if count > 0:
            return 0

        # Get tenant's education type
        tenant = await db.get(Tenant, tenant_id)
        if not tenant:
            return 0

        defaults = get_default_templates_for_education_type(tenant.education_type)
        created = 0

        # Pre-load tenant's grade levels keyed by code for FK linking
        gl_query = select(GradeLevel).where(
            GradeLevel.tenant_id == tenant_id,
            GradeLevel.deleted_at.is_(None),
        )
        gl_result = await db.execute(gl_query)
        grade_levels_by_code = {gl.code.upper(): gl for gl in gl_result.scalars()}

        templates_with_codes = []

        for template_data in defaults:
            template = ReportTemplate(
                tenant_id=tenant_id,
                name=template_data["name"],
                description=template_data.get("description"),
                report_type=template_data["report_type"],
                frequency=template_data.get("frequency", "DAILY"),
                applies_to_grade_level=template_data.get("applies_to_grade_level"),
                sections=template_data["sections"],
                display_order=created,
                is_active=True,
            )
            db.add(template)
            created += 1

            # Track for FK linking
            codes_str = template_data.get("applies_to_grade_level")
            if codes_str:
                codes = [c.strip().upper() for c in codes_str.split(",") if c.strip()]
                templates_with_codes.append((template, codes))

        if created > 0:
            await db.flush()  # Get template IDs before creating join entries

            # Create report_template_grade_levels FK entries
            for template, codes in templates_with_codes:
                for code in codes:
                    grade_level = grade_levels_by_code.get(code)
                    if grade_level:
                        db.add(ReportTemplateGradeLevel(
                            template_id=template.id,
                            grade_level_id=grade_level.id,
                        ))

            await db.commit()

        return created

    # ============== Report Methods ==============

    async def get_reports(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
        student_id: uuid.UUID | None = None,
        template_id: uuid.UUID | None = None,
        report_date: date | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        include_data: bool = False,
    ) -> tuple[list[dict], int]:
        """Get reports with optional filters.

        ``include_data`` adds ``report_data``, the template ``sections``
        and the template / class grading ids to each row (already loaded,
        no extra query) so the parent trend can reuse the list."""
        tenant_id = get_tenant_id()

        # Build query with joins. The result is flattened to dicts below,
        # which read only the student / class / template columns, so their
        # own eager relationships are skipped (they cascaded to ~17 queries).
        query = (
            select(DailyReport)
            .options(
                selectinload(DailyReport.student).lazyload("*"),
                selectinload(DailyReport.school_class).lazyload("*"),
                selectinload(DailyReport.template).lazyload("*"),
                lazyload(DailyReport.created_by_user),
            )
            .where(
                DailyReport.tenant_id == tenant_id,
                DailyReport.deleted_at.is_(None),
            )
        )

        query = _scope_reports_to_viewer(query)

        if class_id:
            query = query.where(DailyReport.class_id == class_id)
        if student_id:
            query = query.where(DailyReport.student_id == student_id)
        if template_id:
            query = query.where(DailyReport.template_id == template_id)
        if report_date:
            query = query.where(DailyReport.report_date == report_date)
        if status:
            query = query.where(DailyReport.status == status)

        # Get total count
        count_query = select(func.count()).select_from(
            select(DailyReport.id)
            .where(
                DailyReport.tenant_id == tenant_id,
                DailyReport.deleted_at.is_(None),
            )
            .subquery()
        )

        # Re-apply filters for count
        count_base = _scope_reports_to_viewer(select(DailyReport.id).where(
            DailyReport.tenant_id == tenant_id,
            DailyReport.deleted_at.is_(None),
        ))
        if class_id:
            count_base = count_base.where(DailyReport.class_id == class_id)
        if student_id:
            count_base = count_base.where(DailyReport.student_id == student_id)
        if template_id:
            count_base = count_base.where(DailyReport.template_id == template_id)
        if report_date:
            count_base = count_base.where(DailyReport.report_date == report_date)
        if status:
            count_base = count_base.where(DailyReport.status == status)

        count_query = select(func.count()).select_from(count_base.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination and ordering
        query = query.order_by(DailyReport.report_date.desc(), DailyReport.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        reports = list(result.scalars().all())

        # Format response
        report_list = []
        for report in reports:
            extra = {}
            if include_data:
                extra = {
                    "report_data": report.report_data or {},
                    "sections": (report.template.sections if report.template else None) or [],
                    "template_gs": report.template.grading_system_id if report.template else None,
                    "class_gs": report.school_class.grading_system_id if report.school_class else None,
                }
            report_list.append({
                **extra,
                "id": report.id,
                "student_id": report.student_id,
                "student_name": f"{report.student.first_name} {report.student.last_name}" if report.student else None,
                "class_id": report.class_id,
                "class_name": report.school_class.name if report.school_class else None,
                "template_id": report.template_id,
                "template_name": report.template.name if report.template else None,
                "report_type": report.template.report_type if report.template else None,
                "template_frequency": report.template.frequency if report.template else None,
                "report_date": report.report_date,
                "status": report.status,
                "finalized_at": report.finalized_at,
                "created_at": report.created_at,
            })

        return report_list, total

    async def get_report(
        self,
        db: AsyncSession,
        report_id: uuid.UUID,
        light: bool = False,
    ) -> DailyReport | None:
        """Get a specific report with all relationships.

        ``light=True`` (view / edit pages) loads the student, class,
        template and author with their own columns only.
        """
        tenant_id = get_tenant_id()

        rels = (
            DailyReport.student,
            DailyReport.school_class,
            DailyReport.template,
            DailyReport.created_by_user,
        )
        opts = (
            [lazyload("*"), *(selectinload(r).lazyload("*") for r in rels)]
            if light else [selectinload(r) for r in rels]
        )
        query = (
            select(DailyReport)
            .options(*opts)
            .where(
                DailyReport.id == report_id,
                DailyReport.tenant_id == tenant_id,
                DailyReport.deleted_at.is_(None),
            )
        )
        query = _scope_reports_to_viewer(query)

        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def get_student_reports(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict], int]:
        """Get all reports for a specific student."""
        return await self.get_reports(
            db,
            student_id=student_id,
            page=page,
            page_size=page_size,
        )

    async def get_existing_report(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        template_id: uuid.UUID,
        report_date: date,
    ) -> DailyReport | None:
        """Check if a report already exists for the student/template/date combination."""
        tenant_id = get_tenant_id()

        query = select(DailyReport).where(
            DailyReport.tenant_id == tenant_id,
            DailyReport.student_id == student_id,
            DailyReport.template_id == template_id,
            DailyReport.report_date == report_date,
            DailyReport.deleted_at.is_(None),
        )

        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def _validate_report_target(
        self, db: AsyncSession, tenant_id: uuid.UUID, data: ReportCreate,
    ) -> None:
        """Reject a report whose student, class or template is outside the
        tenant, or (for teachers) outside the teacher's own classes."""
        student = (await db.execute(
            select(Student).where(
                Student.id == data.student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not student:
            raise ValidationException("Student not found")

        school_class = (await db.execute(
            select(SchoolClass.id).where(
                SchoolClass.id == data.class_id,
                SchoolClass.tenant_id == tenant_id,
            )
        )).scalar_one_or_none()
        if not school_class:
            raise ValidationException("Class not found")

        template = (await db.execute(
            select(ReportTemplate.id).where(
                ReportTemplate.id == data.template_id,
                ReportTemplate.tenant_id == tenant_id,
            )
        )).scalar_one_or_none()
        if not template:
            raise ValidationException("Report template not found")

        if get_current_user_role() == Role.TEACHER.value:
            teaches = (await db.execute(
                select(TeacherClass.class_id).where(
                    TeacherClass.teacher_id == get_current_user_id(),
                    TeacherClass.class_id == data.class_id,
                )
            )).scalar_one_or_none()
            if not teaches or student.class_id != data.class_id:
                raise ValidationException("You can only create reports for students in your own classes")

    async def create_report(
        self,
        db: AsyncSession,
        data: ReportCreate,
    ) -> DailyReport:
        """Create a new report.

        When ``term_id`` is supplied on the request, we overlay a
        ``_term_summary`` block on ``report_data`` with term + academic
        year + attendance totals (owner directive 2026-10-06). This is
        a derived snapshot — if the admin edits attendance later,
        regenerate the report or re-fire the summary via
        :meth:`refresh_term_summary` (not exposed as a route yet).
        """
        from app.services import academic_terms as _terms

        tenant_id = get_tenant_id()
        user_id = get_current_user_id()

        # Validate report date: no future dates or weekends
        if data.report_date > date.today():
            raise ValidationException("Cannot create a report for a future date")
        if data.report_date.weekday() >= 5:
            raise ValidationException("Cannot create a report on weekends")

        await self._validate_report_target(db, tenant_id, data)

        report_data = dict(data.report_data or {})
        if data.term_id:
            summary = await _terms.term_report_context(
                db, tenant_id, data.student_id, data.term_id,
            )
            if summary:
                report_data["_term_summary"] = summary

        report = DailyReport(
            tenant_id=tenant_id,
            student_id=data.student_id,
            class_id=data.class_id,
            template_id=data.template_id,
            report_date=data.report_date,
            report_data=report_data,
            status=ReportStatus.DRAFT.value,
            created_by=user_id,
        )

        db.add(report)
        await db.commit()
        await db.refresh(report)

        # Reload with relationships
        return await self.get_report(db, report.id)

    async def update_report(
        self,
        db: AsyncSession,
        report_id: uuid.UUID,
        data: ReportUpdate,
    ) -> DailyReport | None:
        """Update a report (only if still draft)."""
        report = await self.get_report(db, report_id)
        if not report:
            return None

        if report.is_finalized:
            raise ValueError("Cannot update a finalized report")

        report.report_data = data.report_data
        await db.commit()

        # Re-fetch with all relationships loaded (db.refresh doesn't reload selectin relationships)
        return await self.get_report(db, report_id)

    async def finalize_report(
        self,
        db: AsyncSession,
        report_id: uuid.UUID,
        notify_parents: bool = True,
    ) -> DailyReport | None:
        """Finalize a report and optionally notify parents."""
        report = await self.get_report(db, report_id)
        if not report:
            return None

        if report.is_finalized:
            raise ValueError("Report is already finalized")

        report.status = ReportStatus.FINALIZED.value
        report.finalized_at = datetime.now(timezone.utc)
        await self._snapshot_academic_totals(db, report)
        await db.commit()

        # Send notifications to parents
        if notify_parents:
            try:
                await self._notify_parents_report_ready(db, report)
            except Exception as e:
                logger.error(f"Failed to notify parents for report {report_id}: {e}")

        # Re-fetch with all relationships loaded (db.refresh doesn't reload selectin relationships)
        return await self.get_report(db, report_id)

    async def _snapshot_academic_totals(self, db: AsyncSession, report: DailyReport) -> None:
        """Q-T3: store each subject's total marks (and name) in
        ``report_data["_academic_snapshot"]`` so a later change to the
        class's subjects or totals doesn't re-score a published card.
        Best effort: a failure never blocks finalising."""
        from app.services import report_summary as rs

        template = report.template
        sections = (template.sections if template else None) or []
        data = dict(report.report_data or {})
        if data.get(rs.SNAPSHOT_KEY) or not any(
            isinstance(s, dict) and s.get("type") == "ACADEMIC_GRADES" for s in sections
        ):
            return
        try:
            class_rows: list[dict] = []
            if report.class_id:
                from app.services.academic_service import get_academic_service
                class_rows = rs.class_subject_rows(
                    await get_academic_service().get_class_subjects(
                        db, report.class_id, light=True,
                    )
                )
            snapshot = rs.build_academic_snapshot(sections, class_rows, report.finalized_at)
            if snapshot:
                data[rs.SNAPSHOT_KEY] = snapshot
                report.report_data = data  # new dict → JSONB change is tracked
        except Exception:
            logger.exception("report %s: totals snapshot failed; finalising without it", report.id)

    async def _notify_parents_report_ready(
        self, db: AsyncSession, report: DailyReport
    ) -> None:
        """Send email and in-app notifications to parents when a report is finalized."""
        from app.services.email_service import get_email_service
        from app.services.notification_service import get_notification_service

        student = report.student
        if not student or not student.parent_students:
            logger.info(f"No parents linked to student for report {report.id}")
            return

        settings = get_settings()
        tenant = await db.get(Tenant, report.tenant_id)
        tenant_name = tenant.name if tenant else settings.app_name
        report_type = report.template.name if report.template else "Report"
        student_name = student.full_name
        report_date = report.report_date.strftime("%B %d, %Y")
        view_url = f"{settings.app_base_url}/reports/{report.id}"

        email_service = get_email_service()
        notification_service = get_notification_service()

        live = await live_parent_ids(db, student.id)
        if not live:
            return

        # A PDF problem must not stop the email.
        attachments = None
        try:
            from app.services.report_pdf import render_report_pdf, report_pdf_filename
            attachments = [{
                "filename": await report_pdf_filename(db, report),
                "content": await render_report_pdf(db, report),
            }]
        except Exception:
            logger.exception("Failed to render PDF for report %s", report.id)

        parent_ids = []
        emailed: list[uuid.UUID] = []
        for ps in student.parent_students:
            parent = ps.parent
            if not parent or not parent.is_active or parent.id not in live:
                continue

            parent_ids.append(parent.id)

            # Send email with full report content
            try:
                template_sections = report.template.sections if report.template else []
                report_sections = report.report_data.get("sections", {}) if report.report_data else {}
                message_id = await email_service.send_report_ready(
                    to=parent.email,
                    parent_name=parent.first_name,
                    student_name=student_name,
                    report_type=report_type,
                    report_date=report_date,
                    view_url=view_url,
                    tenant_name=tenant_name,
                    template_sections=template_sections,
                    report_sections=report_sections,
                    attachments=attachments,
                )
                if attachments and message_id is not None:
                    emailed.append(parent.id)
            except Exception as e:
                logger.error(f"Failed to email parent {parent.email} for report {report.id}: {e}")
            # WhatsApp mirror
            from app.services import parent_notifier
            await parent_notifier.notify_report_ready(
                db, parent,
                report_type=report_type, student_name=student_name,
                url=view_url,
            )

        await audit_emailed_pdf(
            db, document_type="report", document_id=report.id,
            student_id=report.student_id, recipient_ids=emailed,
            filename=attachments[0]["filename"] if attachments else "",
        )

        # Create in-app notifications for all parents
        if parent_ids:
            try:
                await notification_service.notify_report_finalized(
                    db=db,
                    parent_ids=parent_ids,
                    student_name=student_name,
                    report_type=report_type,
                    report_id=report.id,
                    student_id=report.student_id,
                )
            except Exception as e:
                logger.error(f"Failed to create notifications for report {report.id}: {e}")

    async def delete_report(
        self,
        db: AsyncSession,
        report_id: uuid.UUID,
    ) -> bool:
        """Soft delete a report (only if still draft)."""
        report = await self.get_report(db, report_id)
        if not report:
            return False

        if report.is_finalized:
            raise ValueError("Cannot delete a finalized report")

        report.deleted_at = datetime.now(timezone.utc)
        await db.commit()

        return True

    # ============== Statistics Methods ==============

    async def get_report_stats(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict:
        """Get report statistics for the tenant."""
        tenant_id = get_tenant_id()

        # Base query
        base_conditions = [
            DailyReport.tenant_id == tenant_id,
            DailyReport.deleted_at.is_(None),
        ]

        if class_id:
            base_conditions.append(DailyReport.class_id == class_id)
        if start_date:
            base_conditions.append(DailyReport.report_date >= start_date)
        if end_date:
            base_conditions.append(DailyReport.report_date <= end_date)

        # Total reports
        total_query = select(func.count(DailyReport.id)).where(*base_conditions)
        total = (await db.execute(total_query)).scalar() or 0

        # Draft reports
        draft_query = select(func.count(DailyReport.id)).where(
            *base_conditions,
            DailyReport.status == ReportStatus.DRAFT.value,
        )
        draft_count = (await db.execute(draft_query)).scalar() or 0

        # Finalized reports
        finalized_query = select(func.count(DailyReport.id)).where(
            *base_conditions,
            DailyReport.status == ReportStatus.FINALIZED.value,
        )
        finalized_count = (await db.execute(finalized_query)).scalar() or 0

        return {
            "total_reports": total,
            "draft_reports": draft_count,
            "finalized_reports": finalized_count,
        }


# Singleton instance
_report_service: ReportService | None = None


def get_report_service() -> ReportService:
    """Get the report service singleton."""
    global _report_service
    if _report_service is None:
        _report_service = ReportService()
    return _report_service
