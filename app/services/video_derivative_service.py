from __future__ import annotations

import io
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from app.models.media import ClipMetadata
from app.services.errors import MediaError
from app.services.frame_sequence_service import FrameSequenceItem
from app.services.storage_client import StorageObjectStream
from app.services.thumbnail_service import _sanitize_media_id

if TYPE_CHECKING:
    from app.services.media_resolver import MediaResolver


logger = logging.getLogger(__name__)

_CLIP_CONTENT_TYPE = "video/mp4"
_CLIP_SUFFIX = ".mp4"
_METADATA_SUFFIX = ".json"


class ClipError(MediaError):
    """Raised when a clip cannot be generated or served."""


class VideoDerivativeService:
    def __init__(
        self,
        *,
        cache_dir: Path,
        ffmpeg_bin: str = "ffmpeg",
        max_source_bytes: int = 20 * 1024 * 1024,
        command_timeout_seconds: float = 30.0,
    ) -> None:
        self.cache_dir = cache_dir
        self.ffmpeg_bin = ffmpeg_bin
        self.max_source_bytes = max(1024, max_source_bytes)
        self.command_timeout_seconds = max(1.0, command_timeout_seconds)

    def clip_path(self, media_id: str) -> Path:
        safe_id = _sanitize_media_id(media_id)
        return self.cache_dir / f"{safe_id}{_CLIP_SUFFIX}"

    def metadata_path(self, media_id: str) -> Path:
        safe_id = _sanitize_media_id(media_id)
        return self.cache_dir / f"{safe_id}{_METADATA_SUFFIX}"

    def is_cached(self, media_id: str) -> bool:
        return self.clip_path(media_id).is_file()

    def ffmpeg_available(self) -> bool:
        return shutil.which(self.ffmpeg_bin) is not None

    def read_metadata(self, media_id: str) -> dict[str, Any] | None:
        path = self.metadata_path(media_id)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def open_cached(self, media_id: str) -> StorageObjectStream:
        path = self.clip_path(media_id)
        if not path.is_file():
            raise ClipError("clip_not_found", "Derived clip is not cached.")
        return _stream_file(path)

    def generate(
        self,
        media_id: str,
        *,
        frames: list[FrameSequenceItem],
        resolver: "MediaResolver",
        fps: float,
    ) -> ClipMetadata:
        if not frames:
            raise ClipError("insufficient_frames", "A clip requires at least one source frame.")
        if fps <= 0:
            raise ClipError("invalid_clip_config", "Clip FPS must be greater than zero.")
        if not self.ffmpeg_available():
            raise ClipError("ffmpeg_unavailable", "ffmpeg is not available for clip generation.")

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        final_path = self.clip_path(media_id)
        metadata_path = self.metadata_path(media_id)

        with tempfile.TemporaryDirectory(prefix="vigilante-clip-") as tmp:
            tmp_dir = Path(tmp)
            width, height = self._write_input_frames(tmp_dir, frames, resolver=resolver)
            output_path = tmp_dir / "clip.mp4"
            command = [
                self.ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-framerate",
                _format_fps(fps),
                "-i",
                str(tmp_dir / "frame_%06d.jpg"),
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(output_path),
            ]
            try:
                result = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    timeout=self.command_timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise ClipError("clip_generation_timeout", "ffmpeg timed out while generating the clip.") from exc

            if result.returncode != 0 or not output_path.is_file():
                logger.warning(
                    "clip_generation_failed media_id=%s frame_count=%s returncode=%s",
                    media_id,
                    len(frames),
                    result.returncode,
                )
                raise ClipError(
                    "clip_generation_failed",
                    "ffmpeg could not generate the clip.",
                    details={"returncode": result.returncode},
                )

            tmp_final = final_path.with_suffix(f"{final_path.suffix}.tmp")
            shutil.copyfile(output_path, tmp_final)
            tmp_final.replace(final_path)

        metadata = ClipMetadata(
            media_id=media_id,
            clip_available=True,
            clip_status="available",
            clip_url=None,
            clip_content_type=_CLIP_CONTENT_TYPE,
            clip_duration_seconds=round(len(frames) / fps, 3),
            clip_frame_count=len(frames),
            clip_fps=fps,
            clip_width=_even_dimension(width),
            clip_height=_even_dimension(height),
            clip_cached=True,
        )
        metadata_path.write_text(json.dumps(metadata.model_dump(), indent=2, sort_keys=True), encoding="utf-8")
        logger.info("clip_generated media_id=%s frame_count=%s fps=%s", media_id, len(frames), fps)
        logger.debug("clip_generated_detail media_id=%s path=%s metadata_path=%s", media_id, final_path, metadata_path)
        return metadata

    def _write_input_frames(
        self,
        tmp_dir: Path,
        frames: list[FrameSequenceItem],
        *,
        resolver: "MediaResolver",
    ) -> tuple[int | None, int | None]:
        try:
            from PIL import Image, UnidentifiedImageError
        except ImportError as exc:
            raise ClipError(
                "clip_dependency_missing",
                "Pillow is required to normalize source frames before clip generation.",
            ) from exc

        width: int | None = None
        height: int | None = None
        for index, frame in enumerate(frames, start=1):
            stream = resolver.open_content(frame.media_id)
            data = _read_stream_with_limit(stream, self.max_source_bytes)
            try:
                image = Image.open(io.BytesIO(data))
                image.load()
            except UnidentifiedImageError as exc:
                raise ClipError(
                    "clip_frame_decode_failed",
                    "A source frame could not be decoded.",
                    details={"frame_media_id": frame.media_id},
                ) from exc
            except Exception as exc:
                raise ClipError(
                    "clip_frame_decode_failed",
                    "A source frame could not be decoded.",
                    details={"frame_media_id": frame.media_id, "error_type": type(exc).__name__},
                ) from exc

            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            if width is None or height is None:
                width, height = image.width, image.height
            image.save(tmp_dir / f"frame_{index:06d}.jpg", format="JPEG", quality=90)
        return width, height


def metadata_from_cache(media_id: str, *, path: Path, payload: dict[str, Any] | None) -> ClipMetadata:
    size_known = path.is_file()
    return ClipMetadata(
        media_id=media_id,
        clip_available=size_known,
        clip_status="available" if size_known else "clip_not_found",
        clip_url=None,
        clip_content_type=_CLIP_CONTENT_TYPE if size_known else None,
        clip_duration_seconds=_coerce_float(_payload_value(payload, "clip_duration_seconds")),
        clip_frame_count=_coerce_int(_payload_value(payload, "clip_frame_count")),
        clip_fps=_coerce_float(_payload_value(payload, "clip_fps")),
        clip_width=_coerce_int(_payload_value(payload, "clip_width")),
        clip_height=_coerce_int(_payload_value(payload, "clip_height")),
        clip_cached=size_known,
    )


def _stream_file(path: Path) -> StorageObjectStream:
    size = path.stat().st_size

    def _iter() -> Iterable[bytes]:
        with path.open("rb") as file:
            while True:
                chunk = file.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

    return StorageObjectStream(content=_iter(), content_type=_CLIP_CONTENT_TYPE, size_bytes=size)


def _read_stream_with_limit(stream: StorageObjectStream, max_bytes: int) -> bytes:
    buffer = io.BytesIO()
    total = 0
    try:
        for chunk in stream.content:
            total += len(chunk)
            if total > max_bytes:
                raise ClipError("clip_source_frame_too_large", "A source frame exceeds the configured clip size limit.")
            buffer.write(chunk)
    finally:
        if stream.close:
            stream.close()
    return buffer.getvalue()


def _format_fps(fps: float) -> str:
    if fps.is_integer():
        return str(int(fps))
    return f"{fps:.3f}".rstrip("0").rstrip(".")


def _even_dimension(value: int | None) -> int | None:
    if value is None:
        return None
    return max(2, value if value % 2 == 0 else value - 1)


def _payload_value(payload: dict[str, Any] | None, key: str) -> Any:
    if not payload:
        return None
    return payload.get(key)


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
