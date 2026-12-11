"""SQLAlchemy models for ClassUp v2."""

from app.models.base import Base, BaseModel, TenantScopedModel, TimestampMixin, SoftDeleteMixin
from app.models.tenant import Tenant, EducationType, get_default_tenant_settings
from app.models.user import User, Role
from app.models.student import Student, ParentStudent, Gender, AgeGroup
from app.models.school_class import SchoolClass, TeacherClass
from app.models.attendance import AttendanceEvent, AttendanceRecord, AttendanceStatus
from app.models.absence_report import AbsenceReport, AbsenceReportStatus, AbsenceReason
from app.models.report import (
    DailyReport,
    ReportTemplate,
    ReportTemplateGradeLevel,
    ReportType,
    ReportFrequency,
    ReportStatus,
    get_default_daycare_template_sections,
)
from app.models.grade_level import GradeLevel
from app.models.file_entity import FileEntity, FileCategory
from app.models.invitation import ParentInvitation, InvitationStatus, generate_invitation_code
from app.models.teacher_invitation import TeacherInvitation
from app.models.message import Message, MessageAttachment, MessageRecipient, MessageStatus, MessageType
from app.models.notification import Notification, NotificationType
from app.models.announcement import Announcement, AnnouncementDismissal, AnnouncementLevel, AnnouncementSeverity
from app.models.photo_share import PhotoShare, PhotoShareFile, PhotoShareTag
from app.models.document_share import DocumentShare, DocumentShareFile, DocumentShareTag, DocumentShareScope
from app.models.webhook import (
    WebhookEndpoint,
    WebhookEvent,
    WebhookEventType,
    WebhookEventStatus,
    generate_webhook_secret,
)
from app.models.import_job import BulkImportJob, ImportType, ImportStatus
from app.models.academic import (
    Subject,
    ClassSubject,
    ClassSubjectTeacher,
    GradeLevelSubject,
    StudentSubjectOverride,
    GradingSystem,
)
from app.models.system_settings import SystemSettings
from app.models.billing import (
    BillingFeeAdjustment,
    BillingFeeAssignment,
    BillingFeeCategory,
    BillingFeeItem,
    BillingInvoice,
    BillingInvoiceCounter,
    BillingInvoiceItem,
    BillingCreditNote,
    BillingNumberCounter,
    BillingPayment,
    BillingPaymentAllocation,
    BillingRefund,
    FeeFrequency,
    FeeAppliesTo,
    InvoiceStatus,
    PaymentMethod,
)
from app.models.billing_reminder import BillingReminderHold, BillingReminderLog
from app.models.billing_plan import (
    BillingPaymentPlan,
    BillingPlanInstalment,
    BillingPlanInvoice,
    PlanFrequency,
    PlanStatus,
)
from app.models.subscription import (
    SubscriptionPlan,
    TenantSubscription,
    PlatformInvoice,
    PlatformEftPayment,
    PaymentEventRecord,
    PaymentEventOutcome,
    SubscriptionStatus,
    PlatformInvoiceStatus,
    EftPaymentStatus,
)
from app.models.timetable import (
    TimetableConfig,
    Timetable,
    TimetableEntry,
    DEFAULT_DAYS,
    get_default_periods,
)
from app.models.audit import AuditLog, AuditLevel
from app.models.exam import Exam, ExamSubject, ExamResult, ExamStatus
from app.models.accounting import (
    AccountType,
    AccountingTransaction,
    BankAccount,
    BankAccountType,
    ChartAccount,
    TransactionType,
    Vendor,
)
from app.models.push_subscription import PushSubscription
from app.models.mobile_app import AppInstallation, AppPushToken, DeviceSession
from app.models.school_calendar import Automation, AutomationRun, CalendarItem
from app.models.staff_responsibility import StaffResponsibility
from app.models.assessment import (
    AssessmentSeries,
    RankingRun,
    SubjectComment,
    SubjectStructure,
    SubjectSubmission,
)
from app.models.report_card import ReportCard, ReportCardVersion
from app.models.whatsapp_inbound import WhatsAppInboundMessage
from app.models.whatsapp_outbound import WhatsAppOutboundMessage
from app.models.whatsapp_link_code import WhatsAppLinkCode
from app.models.whatsapp_outbound_attempt import WhatsAppOutboundAttempt
from app.models.whatsapp_delivery_event import WhatsAppDeliveryEvent
from app.models.whatsapp_bot_turn import WhatsAppBotTurn
from app.models.whatsapp_conversation import WhatsAppConversation
from app.models.knowledge_article import KnowledgeArticle  # legacy, unused (K1)
from app.models.knowledge import (
    KnowledgeChunk, KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeEvent,
    KnowledgeSection,
)
from app.models.ai_tool_calls import AIToolCall
from app.models.job_dead_letter import JobDeadLetter
from app.models.notification_outbox import NotificationOutbox
from app.models.school_event import (
    SchoolEvent, EventRsvp, EventType, EventScope, RsvpResponse,
)
from app.models.enrollment import (
    EnrollmentOutcome,
    RolloverStatus,
    StudentEnrollment,
    YearRollover,
    YearRolloverItem,
)
import app.models.parent_access  # noqa: E402,F401  (registers the rule)

__all__ = [
    # Enrolment history / year end
    "EnrollmentOutcome",
    "RolloverStatus",
    "StudentEnrollment",
    "YearRollover",
    "YearRolloverItem",
    # Base
    "Base",
    "BaseModel",
    "TenantScopedModel",
    "TimestampMixin",
    "SoftDeleteMixin",
    # Tenant
    "Tenant",
    "EducationType",
    "get_default_tenant_settings",
    # User
    "User",
    "Role",
    # Student
    "Student",
    "ParentStudent",
    "Gender",
    "AgeGroup",
    # School Class
    "SchoolClass",
    "TeacherClass",
    # Attendance
    "AttendanceRecord",
    "AttendanceEvent",
    "AttendanceStatus",
    "AbsenceReport",
    "AbsenceReportStatus",
    "AbsenceReason",
    # Report
    "DailyReport",
    "ReportTemplate",
    "ReportTemplateGradeLevel",
    "ReportType",
    "ReportFrequency",
    "ReportStatus",
    "get_default_daycare_template_sections",
    # Grade Level
    "GradeLevel",
    # File
    "FileEntity",
    "FileCategory",
    # Invitation
    "ParentInvitation",
    "InvitationStatus",
    "generate_invitation_code",
    "TeacherInvitation",
    # Message
    "Message",
    "MessageRecipient",
    "MessageAttachment",
    "MessageType",
    "MessageStatus",
    # Notification
    "Notification",
    "NotificationType",
    # Announcement
    "Announcement",
    "AnnouncementDismissal",
    "AnnouncementLevel",
    "AnnouncementSeverity",
    # Photo Share
    "PhotoShare",
    "PhotoShareFile",
    "PhotoShareTag",
    # Document Share
    "DocumentShare",
    "DocumentShareFile",
    "DocumentShareTag",
    "DocumentShareScope",
    # Webhook
    "WebhookEndpoint",
    "WebhookEvent",
    "WebhookEventType",
    "WebhookEventStatus",
    "generate_webhook_secret",
    # Import
    "BulkImportJob",
    "ImportType",
    "ImportStatus",
    # Academic
    "Subject",
    "ClassSubject",
    "ClassSubjectTeacher",
    "GradeLevelSubject",
    "StudentSubjectOverride",
    "GradingSystem",
    # System Settings
    "SystemSettings",
    # Billing
    "BillingFeeAdjustment",
    "BillingReminderHold",
    "BillingReminderLog",
    "BillingPaymentPlan",
    "BillingPlanInstalment",
    "BillingPlanInvoice",
    "PlanFrequency",
    "PlanStatus",
    "BillingFeeAssignment",
    "BillingFeeCategory",
    "BillingFeeItem",
    "BillingInvoice",
    "BillingInvoiceCounter",
    "BillingInvoiceItem",
    "BillingPayment",
    "BillingPaymentAllocation",
    "BillingCreditNote",
    "BillingRefund",
    "BillingNumberCounter",
    "FeeFrequency",
    "FeeAppliesTo",
    "InvoiceStatus",
    "PaymentMethod",
    # Subscription
    "SubscriptionPlan",
    "TenantSubscription",
    "PlatformInvoice",
    "PlatformEftPayment",
    "PaymentEventRecord",
    "PaymentEventOutcome",
    "SubscriptionStatus",
    "PlatformInvoiceStatus",
    "EftPaymentStatus",
    # Timetable
    "TimetableConfig",
    "Timetable",
    "TimetableEntry",
    "DEFAULT_DAYS",
    "get_default_periods",
    # Audit
    "AuditLog",
    "AuditLevel",
    # Accounting
    "AccountType",
    "AccountingTransaction",
    "BankAccount",
    "BankAccountType",
    "ChartAccount",
    "TransactionType",
    "Vendor",
    # Push notifications
    "PushSubscription",
    "AppInstallation",
    "AppPushToken",
    "DeviceSession",
    "CalendarItem",
    "Automation",
    "AutomationRun",
    "StaffResponsibility",
    "AssessmentSeries",
    "SubjectStructure",
    "SubjectSubmission",
    "RankingRun",
    "ReportCard",
    "ReportCardVersion",
    "SubjectComment",
    "WhatsAppInboundMessage",
    "WhatsAppOutboundMessage",
    "WhatsAppLinkCode",
    "WhatsAppOutboundAttempt",
    "WhatsAppDeliveryEvent",
    "WhatsAppBotTurn",
    "WhatsAppConversation",
    "KnowledgeArticle",
    "KnowledgeChunk",
    "KnowledgeDocument",
    "KnowledgeDocumentVersion",
    "KnowledgeEvent",
    "KnowledgeSection",
    "AIToolCall",
    "JobDeadLetter",
    "NotificationOutbox",
    # School events
    "SchoolEvent",
    "EventRsvp",
    "EventType",
    "EventScope",
    "RsvpResponse",
]
