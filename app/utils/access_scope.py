"""Role-level row scoping shared by services.

Tenant isolation is applied by each caller; these helpers add the
second layer from the permission matrix: teachers see their own
classes, parents see their own linked children, admins see the tenant.
"""

import uuid

from sqlalchemy import Date, and_, cast, false, or_, select

from app.models.academic import ClassSubjectTeacher
from app.models.enrollment import StudentEnrollment
from app.models.parent_access import link_is_live
from app.models.school_class import SchoolClass, TeacherClass
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import Role
from app.utils.tenant_context import get_current_user_id, get_current_user_role


def teacher_class_ids(teacher_id: uuid.UUID):
    """Subquery of classes the teacher is a general class teacher of.

    Subject-teacher rows (ClassSubjectTeacher) deliberately don't count:
    they grant access to that one subject's marking, not the whole class.
    """
    return select(TeacherClass.class_id).where(TeacherClass.teacher_id == teacher_id)


def subject_teacher_pairs(teacher_id: uuid.UUID):
    """Subquery of (class_id, subject_id) the teacher marks as a subject
    teacher, only while the tenant has subject-teacher mode on."""
    return (
        select(ClassSubjectTeacher.class_id, ClassSubjectTeacher.subject_id)
        .join(SchoolClass, SchoolClass.id == ClassSubjectTeacher.class_id)
        .join(Tenant, Tenant.id == SchoolClass.tenant_id)
        .where(
            ClassSubjectTeacher.teacher_id == teacher_id,
            Tenant.settings["subject_teacher_enabled"].as_boolean().is_(True),
        )
    )


def parent_student_ids(parent_id: uuid.UUID):
    """Subquery of student ids linked to the parent."""
    return select(ParentStudent.student_id).where(ParentStudent.parent_id == parent_id)


def viewer_student_ids():
    """Subquery of student ids the current user may see, or None for
    unrestricted roles (admins, super admins, background jobs)."""
    role = get_current_user_role()
    if role == Role.TEACHER.value:
        return select(Student.id).where(
            Student.class_id.in_(teacher_class_ids(get_current_user_id()))
        )
    if role == Role.PARENT.value:
        return parent_student_ids(get_current_user_id())
    return None


def child_was_in_class(parent_id: uuid.UUID, class_col, created_col):
    """Condition: something shared with a class while one of the parent's
    children was in it.

    Classes keep the same record year after year, so matching on the
    child's current class alone would show last year's group's content.
    """
    day = cast(created_col, Date)
    in_class_then = (
        select(StudentEnrollment.id)
        .join(ParentStudent, ParentStudent.student_id == StudentEnrollment.student_id)
        .join(Student, Student.id == StudentEnrollment.student_id)
        .where(
            ParentStudent.parent_id == parent_id,
            link_is_live(),
            Student.deleted_at.is_(None),
            StudentEnrollment.class_id == class_col,
            StudentEnrollment.start_date <= day,
            or_(StudentEnrollment.end_date.is_(None), StudentEnrollment.end_date > day),
        )
    )
    # A student with no recorded history: the current class is all we know.
    no_history = (
        select(ParentStudent.id)
        .join(Student, Student.id == ParentStudent.student_id)
        .where(
            ParentStudent.parent_id == parent_id,
            Student.class_id == class_col,
            Student.is_active.is_(True),
            Student.deleted_at.is_(None),
            ~select(StudentEnrollment.id)
            .where(StudentEnrollment.student_id == Student.id)
            .correlate(Student).exists(),
        )
    )
    table = class_col.class_
    return or_(in_class_then.correlate(table).exists(), no_history.correlate(table).exists())


def parent_still_has_child(user_id_col):
    """Condition: not a parent whose only children here have left."""
    links = (
        select(ParentStudent.id)
        .join(Student, Student.id == ParentStudent.student_id)
        .where(ParentStudent.parent_id == user_id_col)
        .correlate(user_id_col.class_)
    )
    return or_(
        ~links.exists(),
        links.where(Student.is_active.is_(True), Student.deleted_at.is_(None)).exists(),
    )


def scope_to_viewer(query, *, student_col=None, class_col=None):
    """Restrict ``query`` to rows the current user may see.

    Teachers are matched on ``class_col`` when given (falling back to
    the student's current class), parents on ``student_col``. A role
    whose column isn't supplied is denied everything rather than
    silently seeing the whole tenant.
    """
    role = get_current_user_role()
    if role == Role.TEACHER.value:
        if class_col is not None:
            return query.where(class_col.in_(teacher_class_ids(get_current_user_id())))
        if student_col is not None:
            return query.where(student_col.in_(viewer_student_ids()))
        return query.where(false())
    if role == Role.PARENT.value:
        if student_col is not None:
            return query.where(student_col.in_(parent_student_ids(get_current_user_id())))
        return query.where(false())
    return query
