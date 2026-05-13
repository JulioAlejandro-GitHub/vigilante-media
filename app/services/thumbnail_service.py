"""
thumbnail_service.py
--------------------
Generates and caches image thumbnails on-demand.

Strategy: on-demand generation with local filesystem cache.
  1. First request: download original via MediaResolver → resize with Pillow
     → save JPEG to cache_dir/{media_id}.jpg → serve.
  2. Subsequent requests: serve directly from cache.

No new tables, no batch jobs, no MinIO writes required.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path

from app.services.errors import MediaError
from app.services.storage_client import StorageObjectStream

logger = logging.getLogger(__name__)

_SUPPORTED_IMAGE_PREFIXES = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/tiff")
_THUMBNAIL_CONTENT_TYPE = "image/jpeg"
_THUMBNAIL_SUFFIX = ".jpg"


class ThumbnailError(MediaError):
    """Raised when thumbnail generation is not possible."""


class ThumbnailService:
    """Generates and caches image thumbnails on-demand using Pillow."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        max_width: int = 320,
        max_source_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self.cache_dir = cache_dir
        self.max_width = max(16, max_width)
        self.max_source_bytes = max(1024, max_source_bytes)

    def thumbnail_path(self, media_id: str) -> Path:
        """Return the expected cache path for a given media_id."""
        safe_id = _sanitize_media_id(media_id)
        return self.cache_dir / f"{safe_id}{_THUMBNAIL_SUFFIX}"

    def is_cached(self, media_id: str) -> bool:
        """Return True if a cached thumbnail already exists on disk."""
        return self.thumbnail_path(media_id).is_file()

    def serve(self, media_id: str, *, resolver: "MediaResolver") -> StorageObjectStream:  # type: ignore[name-defined]
        """Return a StorageObjectStream for the thumbnail, generating it if needed."""
        path = self.thumbnail_path(media_id)
        if not path.is_file():
            path = self._generate(media_id, resolver=resolver)

        size = path.stat().st_size

        def _iter() -> "Iterable[bytes]":  # type: ignore[name-defined]
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk

        return StorageObjectStream(
            content=_iter(),
            content_type=_THUMBNAIL_CONTENT_TYPE,
            size_bytes=size,
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _generate(self, media_id: str, *, resolver: "MediaResolver") -> Path:  # type: ignore[name-defined]
        """Download, resize, save and return the cache path."""
        try:
            from PIL import Image, UnidentifiedImageError
        except ImportError as exc:
            raise ThumbnailError(
                "thumbnail_dependency_missing",
                "Pillow is required for thumbnail generation. Install it with: pip install Pillow",
            ) from exc

        # Resolve the original content
        stream = resolver.open_content(media_id)

        # Validate that this is a supported image type
        if not _is_image_content_type(stream.content_type):
            raise ThumbnailError(
                "thumbnail_unsupported_media_type",
                f"Thumbnails are only supported for images, not '{stream.content_type}'.",
            )

        # Read with byte limit
        data = _read_stream_with_limit(stream, self.max_source_bytes)

        # Decode and resize
        try:
            img = Image.open(io.BytesIO(data))
            img.load()  # force full decode before we discard data buffer
        except UnidentifiedImageError as exc:
            raise ThumbnailError(
                "thumbnail_decode_failed",
                "Could not decode the image to generate a thumbnail.",
            ) from exc
        except Exception as exc:
            raise ThumbnailError(
                "thumbnail_decode_failed",
                f"Image decoding failed: {exc}",
            ) from exc

        # Resize preserving aspect ratio (thumbnail only shrinks, never enlarges)
        if img.width > self.max_width:
            max_height = int(img.height * self.max_width / img.width)
            img = img.resize((self.max_width, max_height), Image.LANCZOS)

        # Convert to RGB for JPEG (handles RGBA, P modes, etc.)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        # Ensure cache directory exists
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        path = self.thumbnail_path(media_id)
        img.save(path, format="JPEG", quality=82, optimize=True)

        logger.info(
            "thumbnail_generated media_id=%s size=%dx%d",
            media_id,
            img.width,
            img.height,
        )
        logger.debug("thumbnail_generated_detail media_id=%s path=%s", media_id, path)
        return path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sanitize_media_id(media_id: str) -> str:
    """Strip characters that are unsafe for filesystem paths."""
    # Keep alphanumerics, hyphens, underscores; replace everything else with _
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in media_id)
    # Truncate to prevent excessively long filenames
    return safe[:200]


def _is_image_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    ct = content_type.lower().split(";")[0].strip()
    return any(ct.startswith(prefix) for prefix in _SUPPORTED_IMAGE_PREFIXES)


def _read_stream_with_limit(stream: StorageObjectStream, max_bytes: int) -> bytes:
    """Read all bytes from a StorageObjectStream, raising if limit exceeded."""
    buf = io.BytesIO()
    total = 0
    for chunk in stream.content:
        total += len(chunk)
        if total > max_bytes:
            if stream.close:
                stream.close()
            raise ThumbnailError(
                "thumbnail_source_too_large",
                f"Source image exceeds the maximum allowed size of {max_bytes} bytes.",
            )
        buf.write(chunk)
    if stream.close:
        stream.close()
    return buf.getvalue()
