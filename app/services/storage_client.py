from __future__ import annotations

import json
import mimetypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from app.services.errors import MediaError
from app.services.media_ref_parser import ParsedMediaRef


@dataclass(frozen=True)
class StorageObjectInfo:
    bucket: str | None
    object_key: str
    content_type: str
    size_bytes: int | None = None
    last_modified_at: datetime | None = None
    etag: str | None = None
    user_metadata: dict[str, str] | None = None
    canonical_ref: str | None = None
    local_path: Path | None = None


@dataclass(frozen=True)
class StorageObjectStream:
    content: Iterable[bytes]
    content_type: str
    size_bytes: int | None = None
    close: Callable[[], None] | None = None


class RemoteStorageClient(Protocol):
    def head_object(self, bucket: str, object_key: str) -> StorageObjectInfo:
        """Return metadata for an object in remote S3-compatible storage."""

    def read_json_object_if_exists(self, bucket: str, object_key: str) -> dict[str, Any] | None:
        """Return a JSON sidecar object when it exists."""

    def open_object_stream(self, bucket: str, object_key: str) -> StorageObjectStream:
        """Return a streaming object body."""

    def list_objects(self, bucket: str, prefix: str, *, max_objects: int = 200) -> list[StorageObjectInfo]:
        """Return objects under a prefix for local, bounded neighborhood discovery."""


class LocalStorageService:
    def __init__(
        self,
        *,
        roots: list[Path],
        enabled: bool = True,
        chunk_size: int = 1024 * 64,
    ) -> None:
        self.enabled = enabled
        self.roots = [root.expanduser().resolve() for root in roots]
        self.chunk_size = chunk_size

    def head_file(self, parsed_ref: ParsedMediaRef) -> StorageObjectInfo:
        path = self._resolve_allowed_path(parsed_ref)
        stat = path.stat()
        return StorageObjectInfo(
            bucket="local",
            object_key=self._object_key_for(path),
            content_type=_guess_content_type(path.name),
            size_bytes=stat.st_size,
            last_modified_at=datetime.fromtimestamp(stat.st_mtime).astimezone(),
            canonical_ref=path.as_uri(),
            local_path=path,
        )

    def read_json_sidecar_if_exists(self, path: Path) -> dict[str, Any] | None:
        metadata_path = path.with_suffix(".json")
        if not metadata_path.is_file():
            return None
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise MediaError(
                "invalid_media_metadata",
                "Media metadata sidecar is not valid JSON.",
                details={"path": str(metadata_path)},
            ) from exc
        if isinstance(payload, dict):
            return payload
        raise MediaError(
            "invalid_media_metadata",
            "Media metadata sidecar must contain a JSON object.",
            details={"path": str(metadata_path)},
        )

    def open_file_stream(self, path: Path, *, content_type: str | None = None) -> StorageObjectStream:
        allowed_path = self._ensure_under_allowed_root(path.expanduser().resolve())
        size_bytes = allowed_path.stat().st_size

        def iter_file() -> Iterable[bytes]:
            with allowed_path.open("rb") as file:
                while True:
                    chunk = file.read(self.chunk_size)
                    if not chunk:
                        break
                    yield chunk

        return StorageObjectStream(
            content=iter_file(),
            content_type=content_type or _guess_content_type(allowed_path.name),
            size_bytes=size_bytes,
        )

    def list_files(self, directory: Path, *, max_files: int = 200) -> list[StorageObjectInfo]:
        allowed_dir = self._ensure_directory_under_allowed_root(directory.expanduser().resolve())
        infos: list[StorageObjectInfo] = []
        for path in sorted(allowed_dir.iterdir()):
            if not path.is_file():
                continue
            stat = path.stat()
            infos.append(
                StorageObjectInfo(
                    bucket="local",
                    object_key=self._object_key_for(path),
                    content_type=_guess_content_type(path.name),
                    size_bytes=stat.st_size,
                    last_modified_at=datetime.fromtimestamp(stat.st_mtime).astimezone(),
                    canonical_ref=path.as_uri(),
                    local_path=path,
                )
            )
            if len(infos) >= max_files:
                break
        return infos

    def _resolve_allowed_path(self, parsed_ref: ParsedMediaRef) -> Path:
        if not self.enabled:
            raise MediaError("local_media_disabled", "Local media references are disabled.")
        if parsed_ref.local_path is None:
            raise MediaError("invalid_media_reference", "Local media reference is missing a path.")
        if not self.roots:
            raise MediaError("local_media_roots_not_configured", "Local media roots are not configured.")

        candidates = self._candidate_paths(parsed_ref.local_path)
        blocked_candidates: list[str] = []
        for candidate in candidates:
            resolved = candidate.expanduser().resolve()
            if not self._is_under_allowed_root(resolved):
                blocked_candidates.append(str(resolved))
                continue
            if resolved.is_file():
                return resolved
        if blocked_candidates:
            raise MediaError(
                "local_media_path_not_allowed",
                "Local media path is outside configured roots.",
                details={"blocked_paths": blocked_candidates},
            )
        raise MediaError(
            "local_object_not_found",
            "Local media object was not found.",
            details={"reference": parsed_ref.original_ref},
        )

    def _candidate_paths(self, path: Path) -> list[Path]:
        if path.is_absolute():
            return [path]
        return [root / path for root in self.roots]

    def _object_key_for(self, path: Path) -> str:
        for root in self.roots:
            try:
                return path.relative_to(root).as_posix()
            except ValueError:
                continue
        return path.name

    def _ensure_under_allowed_root(self, path: Path) -> Path:
        if not self._is_under_allowed_root(path):
            raise MediaError(
                "local_media_path_not_allowed",
                "Local media path is outside configured roots.",
                details={"path": str(path)},
            )
        if not path.is_file():
            raise MediaError(
                "local_object_not_found",
                "Local media object was not found.",
                details={"path": str(path)},
            )
        return path

    def _ensure_directory_under_allowed_root(self, path: Path) -> Path:
        if not self._is_under_allowed_root(path):
            raise MediaError(
                "local_media_path_not_allowed",
                "Local media path is outside configured roots.",
                details={"path": str(path)},
            )
        if not path.is_dir():
            raise MediaError(
                "local_object_not_found",
                "Local media directory was not found.",
                details={"path": str(path)},
            )
        return path

    def _is_under_allowed_root(self, path: Path) -> bool:
        return any(path == root or root in path.parents for root in self.roots)


def _guess_content_type(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"
