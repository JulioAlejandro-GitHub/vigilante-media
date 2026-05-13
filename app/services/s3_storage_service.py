from __future__ import annotations

import json
import logging
import mimetypes
from datetime import datetime
from typing import Any, Iterable

from app.services.errors import MediaError
from app.logging_config import compact_value
from app.services.storage_client import StorageObjectInfo, StorageObjectStream

logger = logging.getLogger(__name__)


class S3StorageService:
    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        secure: bool = False,
        client: Any | None = None,
        connect_timeout_seconds: float = 3.0,
        read_timeout_seconds: float = 15.0,
        chunk_size: int = 1024 * 64,
    ) -> None:
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self.secure = secure
        self._client = client
        self.connect_timeout_seconds = connect_timeout_seconds
        self.read_timeout_seconds = read_timeout_seconds
        self.chunk_size = chunk_size

    def head_object(self, bucket: str, object_key: str) -> StorageObjectInfo:
        try:
            stat = self._get_client().stat_object(bucket, object_key)
        except Exception as exc:
            raise self._to_media_error(exc, bucket=bucket, object_key=object_key) from exc

        user_metadata = _normalize_metadata(getattr(stat, "metadata", None))
        content_type = getattr(stat, "content_type", None) or mimetypes.guess_type(object_key)[0]
        return StorageObjectInfo(
            bucket=bucket,
            object_key=object_key,
            content_type=content_type or "application/octet-stream",
            size_bytes=getattr(stat, "size", None),
            last_modified_at=_coerce_datetime(getattr(stat, "last_modified", None)),
            etag=getattr(stat, "etag", None),
            user_metadata=user_metadata,
            canonical_ref=f"s3://{bucket}/{object_key}",
        )

    def read_json_object_if_exists(self, bucket: str, object_key: str) -> dict[str, Any] | None:
        try:
            response = self._get_client().get_object(bucket, object_key)
        except Exception as exc:
            reason = _categorize_storage_error(exc)
            if reason == "remote_object_not_found":
                return None
            raise self._to_media_error(exc, bucket=bucket, object_key=object_key) from exc

        try:
            payload = response.read()
        finally:
            _close_response(response)
        try:
            decoded = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MediaError(
                "invalid_media_metadata",
                "Remote media metadata sidecar is not valid JSON.",
                details={"bucket": bucket, "object_key": object_key},
            ) from exc
        if isinstance(decoded, dict):
            return decoded
        raise MediaError(
            "invalid_media_metadata",
            "Remote media metadata sidecar must contain a JSON object.",
            details={"bucket": bucket, "object_key": object_key},
        )

    def open_object_stream(self, bucket: str, object_key: str) -> StorageObjectStream:
        info = self.head_object(bucket, object_key)
        try:
            response = self._get_client().get_object(bucket, object_key)
        except Exception as exc:
            raise self._to_media_error(exc, bucket=bucket, object_key=object_key) from exc

        return StorageObjectStream(
            content=self._iter_response(response),
            content_type=info.content_type,
            size_bytes=info.size_bytes,
            close=lambda: _close_response(response),
        )

    def list_objects(self, bucket: str, prefix: str, *, max_objects: int = 200) -> list[StorageObjectInfo]:
        try:
            objects = self._get_client().list_objects(bucket, prefix=prefix, recursive=True)
            infos: list[StorageObjectInfo] = []
            for obj in objects:
                object_key = getattr(obj, "object_name", None)
                if not object_key:
                    continue
                infos.append(
                    StorageObjectInfo(
                        bucket=bucket,
                        object_key=str(object_key),
                        content_type=mimetypes.guess_type(str(object_key))[0] or "application/octet-stream",
                        size_bytes=getattr(obj, "size", None),
                        last_modified_at=_coerce_datetime(getattr(obj, "last_modified", None)),
                        etag=getattr(obj, "etag", None),
                        canonical_ref=f"s3://{bucket}/{object_key}",
                    )
                )
                if len(infos) >= max_objects:
                    break
            return infos
        except Exception as exc:
            raise self._to_media_error(exc, bucket=bucket, object_key=prefix) from exc

    def _iter_response(self, response: Any) -> Iterable[bytes]:
        try:
            if hasattr(response, "stream"):
                for chunk in response.stream(amt=self.chunk_size):
                    if chunk:
                        yield chunk
            else:
                while True:
                    chunk = response.read(self.chunk_size)
                    if not chunk:
                        break
                    yield chunk
        finally:
            _close_response(response)

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from minio import Minio
            from urllib3 import PoolManager, Timeout
        except ImportError as exc:
            raise RuntimeError("S3-compatible media storage requires the 'minio' package") from exc

        self._client = Minio(
            self.endpoint,
            access_key=self.access_key,
            secret_key=self.secret_key,
            secure=self.secure,
            http_client=PoolManager(
                timeout=Timeout(connect=self.connect_timeout_seconds, read=self.read_timeout_seconds),
                retries=False,
            ),
        )
        return self._client

    def _to_media_error(self, exc: Exception, *, bucket: str, object_key: str) -> MediaError:
        reason = _categorize_storage_error(exc)
        logger.warning(
            "media_storage_error endpoint=%s bucket=%s object_key=%s reason=%s error_type=%s",
            self.endpoint,
            bucket,
            compact_value(object_key),
            reason,
            type(exc).__name__,
        )
        logger.debug(
            "media_storage_error_detail endpoint=%s bucket=%s object_key=%s error=%s",
            self.endpoint,
            bucket,
            object_key,
            str(exc),
        )
        return MediaError(
            reason,
            _message_for_reason(reason),
            details={
                "bucket": bucket,
                "object_key": object_key,
                "endpoint": self.endpoint,
                "storage_error_code": getattr(exc, "code", None),
                "error_type": type(exc).__name__,
            },
        )


def sidecar_json_key(object_key: str) -> str:
    if "." not in object_key.rsplit("/", 1)[-1]:
        return f"{object_key}.json"
    return object_key.rsplit(".", 1)[0] + ".json"


def _categorize_storage_error(exc: Exception) -> str:
    code = str(getattr(exc, "code", "") or "")
    error_type = type(exc).__name__.lower()
    message = str(exc).lower()
    if code in {"NoSuchBucket", "NoSuchBucketPolicy"}:
        return "remote_bucket_not_found"
    if code in {"NoSuchKey", "NoSuchObject", "NoSuchUpload"}:
        return "remote_object_not_found"
    if code in {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken", "ExpiredToken"}:
        return "remote_storage_auth_failed"
    if "timeout" in error_type or "timeout" in message:
        return "remote_storage_timeout"
    if any(marker in error_type for marker in ["endpoint", "maxretry", "newconnection", "name_resolution", "connection"]):
        return "remote_storage_endpoint_unreachable"
    if any(marker in message for marker in ["connection refused", "name resolution", "failed to establish"]):
        return "remote_storage_endpoint_unreachable"
    return "remote_storage_error"


def _message_for_reason(reason: str) -> str:
    messages = {
        "remote_bucket_not_found": "Remote media bucket was not found.",
        "remote_object_not_found": "Remote media object was not found.",
        "remote_storage_auth_failed": "Remote media storage authentication failed.",
        "remote_storage_timeout": "Remote media storage request timed out.",
        "remote_storage_endpoint_unreachable": "Remote media storage endpoint is unreachable.",
    }
    return messages.get(reason, "Remote media storage request failed.")


def _normalize_metadata(metadata: Any) -> dict[str, str]:
    if not metadata:
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_value in dict(metadata).items():
        key = str(raw_key).lower()
        if key.startswith("x-amz-meta-"):
            key = key.removeprefix("x-amz-meta-")
        normalized[key] = str(raw_value)
    return normalized


def _coerce_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    return None


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        close()
    release = getattr(response, "release_conn", None)
    if callable(release):
        release()
