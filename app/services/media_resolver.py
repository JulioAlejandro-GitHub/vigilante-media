from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Literal

from app.config import Settings
from app.models.media import MediaAsset
from app.services.errors import MediaError
from app.services.media_id_service import media_id_for_reference, reference_from_media_id
from app.services.media_ref_parser import ParsedMediaRef, parse_media_ref
from app.services.s3_storage_service import S3StorageService, sidecar_json_key
from app.services.storage_client import LocalStorageService, StorageObjectInfo, StorageObjectStream

_THUMBNAIL_CONTENT_TYPE = "image/jpeg"
logger = logging.getLogger(__name__)


class MediaResolver:
    def __init__(
        self,
        *,
        settings: Settings,
        remote_storage: S3StorageService,
        local_storage: LocalStorageService,
    ) -> None:
        self.settings = settings
        self.remote_storage = remote_storage
        self.local_storage = local_storage

    def resolve(self, reference: str) -> MediaAsset:
        parsed = parse_media_ref(reference)
        if parsed.kind == "remote":
            asset = self._resolve_remote(parsed)
        else:
            asset = self._resolve_local(parsed)
        logger.debug(
            "media_resolved media_id=%s storage_backend=%s camera_id=%s content_type=%s size_bytes=%s",
            asset.media_id,
            asset.storage_backend,
            asset.camera_id or "",
            asset.content_type,
            asset.size_bytes,
        )
        logger.debug("media_resolved_detail media_id=%s source_ref=%s metadata=%s", asset.media_id, asset.source_ref, asset.metadata)
        return asset

    def resolve_media_id(self, media_id: str) -> MediaAsset:
        return self.resolve(reference_from_media_id(media_id))

    def open_content(self, media_id: str) -> StorageObjectStream:
        reference = reference_from_media_id(media_id)
        parsed = parse_media_ref(reference)
        if parsed.kind == "remote":
            if parsed.bucket is None or parsed.object_key is None:
                raise MediaError("invalid_media_reference", "Remote media reference is incomplete.")
            logger.info("media_content_opened media_id=%s storage_backend=s3 bucket=%s", media_id, parsed.bucket)
            logger.debug("media_content_opened_detail media_id=%s object_key=%s", media_id, parsed.object_key)
            return self.remote_storage.open_object_stream(parsed.bucket, parsed.object_key)

        info = self.local_storage.head_file(parsed)
        if info.local_path is None:
            raise MediaError("invalid_media_reference", "Local media reference is incomplete.")
        logger.info("media_content_opened media_id=%s storage_backend=local", media_id)
        logger.debug("media_content_opened_detail media_id=%s path=%s", media_id, info.local_path)
        return self.local_storage.open_file_stream(info.local_path, content_type=info.content_type)

    def _resolve_remote(self, parsed: ParsedMediaRef) -> MediaAsset:
        if parsed.bucket is None or parsed.object_key is None:
            raise MediaError("invalid_media_reference", "Remote media reference is incomplete.")
        info = self.remote_storage.head_object(parsed.bucket, parsed.object_key)
        metadata = self.remote_storage.read_json_object_if_exists(parsed.bucket, sidecar_json_key(parsed.object_key)) or {}
        canonical_ref = parsed.canonical_remote_ref
        return self._asset_from_info(
            info=info,
            canonical_ref=canonical_ref,
            source_ref=parsed.original_ref,
            storage_backend="s3",
            metadata=metadata,
        )

    def _resolve_local(self, parsed: ParsedMediaRef) -> MediaAsset:
        info = self.local_storage.head_file(parsed)
        if info.local_path is None or info.canonical_ref is None:
            raise MediaError("invalid_media_reference", "Local media reference is incomplete.")
        metadata = self.local_storage.read_json_sidecar_if_exists(info.local_path) or {}
        return self._asset_from_info(
            info=info,
            canonical_ref=info.canonical_ref,
            source_ref=parsed.original_ref,
            storage_backend="local",
            metadata=metadata,
        )

    def _asset_from_info(
        self,
        *,
        info: StorageObjectInfo,
        canonical_ref: str,
        source_ref: str,
        storage_backend: Literal["s3", "local"],
        metadata: dict[str, Any],
    ) -> MediaAsset:
        media_id = media_id_for_reference(canonical_ref)
        content_type = str(metadata.get("content_type") or info.content_type or "application/octet-stream")
        is_image = content_type.lower().startswith("image/")
        thumbnail_width, thumbnail_height = _thumbnail_dimensions(
            _coerce_int(_first_metadata_value(metadata, "width", "image_width")),
            _coerce_int(_first_metadata_value(metadata, "height", "image_height")),
            self.settings.media_thumbnail_max_width,
        )
        return MediaAsset(
            media_id=media_id,
            storage_backend=storage_backend,
            bucket=info.bucket,
            object_key=info.object_key,
            content_type=content_type,
            size_bytes=_coerce_int(metadata.get("size_bytes")) or info.size_bytes,
            captured_at=_first_datetime(metadata.get("captured_at"), _metadata_value(info, "captured-at")),
            last_modified_at=info.last_modified_at,
            camera_id=_first_string(metadata.get("camera_id"), _metadata_value(info, "camera-id")),
            checksum_sha256=_first_string(metadata.get("checksum_sha256"), metadata.get("sha256")),
            etag=info.etag,
            metadata=metadata,
            source_ref=source_ref,
            content_url=self._content_url(media_id),
            thumbnail_url=self._thumbnail_url(media_id) if is_image else None,
            thumbnail_content_type=_THUMBNAIL_CONTENT_TYPE if is_image else None,
            thumbnail_width=thumbnail_width if is_image else None,
            thumbnail_height=thumbnail_height if is_image else None,
            thumbnail_available=is_image,
            thumbnail_status="available" if is_image else "unsupported",
        )

    def _content_url(self, media_id: str) -> str:
        path = f"{self.settings.normalized_api_prefix}/media/{media_id}/content"
        if not self.settings.public_base_url:
            return path
        return f"{self.settings.public_base_url.rstrip('/')}{path}"

    def _thumbnail_url(self, media_id: str) -> str:
        path = f"{self.settings.normalized_api_prefix}/media/{media_id}/thumbnail"
        if not self.settings.public_base_url:
            return path
        return f"{self.settings.public_base_url.rstrip('/')}{path}"


def build_media_resolver(settings: Settings) -> MediaResolver:
    remote_storage = S3StorageService(
        endpoint=settings.storage_s3_endpoint,
        access_key=settings.storage_s3_access_key,
        secret_key=settings.storage_s3_secret_key,
        secure=settings.storage_s3_secure,
        connect_timeout_seconds=settings.storage_s3_connect_timeout_seconds,
        read_timeout_seconds=settings.storage_s3_read_timeout_seconds,
        chunk_size=settings.media_chunk_size,
    )
    local_storage = LocalStorageService(
        roots=settings.local_root_paths,
        enabled=settings.media_enable_local_paths,
        chunk_size=settings.media_chunk_size,
    )
    return MediaResolver(settings=settings, remote_storage=remote_storage, local_storage=local_storage)


def _metadata_value(info: StorageObjectInfo, key: str) -> str | None:
    metadata = info.user_metadata or {}
    return metadata.get(key.lower())


def _first_metadata_value(metadata: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in metadata:
            return metadata[key]
    return None


def _first_string(*values: Any) -> str | None:
    for value in values:
        if value is not None and str(value).strip():
            return str(value)
    return None


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _thumbnail_dimensions(width: int | None, height: int | None, max_width: int) -> tuple[int | None, int | None]:
    if width is None or height is None or width <= 0 or height <= 0:
        return None, None
    target_width = min(width, max(16, max_width))
    if target_width == width:
        return width, height
    target_height = max(1, round(height * target_width / width))
    return target_width, target_height


def _first_datetime(*values: Any) -> datetime | None:
    for value in values:
        parsed = _parse_datetime(value)
        if parsed is not None:
            return parsed
    return None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
