from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class MediaAsset(BaseModel):
    media_id: str
    media_type: Literal["frame"] = "frame"
    storage_backend: Literal["s3", "local"]
    bucket: str | None = None
    object_key: str
    content_type: str
    size_bytes: int | None = None
    captured_at: datetime | None = None
    last_modified_at: datetime | None = None
    camera_id: str | None = None
    checksum_sha256: str | None = None
    etag: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_ref: str
    content_url: str
    thumbnail_url: str | None = None
    thumbnail_content_type: str | None = None
    thumbnail_width: int | None = None
    thumbnail_height: int | None = None
    thumbnail_available: bool = False
    thumbnail_status: Literal["available", "unsupported"] = "unsupported"
    clip_available: bool = False
    clip_status: str = "not_requested"
    clip_url: str | None = None
    clip_content_type: str | None = None
    clip_duration_seconds: float | None = None
    clip_frame_count: int | None = None
    clip_fps: float | None = None
    clip_width: int | None = None
    clip_height: int | None = None


class ClipMetadata(BaseModel):
    media_id: str
    clip_available: bool = False
    clip_status: str
    clip_url: str | None = None
    clip_content_type: str | None = None
    clip_duration_seconds: float | None = None
    clip_frame_count: int | None = None
    clip_fps: float | None = None
    clip_width: int | None = None
    clip_height: int | None = None
    clip_cached: bool = False


class HealthResponse(BaseModel):
    status: Literal["ok"]
    app: str
    env: str
