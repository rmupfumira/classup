"""Android / iOS app installations and their signed-in sessions.

See docs/mobile-architecture-assessment.md §4–5 and ADR-0003/0004.

* ``app_installations`` — one row per app install. **Platform-wide** (no
  ``tenant_id``) and holds no personal data: the public half of a P-256 key
  whose private half never leaves the phone's secure hardware. A reinstall
  gets a new row.
* ``device_sessions`` — one row per sign-in of a school user on an
  installation. Tenant-scoped with row-level security. Its id is the
  ``sid`` claim in the tokens; revoking the row ends that device's session
  (checked by AuthMiddleware) without touching the user's other devices.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel, TenantScopedModel

PLATFORMS = ("ANDROID", "IOS")


class AppInstallation(BaseModel):
    __tablename__ = "app_installations"

    platform: Mapped[str] = mapped_column(String(10), nullable=False)
    # SubjectPublicKeyInfo (DER), base64. Verifies X-ClassUp-Signature.
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    app_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    os_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    push_provider: Mapped[str | None] = mapped_column(String(10), nullable=True)
    push_token: Mapped[str | None] = mapped_column(String(4096), nullable=True, unique=True)
    push_token_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<AppInstallation {self.id} {self.platform}>"


class DeviceSession(TenantScopedModel):
    __tablename__ = "device_sessions"
    __table_args__ = (
        Index("ix_device_sessions_user", "tenant_id", "user_id"),
        Index("ix_device_sessions_installation", "installation_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    installation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_installations.id", ondelete="CASCADE"),
        nullable=False,
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # What the app build said it can do at sign-in (X-ClassUp-Capabilities).
    capabilities: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and self.deleted_at is None

    def __repr__(self) -> str:
        return f"<DeviceSession {self.id} user={self.user_id}>"


class AppPushToken(TenantScopedModel):
    """A phone's Firebase (FCM) / APNs token, owned by whoever last signed
    in on it. Registered by the app's page while signed in; a token moves
    to the new user when someone else signs in on the same phone. Deleted
    on sign-out and when the push service says it is dead."""

    __tablename__ = "app_push_tokens"
    __table_args__ = (Index("ix_app_push_tokens_user", "tenant_id", "user_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    platform: Mapped[str] = mapped_column(String(10), nullable=False)
    provider: Mapped[str] = mapped_column(String(10), nullable=False, server_default="FCM")
    token: Mapped[str] = mapped_column(String(4096), nullable=False, unique=True)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False,
    )
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)

    def __repr__(self) -> str:
        return f"<AppPushToken {self.id} user={self.user_id}>"
