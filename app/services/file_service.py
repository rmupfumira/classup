"""File service for managing file uploads and R2 storage."""

import io
import logging
import mimetypes
import urllib.parse
import asyncio
import uuid
from datetime import datetime

try:
    import magic  # type: ignore
except Exception:  # libmagic not installed on this platform
    magic = None  # type: ignore

import boto3
from PIL import Image
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.services import local_storage
from app.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.models import FileEntity, User
from app.models.file_entity import FileCategory
from app.models.user import Role
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

logger = logging.getLogger(__name__)

# Max dimension for photos (longer side). Photos larger than this get resized.
PHOTO_MAX_DIMENSION = 1920
# JPEG quality for compressed photos (85 is a good balance of quality/size)
PHOTO_JPEG_QUALITY = 85


# Allowed MIME types for each category
ALLOWED_MIME_TYPES = {
    FileCategory.PHOTO: {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
    },
    FileCategory.DOCUMENT: {
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    },
    FileCategory.AVATAR: {
        "image/jpeg",
        "image/png",
        "image/webp",
    },
    FileCategory.LOGO: {
        "image/jpeg",
        "image/png",
        "image/svg+xml",
        "image/webp",
    },
}

# File extension mappings
EXTENSION_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".svg": "image/svg+xml",
}


class FileService:
    """Service for managing file uploads and R2 storage."""

    def __init__(self):
        """Initialize the S3 client for R2."""
        self._client = None

    @property
    def s3_client(self):
        """Get or create the S3 client lazily."""
        if self._client is None:
            self._client = boto3.client(
                "s3",
                endpoint_url=settings.r2_endpoint_url,
                aws_access_key_id=settings.r2_access_key_id,
                aws_secret_access_key=settings.r2_secret_access_key,
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                ),
            )
        return self._client

    def _compress_image(self, content: bytes, content_type: str) -> tuple[bytes, str]:
        """Compress and resize an image to reduce storage usage.

        Returns the (possibly compressed) content and the final content type.
        Converts PNG photos to JPEG (unless they have transparency).
        Resizes images larger than PHOTO_MAX_DIMENSION on their longest side.
        """
        try:
            img = Image.open(io.BytesIO(content))

            # Handle EXIF orientation
            try:
                from PIL import ImageOps
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass

            # Convert RGBA/P with no real transparency to RGB for JPEG
            has_alpha = img.mode in ("RGBA", "LA", "PA")
            if has_alpha:
                # Check if alpha channel is actually used
                if img.mode == "RGBA":
                    alpha = img.getchannel("A")
                    if alpha.getextrema() == (255, 255):
                        has_alpha = False

            if not has_alpha and img.mode != "RGB":
                img = img.convert("RGB")

            # Resize if larger than max dimension
            w, h = img.size
            if max(w, h) > PHOTO_MAX_DIMENSION:
                ratio = PHOTO_MAX_DIMENSION / max(w, h)
                new_size = (int(w * ratio), int(h * ratio))
                img = img.resize(new_size, Image.LANCZOS)
                logger.info(f"Resized image from {w}x{h} to {new_size[0]}x{new_size[1]}")

            # Save as JPEG (or WebP for transparent images)
            output = io.BytesIO()
            if has_alpha:
                img.save(output, format="WEBP", quality=PHOTO_JPEG_QUALITY)
                content_type = "image/webp"
            else:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.save(output, format="JPEG", quality=PHOTO_JPEG_QUALITY, optimize=True)
                content_type = "image/jpeg"

            compressed = output.getvalue()
            original_size = len(content)
            new_size_bytes = len(compressed)
            logger.info(
                f"Compressed image: {original_size:,} -> {new_size_bytes:,} bytes "
                f"({100 - (new_size_bytes / original_size * 100):.0f}% reduction)"
            )
            return compressed, content_type

        except Exception as e:
            logger.warning(f"Image compression failed, using original: {e}")
            return content, content_type

    async def upload_file(
        self,
        db: AsyncSession,
        file: UploadFile,
        category: FileCategory,
        entity_id: uuid.UUID | None = None,
    ) -> FileEntity:
        """Upload a file to R2 and create a FileEntity record.

        Args:
            db: Database session
            file: Uploaded file from FastAPI
            category: File category (PHOTO, DOCUMENT, AVATAR, LOGO)
            entity_id: Optional related entity ID (student_id, message_id, etc.)

        Returns:
            Created FileEntity
        """
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()

        # Validate file
        await self._validate_file(file, category)

        # Read file content
        content = await file.read()
        file_size = len(content)

        # Validate file size
        if file_size > settings.max_upload_size_bytes:
            raise ValidationException([{
                "field": "file",
                "message": f"File size exceeds maximum allowed ({settings.max_upload_size_mb}MB)",
            }])

        # Determine content type using magic bytes (not just extension/header)
        detected_mime = None
        if magic is not None:
            try:
                detected_mime = magic.from_buffer(content[:2048], mime=True)
            except Exception:
                detected_mime = None

        content_type = file.content_type or self._guess_content_type(file.filename)

        # If magic detected a type, use it for validation (prevents extension spoofing)
        if detected_mime:
            allowed_types = ALLOWED_MIME_TYPES.get(category, set())
            if detected_mime not in allowed_types:
                raise ValidationException([{
                    "field": "file",
                    "message": f"File content does not match allowed types for {category.value}. "
                               f"Detected: {detected_mime}",
                }])
            content_type = detected_mime

        # Compress images (photos, avatars, logos)
        if category in (FileCategory.PHOTO, FileCategory.AVATAR, FileCategory.LOGO):
            content, content_type = self._compress_image(content, content_type)
            file_size = len(content)

        # Generate storage path (use extension matching final content type)
        file_uuid = uuid.uuid4()
        if content_type == "image/jpeg":
            file_ext = ".jpeg"
        elif content_type == "image/webp":
            file_ext = ".webp"
        else:
            file_ext = self._get_extension(file.filename)
        storage_path = self._generate_storage_path(
            tenant_id, category, entity_id, file_uuid, file_ext
        )

        # Upload to R2 (or this machine's disk in local development)
        try:
            if settings.local_file_storage:
                local_storage.put(storage_path, content)
            else:
                self.s3_client.put_object(
                    Bucket=settings.r2_bucket_name,
                    Key=storage_path,
                    Body=content,
                    ContentType=content_type,
                )
        except ClientError as e:
            raise ValidationException([{
                "field": "file",
                "message": f"Failed to upload file: {str(e)}",
            }])

        # Create FileEntity record
        file_entity = FileEntity(
            tenant_id=tenant_id,
            storage_path=storage_path,
            original_name=file.filename or "unnamed_file",
            content_type=content_type,
            file_size=file_size,
            file_category=category.value,
            uploaded_by=user_id,
        )

        db.add(file_entity)
        await db.flush()
        await db.refresh(file_entity)

        return file_entity

    async def get_file(
        self,
        db: AsyncSession,
        file_id: uuid.UUID,
    ) -> FileEntity:
        """Get a file entity by ID."""
        tenant_id = get_tenant_id()

        query = (
            select(FileEntity)
            .where(
                FileEntity.id == file_id,
                FileEntity.tenant_id == tenant_id,
                FileEntity.deleted_at.is_(None),
            )
            .options(selectinload(FileEntity.uploader))
        )

        result = await db.execute(query)
        file_entity = result.scalar_one_or_none()

        if not file_entity or not await self._can_view_file(db, file_entity):
            raise NotFoundException("File")

        return file_entity

    async def _can_view_file(self, db: AsyncSession, file_entity: FileEntity) -> bool:
        """Teachers / parents may only reach a file through something they
        can already see: their own upload, a visible photo or document
        share, or a message thread they take part in."""
        role = get_current_user_role()
        if role not in (Role.TEACHER.value, Role.PARENT.value):
            return True
        user_id = get_current_user_id()
        if file_entity.uploaded_by == user_id:
            return True

        from app.models.document_share import DocumentShareFile
        from app.models.message import Message, MessageAttachment
        from app.models.photo_share import PhotoShareFile
        from app.services.document_service import get_document_service
        from app.services.message_service import get_message_service
        from app.services.photo_service import get_photo_service

        fid = file_entity.id
        checks = (
            (select(PhotoShareFile.photo_share_id).where(PhotoShareFile.file_entity_id == fid),
             get_photo_service().get_photo_share),
            (select(DocumentShareFile.document_share_id).where(DocumentShareFile.file_entity_id == fid),
             get_document_service().get_document_share),
        )
        for share_ids_q, get_share in checks:
            for share_id in (await db.execute(share_ids_q)).scalars().all():
                try:
                    await get_share(db, share_id)
                    return True
                except (ForbiddenException, NotFoundException):
                    continue

        thread_ids = (await db.execute(
            select(func.coalesce(Message.parent_message_id, Message.id))
            .join(MessageAttachment, MessageAttachment.message_id == Message.id)
            .where(MessageAttachment.file_entity_id == fid)
        )).scalars().all()
        message_service = get_message_service()
        for thread_id in thread_ids:
            if await message_service._is_thread_participant(db, thread_id, user_id):
                return True
        return False

    async def get_files(
        self,
        db: AsyncSession,
        category: FileCategory | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[FileEntity], int]:
        """Get a list of files with optional filtering."""
        tenant_id = get_tenant_id()

        query = (
            select(FileEntity)
            .where(
                FileEntity.tenant_id == tenant_id,
                FileEntity.deleted_at.is_(None),
            )
            .options(selectinload(FileEntity.uploader))
        )

        if get_current_user_role() == Role.TEACHER.value:
            query = query.where(FileEntity.uploaded_by == get_current_user_id())

        if category:
            query = query.where(FileEntity.file_category == category.value)

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination and ordering
        query = query.order_by(FileEntity.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        files = list(result.scalars().all())

        return files, total

    async def get_photos(
        self,
        db: AsyncSession,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[FileEntity], int]:
        """Get photos."""
        tenant_id = get_tenant_id()

        query = (
            select(FileEntity)
            .where(
                FileEntity.tenant_id == tenant_id,
                FileEntity.deleted_at.is_(None),
                FileEntity.file_category == FileCategory.PHOTO.value,
            )
            .options(selectinload(FileEntity.uploader))
        )

        # Count query
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination
        query = query.order_by(FileEntity.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        photos = list(result.scalars().all())

        return photos, total

    async def get_documents(
        self,
        db: AsyncSession,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[FileEntity], int]:
        """Get documents."""
        tenant_id = get_tenant_id()

        query = (
            select(FileEntity)
            .where(
                FileEntity.tenant_id == tenant_id,
                FileEntity.deleted_at.is_(None),
                FileEntity.file_category == FileCategory.DOCUMENT.value,
            )
            .options(selectinload(FileEntity.uploader))
        )

        # Count query
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination
        query = query.order_by(FileEntity.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        documents = list(result.scalars().all())

        return documents, total

    async def put_object(self, storage_path: str, content: bytes, content_type: str) -> None:
        """Store raw bytes at ``storage_path`` in R2 (callers validate first)."""
        if settings.local_file_storage:
            await asyncio.to_thread(local_storage.put, storage_path, content)
            return

        def put() -> None:
            self.s3_client.put_object(
                Bucket=settings.r2_bucket_name, Key=storage_path,
                Body=content, ContentType=content_type,
            )
        await asyncio.to_thread(put)

    async def read_bytes(self, file_entity: FileEntity) -> bytes:
        """The stored file itself (callers authorise via ``get_file``)."""
        key = file_entity.storage_path
        if settings.local_file_storage:
            return await asyncio.to_thread(local_storage.get, key)

        def fetch() -> bytes:
            obj = self.s3_client.get_object(
                Bucket=settings.r2_bucket_name, Key=key,
            )
            return obj["Body"].read()
        return await asyncio.to_thread(fetch)

    def generate_presigned_url(
        self,
        file_entity: FileEntity,
        expires_in: int = 3600,
        inline: bool = False,
    ) -> str:
        """Generate a presigned URL for downloading or viewing a file.

        Args:
            file_entity: The file entity
            expires_in: URL expiry time in seconds (default 1 hour)
            inline: If True, use inline disposition so PDFs display in browser

        Returns:
            Presigned URL string
        """
        try:
            # Sanitize filename for Content-Disposition header (RFC 5987)
            safe_name = file_entity.original_name.replace('"', '_').replace('\\', '_')
            encoded_name = urllib.parse.quote(file_entity.original_name, safe='')
            if inline:
                disposition = f"inline; filename=\"{safe_name}\"; filename*=UTF-8''{encoded_name}"
            else:
                disposition = f"attachment; filename=\"{safe_name}\"; filename*=UTF-8''{encoded_name}"

            if settings.local_file_storage:
                return local_storage.url(file_entity.storage_path, disposition, expires_in)
            url = self.s3_client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": settings.r2_bucket_name,
                    "Key": file_entity.storage_path,
                    "ResponseContentDisposition": disposition,
                },
                ExpiresIn=expires_in,
            )
            return url
        except ClientError:
            return ""

    async def delete_file(
        self,
        db: AsyncSession,
        file_id: uuid.UUID,
    ) -> bool:
        """Soft delete a file entity.

        The actual R2 object is not deleted immediately to allow for recovery.
        A background job can clean up orphaned R2 objects periodically.
        """
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()

        file_entity = await self.get_file(db, file_id)

        # Uploaders may delete their own files; school admins may delete
        # anyone's in their tenant, and every such delete is audited.
        role = get_current_user_role()
        if file_entity.uploaded_by != user_id:
            if role not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
                raise ForbiddenException("You can only delete files you uploaded")
            await self._audit_admin_delete(db, file_entity, user_id, role, tenant_id)

        file_entity.deleted_at = datetime.utcnow()
        # Knowledge versions made from this file stop being served.
        from app.services.knowledge_service import get_knowledge_service

        await get_knowledge_service().mark_source_deleted(db, file_entity.id)
        return True

    async def _audit_admin_delete(
        self,
        db: AsyncSession,
        file_entity: FileEntity,
        actor_id: uuid.UUID,
        actor_role: str | None,
        tenant_id: uuid.UUID,
    ) -> None:
        """Explicit audit row for an admin deleting someone else's file."""
        from app.models import Tenant
        from app.services.audit_service import get_audit_service

        actor = await db.get(User, actor_id)
        tenant = await db.get(Tenant, tenant_id)
        await get_audit_service().log_event(
            db,
            action="files.delete_others",
            user_id=actor_id,
            user_email=actor.email if actor else None,
            user_name=f"{actor.first_name} {actor.last_name}".strip() if actor else None,
            user_role=actor_role,
            tenant_id=tenant_id,
            tenant_name=tenant.name if tenant else None,
            resource_type="file",
            resource_id=str(file_entity.id),
            method="DELETE",
            details={
                "file_id": str(file_entity.id),
                "original_name": file_entity.original_name,
                "uploaded_by": str(file_entity.uploaded_by),
                "deleted_by": str(actor_id),
                "tenant_id": str(tenant_id),
            },
        )

    async def _validate_file(
        self,
        file: UploadFile,
        category: FileCategory,
    ) -> None:
        """Validate file type and size."""
        if not file.filename:
            raise ValidationException([{
                "field": "file",
                "message": "File name is required",
            }])

        # Check content type
        content_type = file.content_type or self._guess_content_type(file.filename)
        allowed_types = ALLOWED_MIME_TYPES.get(category, set())

        if content_type not in allowed_types:
            raise ValidationException([{
                "field": "file",
                "message": f"File type '{content_type}' is not allowed for {category.value}",
            }])

    def _guess_content_type(self, filename: str | None) -> str:
        """Guess content type from filename."""
        if not filename:
            return "application/octet-stream"

        ext = self._get_extension(filename).lower()
        return EXTENSION_MIME_MAP.get(ext) or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    def _get_extension(self, filename: str | None) -> str:
        """Get file extension including the dot."""
        if not filename or "." not in filename:
            return ""
        return "." + filename.rsplit(".", 1)[-1].lower()

    def _generate_storage_path(
        self,
        tenant_id: uuid.UUID,
        category: FileCategory,
        entity_id: uuid.UUID | None,
        file_uuid: uuid.UUID,
        file_ext: str,
    ) -> str:
        """Generate R2 storage path.

        Format: {tenant_id}/{category}/{entity_id}/{uuid}{ext}
        """
        entity_part = str(entity_id) if entity_id else "general"
        return f"{tenant_id}/{category.value}/{entity_part}/{file_uuid}{file_ext}"

def get_file_service() -> FileService:
    """Get file service instance."""
    return FileService()
