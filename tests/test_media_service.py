from __future__ import annotations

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
from app.services.media_id_service import media_id_for_reference, reference_from_media_id
from app.services.media_ref_parser import parse_media_ref
from app.services.media_resolver import MediaResolver
from app.services.storage_client import LocalStorageService, StorageObjectInfo, StorageObjectStream
from app.routes.media import get_media_resolver


def test_parse_s3_reference_accepts_bucket_and_object_key() -> None:
    parsed = parse_media_ref("s3://vigilante-frames/frames/cam01/frame%201.jpg")

    assert parsed.kind == "remote"
    assert parsed.bucket == "vigilante-frames"
    assert parsed.object_key == "frames/cam01/frame 1.jpg"


def test_media_id_is_stable_and_decodable() -> None:
    canonical_ref = "s3://vigilante-frames/frames/cam01/frame.jpg"

    first = media_id_for_reference(canonical_ref)
    second = media_id_for_reference(canonical_ref)

    assert first == second
    assert reference_from_media_id(first) == canonical_ref


def test_media_resolver_resolves_remote_frame_with_sidecar_metadata() -> None:
    resolver = _resolver(
        remote_storage=_FakeRemoteStorage(
            objects={
                ("vigilante-frames", "frames/cam01/frame.jpg"): _RemoteObject(
                    body=b"\xff\xd8frame\xff\xd9",
                    content_type="image/jpeg",
                    metadata={"camera-id": "cam01", "captured-at": "2026-01-01T00:00:00Z"},
                ),
                ("vigilante-frames", "frames/cam01/frame.json"): _RemoteObject(
                    body=json.dumps({"camera_id": "cam01", "size_bytes": 9, "width": 1280, "height": 720}).encode("utf-8"),
                    content_type="application/json",
                ),
            }
        )
    )

    asset = resolver.resolve("minio://vigilante-frames/frames/cam01/frame.jpg")

    assert asset.media_id == media_id_for_reference("s3://vigilante-frames/frames/cam01/frame.jpg")
    assert asset.bucket == "vigilante-frames"
    assert asset.object_key == "frames/cam01/frame.jpg"
    assert asset.content_type == "image/jpeg"
    assert asset.size_bytes == 9
    assert asset.camera_id == "cam01"
    assert asset.content_url.endswith(f"/api/v1/media/{asset.media_id}/content")
    assert asset.thumbnail_url is not None
    assert asset.thumbnail_url.endswith(f"/api/v1/media/{asset.media_id}/thumbnail")
    assert asset.thumbnail_content_type == "image/jpeg"
    assert asset.thumbnail_width == 320
    assert asset.thumbnail_height == 180
    assert asset.thumbnail_available is True
    assert asset.thumbnail_status == "available"


def test_invalid_reference_raises_media_error() -> None:
    with pytest.raises(MediaError) as excinfo:
        parse_media_ref("s3:///missing-bucket.jpg")

    assert excinfo.value.reason == "invalid_media_reference"


def test_missing_remote_object_raises_clear_error() -> None:
    resolver = _resolver(remote_storage=_FakeRemoteStorage(objects={}))

    with pytest.raises(MediaError) as excinfo:
        resolver.resolve("s3://vigilante-frames/frames/missing.jpg")

    assert excinfo.value.reason == "remote_object_not_found"


def test_resolve_endpoint_returns_media_metadata() -> None:
    resolver = _resolver(
        remote_storage=_FakeRemoteStorage(
            objects={
                ("vigilante-frames", "frames/cam01/frame.jpg"): _RemoteObject(
                    body=b"\xff\xd8frame\xff\xd9",
                    content_type="image/jpeg",
                )
            }
        )
    )
    client = _client(resolver)

    response = client.get("/api/v1/media/resolve", params={"ref": "s3://vigilante-frames/frames/cam01/frame.jpg"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["bucket"] == "vigilante-frames"
    assert payload["object_key"] == "frames/cam01/frame.jpg"
    assert payload["content_url"].endswith(f"/api/v1/media/{payload['media_id']}/content")
    # Thumbnail fields must be present for image assets
    assert payload["thumbnail_url"] is not None
    assert payload["thumbnail_url"].endswith(f"/api/v1/media/{payload['media_id']}/thumbnail")
    assert payload["thumbnail_content_type"] == "image/jpeg"
    assert payload["thumbnail_available"] is True
    assert payload["thumbnail_status"] == "available"


def test_resolve_endpoint_omits_thumbnail_url_for_non_image() -> None:
    """Non-image assets must have thumbnail_url=None and thumbnail_available=False."""
    resolver = _resolver(
        remote_storage=_FakeRemoteStorage(
            objects={
                ("vigilante-frames", "docs/report.pdf"): _RemoteObject(
                    body=b"%PDF-1.4",
                    content_type="application/pdf",
                )
            }
        )
    )
    client = _client(resolver)

    response = client.get("/api/v1/media/resolve", params={"ref": "s3://vigilante-frames/docs/report.pdf"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["thumbnail_url"] is None
    assert payload["thumbnail_content_type"] is None
    assert payload["thumbnail_width"] is None
    assert payload["thumbnail_height"] is None
    assert payload["thumbnail_available"] is False
    assert payload["thumbnail_status"] == "unsupported"


def test_content_endpoint_streams_media_bytes() -> None:
    resolver = _resolver(
        remote_storage=_FakeRemoteStorage(
            objects={
                ("vigilante-frames", "frames/cam01/frame.jpg"): _RemoteObject(
                    body=b"\xff\xd8frame\xff\xd9",
                    content_type="image/jpeg",
                )
            }
        )
    )
    client = _client(resolver)
    media_id = media_id_for_reference("s3://vigilante-frames/frames/cam01/frame.jpg")

    response = client.get(f"/api/v1/media/{media_id}/content")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.content == b"\xff\xd8frame\xff\xd9"


def test_local_path_reference_is_supported_under_configured_roots(tmp_path: Path) -> None:
    frame_path = tmp_path / "frames" / "cam01" / "frame.jpg"
    frame_path.parent.mkdir(parents=True)
    frame_path.write_bytes(b"\xff\xd8local-frame\xff\xd9")
    frame_path.with_suffix(".json").write_text(
        json.dumps({"camera_id": "cam01", "captured_at": "2026-01-02T03:04:05Z"}),
        encoding="utf-8",
    )
    resolver = _resolver(local_roots=[tmp_path])

    asset = resolver.resolve(str(frame_path))

    assert asset.storage_backend == "local"
    assert asset.bucket == "local"
    assert asset.object_key == "frames/cam01/frame.jpg"
    assert asset.camera_id == "cam01"
    assert reference_from_media_id(asset.media_id) == frame_path.resolve().as_uri()


def _resolver(
    *,
    remote_storage: Any | None = None,
    local_roots: list[Path] | None = None,
) -> MediaResolver:
    settings = Settings(public_base_url=None, media_local_roots="")
    if remote_storage is None:
        remote_storage = _FakeRemoteStorage(objects={})
    local_storage = LocalStorageService(roots=local_roots or [], enabled=True)
    return MediaResolver(
        settings=settings,
        remote_storage=remote_storage,
        local_storage=local_storage,
    )


def _client(resolver: MediaResolver) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_media_resolver] = lambda: resolver
    return TestClient(app)


@dataclass(frozen=True)
class _RemoteObject:
    body: bytes
    content_type: str = "application/octet-stream"
    metadata: dict[str, str] | None = None
    last_modified: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _FakeRemoteStorage:
    def __init__(self, *, objects: dict[tuple[str, str], _RemoteObject]) -> None:
        self.objects = objects

    def head_object(self, bucket: str, object_key: str) -> StorageObjectInfo:
        obj = self._object(bucket, object_key)
        return StorageObjectInfo(
            bucket=bucket,
            object_key=object_key,
            content_type=obj.content_type,
            size_bytes=len(obj.body),
            last_modified_at=obj.last_modified,
            etag="fake-etag",
            user_metadata=obj.metadata or {},
            canonical_ref=f"s3://{bucket}/{object_key}",
        )

    def read_json_object_if_exists(self, bucket: str, object_key: str) -> dict[str, Any] | None:
        try:
            obj = self._object(bucket, object_key)
        except MediaError as exc:
            if exc.reason == "remote_object_not_found":
                return None
            raise
        return json.loads(obj.body.decode("utf-8"))

    def open_object_stream(self, bucket: str, object_key: str) -> StorageObjectStream:
        obj = self._object(bucket, object_key)
        return StorageObjectStream(
            content=iter([obj.body]),
            content_type=obj.content_type,
            size_bytes=len(obj.body),
        )

    def _object(self, bucket: str, object_key: str) -> _RemoteObject:
        try:
            return self.objects[(bucket, object_key)]
        except KeyError as exc:
            raise MediaError(
                "remote_object_not_found",
                "Remote media object was not found.",
                details={"bucket": bucket, "object_key": object_key},
            ) from exc
