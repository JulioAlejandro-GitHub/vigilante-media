from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.models.media import ClipMetadata, MediaAsset
from app.services.errors import MediaError
from app.services.frame_sequence_service import FrameSequenceResult, FrameSequenceService
from app.services.storage_client import StorageObjectStream
from app.services.video_derivative_service import ClipError, VideoDerivativeService, metadata_from_cache

if TYPE_CHECKING:
    from app.config import Settings
    from app.services.media_resolver import MediaResolver


logger = logging.getLogger(__name__)

_CLIP_CONTENT_TYPE = "video/mp4"


class ClipService:
    def __init__(
        self,
        *,
        sequence_service: FrameSequenceService,
        derivative_service: VideoDerivativeService,
        fps: float,
        api_prefix: str,
        public_base_url: str | None = None,
    ) -> None:
        self.sequence_service = sequence_service
        self.derivative_service = derivative_service
        self.fps = max(0.1, fps)
        self.api_prefix = api_prefix
        self.public_base_url = public_base_url

    @classmethod
    def from_settings(cls, settings: "Settings") -> "ClipService":
        sequence_service = FrameSequenceService(
            frames_before=settings.media_clip_frames_before,
            frames_after=settings.media_clip_frames_after,
            min_frame_count=settings.media_clip_min_frame_count,
            max_neighbor_gap_seconds=settings.media_clip_max_neighbor_gap_seconds,
        )
        derivative_service = VideoDerivativeService(
            cache_dir=settings.clip_cache_path,
            ffmpeg_bin=settings.media_clip_ffmpeg_bin,
            max_source_bytes=settings.media_clip_max_source_bytes,
        )
        return cls(
            sequence_service=sequence_service,
            derivative_service=derivative_service,
            fps=settings.media_clip_fps,
            api_prefix=settings.normalized_api_prefix,
            public_base_url=settings.public_base_url,
        )

    def metadata(
        self,
        media_id: str,
        *,
        resolver: "MediaResolver",
        base_asset: MediaAsset | None = None,
    ) -> ClipMetadata:
        cached = self._cached_metadata(media_id)
        if cached is not None:
            return self._with_url(cached)

        sequence = self.sequence_service.sequence_for(media_id, resolver=resolver, base_asset=base_asset)
        if not sequence.available:
            return self._unavailable(media_id, sequence.status, sequence=sequence)

        if not self.derivative_service.ffmpeg_available():
            return self._unavailable(media_id, "ffmpeg_unavailable", sequence=sequence)

        metadata = self._metadata_from_sequence(media_id, sequence, status="ready")
        return self._with_url(metadata)

    def serve(self, media_id: str, *, resolver: "MediaResolver") -> StorageObjectStream:
        if self.derivative_service.is_cached(media_id):
            return self.derivative_service.open_cached(media_id)

        sequence = self.sequence_service.sequence_for(media_id, resolver=resolver)
        if not sequence.available:
            raise ClipError(sequence.status, "Derived clip is not available for this media item.")

        try:
            self.derivative_service.generate(media_id, frames=sequence.frames, resolver=resolver, fps=self.fps)
        except ClipError:
            raise
        except MediaError:
            raise
        except Exception as exc:
            logger.exception("clip_generation_unexpected_error media_id=%s error_type=%s", media_id, type(exc).__name__)
            raise ClipError("clip_generation_failed", "Derived clip generation failed.") from exc
        return self.derivative_service.open_cached(media_id)

    def _cached_metadata(self, media_id: str) -> ClipMetadata | None:
        path = self.derivative_service.clip_path(media_id)
        if not path.is_file():
            return None
        payload = self.derivative_service.read_metadata(media_id)
        return metadata_from_cache(media_id, path=path, payload=payload)

    def _metadata_from_sequence(self, media_id: str, sequence: FrameSequenceResult, *, status: str) -> ClipMetadata:
        first_frame = sequence.frames[0] if sequence.frames else None
        return ClipMetadata(
            media_id=media_id,
            clip_available=True,
            clip_status=status,
            clip_url=None,
            clip_content_type=_CLIP_CONTENT_TYPE,
            clip_duration_seconds=round(len(sequence.frames) / self.fps, 3) if sequence.frames else None,
            clip_frame_count=len(sequence.frames) if sequence.frames else None,
            clip_fps=self.fps,
            clip_width=first_frame.width if first_frame else None,
            clip_height=first_frame.height if first_frame else None,
            clip_cached=False,
        )

    def _unavailable(
        self,
        media_id: str,
        status: str,
        *,
        sequence: FrameSequenceResult | None = None,
    ) -> ClipMetadata:
        first_frame = sequence.frames[0] if sequence and sequence.frames else None
        return ClipMetadata(
            media_id=media_id,
            clip_available=False,
            clip_status=status,
            clip_url=None,
            clip_content_type=None,
            clip_duration_seconds=None,
            clip_frame_count=len(sequence.frames) if sequence and sequence.frames else None,
            clip_fps=self.fps,
            clip_width=first_frame.width if first_frame else None,
            clip_height=first_frame.height if first_frame else None,
            clip_cached=False,
        )

    def _with_url(self, metadata: ClipMetadata) -> ClipMetadata:
        if not metadata.clip_available:
            return metadata
        return metadata.model_copy(update={"clip_url": self._clip_content_url(metadata.media_id)})

    def _clip_content_url(self, media_id: str) -> str:
        path = f"{self.api_prefix}/media/{media_id}/clip/content"
        if not self.public_base_url:
            return path
        return f"{self.public_base_url.rstrip('/')}{path}"


def clip_metadata_update(metadata: ClipMetadata) -> dict[str, object]:
    return {
        "clip_available": metadata.clip_available,
        "clip_status": metadata.clip_status,
        "clip_url": metadata.clip_url,
        "clip_content_type": metadata.clip_content_type,
        "clip_duration_seconds": metadata.clip_duration_seconds,
        "clip_frame_count": metadata.clip_frame_count,
        "clip_fps": metadata.clip_fps,
        "clip_width": metadata.clip_width,
        "clip_height": metadata.clip_height,
    }


def safe_clip_fallback(media_id: str, reason: str = "clip_unavailable") -> ClipMetadata:
    return ClipMetadata(media_id=media_id, clip_available=False, clip_status=reason)
