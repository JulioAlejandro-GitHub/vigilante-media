from __future__ import annotations

import io
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models.media import ClipMetadata
from app.routes.media import get_clip_service, get_media_resolver
from app.services.clip_service import ClipService
from app.services.errors import MediaError
from app.services.frame_sequence_service import FrameSequenceService
from app.services.media_resolver import MediaResolver
from app.services.storage_client import LocalStorageService, StorageObjectStream
from app.services.video_derivative_service import VideoDerivativeService


CAMERA_ID = "11111111-1111-1111-1111-111111111111"


def test_frame_sequence_service_selects_same_camera_neighbors(tmp_path: Path) -> None:
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frames = [_write_frame(root, CAMERA_ID, base_time + timedelta(seconds=index), index) for index in range(5)]
    _write_frame(root, "22222222-2222-2222-2222-222222222222", base_time + timedelta(seconds=2), 99)
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frames[2]))
    service = FrameSequenceService(frames_before=1, frames_after=2, min_frame_count=2, max_neighbor_gap_seconds=10)

    sequence = service.sequence_for(base_asset.media_id, resolver=resolver, base_asset=base_asset)

    assert sequence.available is True
    assert sequence.status == "available"
    assert [item.object_key for item in sequence.frames] == [
        f"frames/{CAMERA_ID}/2026/01/01/12-00-01-000_s000001_f000001.jpg",
        f"frames/{CAMERA_ID}/2026/01/01/12-00-02-000_s000002_f000002.jpg",
        f"frames/{CAMERA_ID}/2026/01/01/12-00-03-000_s000003_f000003.jpg",
        f"frames/{CAMERA_ID}/2026/01/01/12-00-04-000_s000004_f000004.jpg",
    ]


def test_clip_service_reports_metadata_for_derivable_sequence(tmp_path: Path) -> None:
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frames = [_write_frame(root, CAMERA_ID, base_time + timedelta(seconds=index), index) for index in range(3)]
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frames[1]))
    clip_service = _clip_service(tmp_path, derivative=_FakeDerivativeService(cache_dir=tmp_path / "clips"))

    metadata = clip_service.metadata(base_asset.media_id, resolver=resolver, base_asset=base_asset)

    assert metadata.clip_available is True
    assert metadata.clip_status == "ready"
    assert metadata.clip_url is not None
    assert metadata.clip_content_type == "video/mp4"
    assert metadata.clip_frame_count == 3
    assert metadata.clip_duration_seconds == 1.5
    assert metadata.clip_fps == 2
    assert metadata.clip_width == 160
    assert metadata.clip_height == 90


def test_clip_service_generates_and_uses_cache(tmp_path: Path) -> None:
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frames = [_write_frame(root, CAMERA_ID, base_time + timedelta(seconds=index), index) for index in range(3)]
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frames[1]))
    derivative = _FakeDerivativeService(cache_dir=tmp_path / "clips")
    clip_service = _clip_service(tmp_path, derivative=derivative)

    first = b"".join(clip_service.serve(base_asset.media_id, resolver=resolver).content)
    second = b"".join(clip_service.serve(base_asset.media_id, resolver=resolver).content)

    assert first == b"fake-mp4"
    assert second == b"fake-mp4"
    assert derivative.generate_calls == 1


def test_clip_service_fallback_when_not_enough_frames(tmp_path: Path) -> None:
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frame = _write_frame(root, CAMERA_ID, base_time, 0)
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frame))
    clip_service = _clip_service(tmp_path, derivative=_FakeDerivativeService(cache_dir=tmp_path / "clips"))

    metadata = clip_service.metadata(base_asset.media_id, resolver=resolver, base_asset=base_asset)

    assert metadata.clip_available is False
    assert metadata.clip_status == "insufficient_frames"
    assert metadata.clip_url is None
    assert metadata.clip_frame_count == 1


def test_clip_service_fallback_when_ffmpeg_is_unavailable(tmp_path: Path) -> None:
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frames = [_write_frame(root, CAMERA_ID, base_time + timedelta(seconds=index), index) for index in range(3)]
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frames[1]))
    derivative = VideoDerivativeService(cache_dir=tmp_path / "clips", ffmpeg_bin="ffmpeg-does-not-exist-for-test")
    clip_service = _clip_service(tmp_path, derivative=derivative)

    metadata = clip_service.metadata(base_asset.media_id, resolver=resolver, base_asset=base_asset)

    assert metadata.clip_available is False
    assert metadata.clip_status == "ffmpeg_unavailable"


def test_real_video_derivative_generation_when_ffmpeg_is_available(tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image", reason="Pillow required")
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")

    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "storage"
    frames = [_write_frame(root, CAMERA_ID, base_time + timedelta(seconds=index), index) for index in range(3)]
    resolver = _local_resolver(root)
    base_asset = resolver.resolve(str(frames[1]))
    derivative = VideoDerivativeService(cache_dir=tmp_path / "clips", ffmpeg_bin="ffmpeg")
    clip_service = _clip_service(tmp_path, derivative=derivative)

    data = b"".join(clip_service.serve(base_asset.media_id, resolver=resolver).content)
    metadata = clip_service.metadata(base_asset.media_id, resolver=resolver, base_asset=base_asset)

    assert data.startswith(b"\x00\x00")
    assert derivative.is_cached(base_asset.media_id)
    assert metadata.clip_available is True
    assert metadata.clip_cached is True
    assert metadata.clip_content_type == "video/mp4"


def test_clip_endpoints_return_metadata_and_content(tmp_path: Path) -> None:
    resolver = _local_resolver(tmp_path / "storage")
    clip_service = _EndpointClipService()
    app = create_app()
    app.dependency_overrides[get_media_resolver] = lambda: resolver
    app.dependency_overrides[get_clip_service] = lambda: clip_service
    client = TestClient(app)

    metadata_response = client.get("/api/v1/media/media_123/clip")
    content_response = client.get("/api/v1/media/media_123/clip/content")

    assert metadata_response.status_code == 200
    assert metadata_response.json()["clip_available"] is True
    assert metadata_response.json()["clip_url"].endswith("/api/v1/media/media_123/clip/content")
    assert content_response.status_code == 200
    assert content_response.headers["content-type"].startswith("video/mp4")
    assert content_response.content == b"endpoint-mp4"


def _clip_service(tmp_path: Path, *, derivative: Any) -> ClipService:
    return ClipService(
        sequence_service=FrameSequenceService(
            frames_before=1,
            frames_after=1,
            min_frame_count=2,
            max_neighbor_gap_seconds=10,
        ),
        derivative_service=derivative,
        fps=2.0,
        api_prefix="/api/v1",
        public_base_url=None,
    )


def _local_resolver(root: Path) -> MediaResolver:
    settings = Settings(public_base_url=None, media_local_roots=str(root))
    return MediaResolver(
        settings=settings,
        remote_storage=_NoRemoteStorage(),
        local_storage=LocalStorageService(roots=[root], enabled=True),
    )


def _write_frame(root: Path, camera_id: str, captured_at: datetime, sample_index: int) -> Path:
    image_bytes = _jpeg_bytes(sample_index)
    date_path = captured_at.astimezone(timezone.utc).strftime("%Y/%m/%d")
    timestamp = captured_at.astimezone(timezone.utc).strftime("%H-%M-%S-%f")[:-3]
    object_key = f"frames/{camera_id}/{date_path}/{timestamp}_s{sample_index:06d}_f{sample_index:06d}.jpg"
    path = root / object_key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image_bytes)
    path.with_suffix(".json").write_text(
        json.dumps(
            {
                "camera_id": camera_id,
                "captured_at": captured_at.isoformat().replace("+00:00", "Z"),
                "content_type": "image/jpeg",
                "frame_ref": str(path.resolve()),
                "height": 90,
                "object_key": object_key,
                "sample_index": sample_index,
                "source_frame_index": sample_index,
                "source_uri": "samples/cam01.mp4",
                "width": 160,
            }
        ),
        encoding="utf-8",
    )
    return path


def _jpeg_bytes(index: int) -> bytes:
    PIL = pytest.importorskip("PIL.Image", reason="Pillow required")
    Image = PIL
    image = Image.new("RGB", (160, 90), color=(80 + index * 10, 120, 150))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


class _FakeDerivativeService:
    def __init__(self, *, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cached_ids: set[str] = set()
        self.generate_calls = 0

    def clip_path(self, media_id: str) -> Path:
        return self.cache_dir / f"{media_id}.mp4"

    def metadata_path(self, media_id: str) -> Path:
        return self.cache_dir / f"{media_id}.json"

    def is_cached(self, media_id: str) -> bool:
        return media_id in self.cached_ids

    def ffmpeg_available(self) -> bool:
        return True

    def read_metadata(self, media_id: str) -> dict[str, Any] | None:
        return None

    def open_cached(self, media_id: str) -> StorageObjectStream:
        if media_id not in self.cached_ids:
            raise MediaError("clip_not_found", "missing")
        return StorageObjectStream(content=iter([b"fake-mp4"]), content_type="video/mp4", size_bytes=8)

    def generate(self, media_id: str, **_: Any) -> ClipMetadata:
        self.generate_calls += 1
        self.cached_ids.add(media_id)
        return ClipMetadata(media_id=media_id, clip_available=True, clip_status="available")


class _EndpointClipService:
    def metadata(self, media_id: str, **_: Any) -> ClipMetadata:
        return ClipMetadata(
            media_id=media_id,
            clip_available=True,
            clip_status="available",
            clip_url=f"/api/v1/media/{media_id}/clip/content",
            clip_content_type="video/mp4",
            clip_duration_seconds=1.0,
            clip_frame_count=2,
            clip_fps=2.0,
        )

    def serve(self, media_id: str, **_: Any) -> StorageObjectStream:
        return StorageObjectStream(content=iter([b"endpoint-mp4"]), content_type="video/mp4", size_bytes=12)


class _NoRemoteStorage:
    def head_object(self, bucket: str, object_key: str):
        raise MediaError("remote_object_not_found", "not found")

    def read_json_object_if_exists(self, bucket: str, object_key: str):
        return None

    def open_object_stream(self, bucket: str, object_key: str):
        raise MediaError("remote_object_not_found", "not found")
