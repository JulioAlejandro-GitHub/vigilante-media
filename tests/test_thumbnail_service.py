"""Tests for ThumbnailService: generation, caching, fallbacks, and HTTP endpoint."""
from __future__ import annotations

import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.errors import MediaError
from app.services.media_id_service import media_id_for_reference
from app.services.media_resolver import MediaResolver
from app.services.storage_client import LocalStorageService, StorageObjectInfo, StorageObjectStream
from app.services.thumbnail_service import ThumbnailService, ThumbnailError, _sanitize_media_id
from app.routes.media import get_media_resolver, get_thumbnail_service


# ---------------------------------------------------------------------------
# Helpers: minimal JPEG and PNG in-memory images
# ---------------------------------------------------------------------------


def _make_jpeg_bytes(width: int = 640, height: int = 480) -> bytes:
    """Create a minimal in-memory JPEG image using Pillow."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required for thumbnail tests")
    Image = PIL
    img = Image.new("RGB", (width, height), color=(100, 150, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_png_bytes(width: int = 800, height: int = 600) -> bytes:
    """Create a minimal in-memory PNG image using Pillow."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required for thumbnail tests")
    Image = PIL
    img = Image.new("RGBA", (width, height), color=(200, 100, 50, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Unit tests: ThumbnailService
# ---------------------------------------------------------------------------


def test_thumbnail_service_generates_jpeg_from_image(tmp_path: Path) -> None:
    """Generates a JPEG thumbnail from a JPEG source image."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")
    Image = PIL

    source = _make_jpeg_bytes(640, 480)
    resolver = _resolver_with_bytes("test-media-id", source, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    stream = svc.serve("test-media-id", resolver=resolver)
    thumbnail_bytes = b"".join(stream.content)

    assert stream.content_type == "image/jpeg"
    assert len(thumbnail_bytes) > 0

    # Verify dimensions
    img = Image.open(io.BytesIO(thumbnail_bytes))
    assert img.width <= 320
    # Aspect ratio preserved: original 640x480 → 320x240
    assert img.height == 240


def test_thumbnail_service_serves_from_cache_on_second_call(tmp_path: Path) -> None:
    """After first generation, subsequent calls serve from disk cache without re-processing."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")

    source = _make_jpeg_bytes(640, 480)
    resolver = _resolver_with_bytes("cache-test-id", source, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    # First call: generates thumbnail
    svc.serve("cache-test-id", resolver=resolver)
    assert svc.is_cached("cache-test-id")

    # Patch resolver to fail: if called again, it would raise
    failing_resolver = _failing_resolver()

    # Second call must succeed using cache (resolver not invoked)
    stream2 = svc.serve("cache-test-id", resolver=failing_resolver)
    data2 = b"".join(stream2.content)
    assert len(data2) > 0


def test_thumbnail_service_resizes_large_image(tmp_path: Path) -> None:
    """Source image larger than max_width is correctly downscaled."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")
    Image = PIL

    source = _make_jpeg_bytes(1280, 720)
    resolver = _resolver_with_bytes("large-img-id", source, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    stream = svc.serve("large-img-id", resolver=resolver)
    data = b"".join(stream.content)

    img = Image.open(io.BytesIO(data))
    assert img.width == 320
    assert img.height == 180  # 720 * 320 / 1280


def test_thumbnail_service_does_not_upscale_small_image(tmp_path: Path) -> None:
    """Source image smaller than max_width is served without enlarging."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")
    Image = PIL

    source = _make_jpeg_bytes(100, 75)
    resolver = _resolver_with_bytes("small-img-id", source, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    stream = svc.serve("small-img-id", resolver=resolver)
    data = b"".join(stream.content)

    img = Image.open(io.BytesIO(data))
    # Must not enlarge beyond original width
    assert img.width <= 100


def test_thumbnail_service_converts_png_rgba_to_rgb(tmp_path: Path) -> None:
    """PNG RGBA images are converted to RGB for JPEG output without errors."""
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")
    Image = PIL

    source = _make_png_bytes(640, 480)
    resolver = _resolver_with_bytes("png-rgba-id", source, "image/png", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    stream = svc.serve("png-rgba-id", resolver=resolver)
    data = b"".join(stream.content)

    img = Image.open(io.BytesIO(data))
    assert img.mode == "RGB"
    assert stream.content_type == "image/jpeg"


def test_thumbnail_service_raises_for_non_image_content_type(tmp_path: Path) -> None:
    """Non-image content types raise ThumbnailError with unsupported_media_type reason."""
    resolver = _resolver_with_bytes("pdf-id", b"%PDF-1.4", "application/pdf", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    with pytest.raises(ThumbnailError) as exc_info:
        svc.serve("pdf-id", resolver=resolver)

    assert exc_info.value.reason == "thumbnail_unsupported_media_type"


def test_thumbnail_service_raises_for_missing_media(tmp_path: Path) -> None:
    """MediaError propagates when resolver cannot find the asset."""
    resolver = _failing_resolver()
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    with pytest.raises(MediaError) as exc_info:
        svc.serve("nonexistent-id", resolver=resolver)

    assert exc_info.value.reason == "remote_object_not_found"


def test_thumbnail_service_raises_when_source_too_large(tmp_path: Path) -> None:
    """Images exceeding max_source_bytes raise ThumbnailError."""
    large_data = b"\x00" * (5 * 1024 * 1024)  # 5 MB of zeros (not valid image)
    resolver = _resolver_with_bytes("big-id", large_data, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320, max_source_bytes=1024)

    with pytest.raises(ThumbnailError) as exc_info:
        svc.serve("big-id", resolver=resolver)

    assert exc_info.value.reason == "thumbnail_source_too_large"


def test_sanitize_media_id_strips_unsafe_chars() -> None:
    assert _sanitize_media_id("abc-123_ok.jpg") == "abc-123_ok.jpg"
    assert _sanitize_media_id("path/to/../sneaky") == "path_to_.._sneaky"
    assert "/" not in _sanitize_media_id("s3://bucket/key.jpg")


# ---------------------------------------------------------------------------
# Integration tests: HTTP endpoint /thumbnail
# ---------------------------------------------------------------------------


def test_thumbnail_endpoint_returns_jpeg(tmp_path: Path) -> None:
    """GET /{media_id}/thumbnail returns 200 JPEG for a valid image asset."""
    pytest.importorskip("PIL.Image", reason="Pillow required")

    source = _make_jpeg_bytes(640, 480)
    resolver = _resolver_with_bytes("media-endpoint-id", source, "image/jpeg", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    client = _api_client(resolver, svc)
    media_id = media_id_for_reference("s3://vigilante-frames/frames/cam01/endpoint.jpg")

    # We need a real resolver bound to this specific media_id
    source2 = _make_jpeg_bytes(640, 480)
    resolver2 = _fake_remote_resolver_for_id(media_id, source2, "image/jpeg", tmp_path)
    client2 = _api_client(resolver2, svc)

    response = client2.get(f"/api/v1/media/{media_id}/thumbnail")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert len(response.content) > 0


def test_thumbnail_endpoint_returns_415_for_non_image(tmp_path: Path) -> None:
    """GET /{media_id}/thumbnail returns 415 when asset is not an image."""
    source = b"Not an image at all"
    media_id = media_id_for_reference("s3://vigilante-frames/frames/cam01/document.pdf")
    resolver = _fake_remote_resolver_for_id(media_id, source, "application/pdf", tmp_path)
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    client = _api_client(resolver, svc)
    response = client.get(f"/api/v1/media/{media_id}/thumbnail")
    assert response.status_code == 415


def test_thumbnail_endpoint_returns_404_for_unknown_id(tmp_path: Path) -> None:
    """GET /{media_id}/thumbnail returns 404 when media_id doesn't exist."""
    from app.services.media_id_service import media_id_for_reference
    missing_id = media_id_for_reference("s3://vigilante-frames/frames/missing.jpg")
    resolver = _resolver_with_failure(missing_id, "remote_object_not_found")
    svc = ThumbnailService(cache_dir=tmp_path / "cache", max_width=320)

    client = _api_client(resolver, svc)
    response = client.get(f"/api/v1/media/{missing_id}/thumbnail")
    assert response.status_code == 404


def test_resolve_endpoint_includes_thumbnail_url() -> None:
    """GET /resolve returns thumbnail_url for image assets."""
    source = _make_jpeg_bytes(320, 240)

    @dataclass(frozen=True)
    class Obj:
        body: bytes
        content_type: str = "image/jpeg"
        metadata: dict | None = None
        last_modified: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class FakeRemote:
        def __init__(self):
            self.objects = {
                ("vigilante-frames", "frames/cam01/frame.jpg"): Obj(body=source),
                ("vigilante-frames", "frames/cam01/frame.json"): Obj(
                    body=json.dumps({}).encode(),
                    content_type="application/json",
                ),
            }

        def head_object(self, bucket, object_key):
            obj = self.objects.get((bucket, object_key))
            if obj is None:
                raise MediaError("remote_object_not_found", "not found")
            return StorageObjectInfo(
                bucket=bucket, object_key=object_key,
                content_type=obj.content_type,
                size_bytes=len(obj.body),
                last_modified_at=obj.last_modified,
                etag="fake",
                user_metadata={},
                canonical_ref=f"s3://{bucket}/{object_key}",
            )

        def read_json_object_if_exists(self, bucket, object_key):
            obj = self.objects.get((bucket, object_key))
            if obj is None:
                return None
            try:
                return json.loads(obj.body.decode())
            except Exception:
                return None

        def open_object_stream(self, bucket, object_key):
            obj = self.objects[(bucket, object_key)]
            return StorageObjectStream(content=iter([obj.body]), content_type=obj.content_type, size_bytes=len(obj.body))

    settings = Settings(public_base_url=None, media_local_roots="")
    resolver = MediaResolver(settings=settings, remote_storage=FakeRemote(), local_storage=LocalStorageService(roots=[], enabled=False))

    app = create_app()
    app.dependency_overrides[get_media_resolver] = lambda: resolver
    client = TestClient(app)

    response = client.get("/api/v1/media/resolve", params={"ref": "s3://vigilante-frames/frames/cam01/frame.jpg"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["thumbnail_url"] is not None
    assert payload["thumbnail_url"].endswith(f"/api/v1/media/{payload['media_id']}/thumbnail")
    assert payload["thumbnail_content_type"] == "image/jpeg"
    assert payload["thumbnail_available"] is True
    assert payload["thumbnail_status"] == "available"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _resolver_with_bytes(
    media_id: str,
    data: bytes,
    content_type: str,
    tmp_path: Path,
) -> "FakeDirectResolver":
    return _FakeDirectResolver(media_id=media_id, data=data, content_type=content_type)


def _fake_remote_resolver_for_id(
    media_id: str,
    data: bytes,
    content_type: str,
    tmp_path: Path,
) -> "_FakeDirectResolver":
    return _FakeDirectResolver(media_id=media_id, data=data, content_type=content_type)


def _failing_resolver() -> "_FailingResolver":
    return _FailingResolver()


def _resolver_with_failure(media_id: str, reason: str) -> "_FailingResolver":
    return _FailingResolver(reason=reason)


def _api_client(resolver: Any, svc: ThumbnailService) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_media_resolver] = lambda: resolver
    app.dependency_overrides[get_thumbnail_service] = lambda: svc
    return TestClient(app)


class _FakeDirectResolver:
    """Minimal resolver that serves a specific byte payload as content."""

    def __init__(self, *, media_id: str, data: bytes, content_type: str) -> None:
        self._media_id = media_id
        self._data = data
        self._content_type = content_type

    def open_content(self, media_id: str) -> StorageObjectStream:
        if media_id != self._media_id:
            raise MediaError("remote_object_not_found", f"No such media_id: {media_id}")
        return StorageObjectStream(
            content=iter([self._data]),
            content_type=self._content_type,
            size_bytes=len(self._data),
        )

    # Satisfy duck-typing for other resolver methods (not called in thumbnail path)
    def resolve(self, ref: str):
        raise NotImplementedError

    def resolve_media_id(self, media_id: str):
        raise NotImplementedError


class _FailingResolver:
    def __init__(self, reason: str = "remote_object_not_found") -> None:
        self._reason = reason

    def open_content(self, media_id: str) -> StorageObjectStream:
        raise MediaError(self._reason, f"Simulated failure: {self._reason}")

    def resolve(self, ref: str):
        raise NotImplementedError

    def resolve_media_id(self, media_id: str):
        raise NotImplementedError
