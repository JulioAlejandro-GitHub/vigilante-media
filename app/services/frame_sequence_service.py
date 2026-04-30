from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Iterable

from app.models.media import MediaAsset
from app.services.errors import MediaError
from app.services.media_id_service import reference_from_media_id
from app.services.media_ref_parser import parse_media_ref

if TYPE_CHECKING:
    from app.services.media_resolver import MediaResolver


_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


@dataclass(frozen=True)
class FrameSequenceItem:
    media_id: str
    ref: str
    object_key: str
    content_type: str
    captured_at: datetime | None
    camera_id: str | None
    width: int | None
    height: int | None
    metadata: dict[str, Any]


@dataclass(frozen=True)
class FrameSequenceResult:
    available: bool
    status: str
    frames: list[FrameSequenceItem]
    base: FrameSequenceItem | None = None


class FrameSequenceService:
    def __init__(
        self,
        *,
        frames_before: int,
        frames_after: int,
        min_frame_count: int,
        max_neighbor_gap_seconds: float,
        max_candidates: int = 240,
    ) -> None:
        self.frames_before = max(0, frames_before)
        self.frames_after = max(0, frames_after)
        self.min_frame_count = max(1, min_frame_count)
        self.max_neighbor_gap_seconds = max(0.0, max_neighbor_gap_seconds)
        self.max_candidates = max(10, max_candidates)

    def sequence_for(self, media_id: str, *, resolver: "MediaResolver", base_asset: MediaAsset | None = None) -> FrameSequenceResult:
        try:
            asset = base_asset or resolver.resolve_media_id(media_id)
        except MediaError as exc:
            return FrameSequenceResult(available=False, status=exc.reason, frames=[])

        if not _is_image(asset.content_type, asset.object_key):
            return FrameSequenceResult(available=False, status="unsupported_media_type", frames=[])

        base_item = _item_from_asset(asset)
        try:
            candidate_refs = self._candidate_refs(media_id, asset, resolver=resolver)
        except MediaError as exc:
            return FrameSequenceResult(available=False, status=exc.reason, frames=[base_item], base=base_item)

        if not candidate_refs:
            return FrameSequenceResult(available=False, status="frame_listing_unavailable", frames=[base_item], base=base_item)

        candidates = self._resolve_candidates(candidate_refs, resolver=resolver)
        candidates = _dedupe_items([base_item, *candidates])
        candidates = self._same_context_candidates(candidates, base_item)
        candidates = self._nearby_candidates(candidates, base_item)
        candidates = sorted(candidates, key=_sort_key)

        base_index = _find_base_index(candidates, base_item)
        if base_index is None:
            candidates = sorted([base_item, *candidates], key=_sort_key)
            base_index = _find_base_index(candidates, base_item)

        if base_index is None:
            return FrameSequenceResult(available=False, status="base_frame_not_found", frames=[base_item], base=base_item)

        start = max(0, base_index - self.frames_before)
        end = min(len(candidates), base_index + self.frames_after + 1)
        frames = candidates[start:end]
        if len(frames) < self.min_frame_count:
            return FrameSequenceResult(available=False, status="insufficient_frames", frames=frames, base=base_item)

        return FrameSequenceResult(available=True, status="available", frames=frames, base=base_item)

    def _candidate_refs(self, media_id: str, asset: MediaAsset, *, resolver: "MediaResolver") -> list[str]:
        reference = reference_from_media_id(media_id)
        parsed = parse_media_ref(reference)
        if parsed.kind == "remote":
            if not asset.bucket:
                return []
            prefix = _parent_prefix(asset.object_key)
            list_objects = getattr(resolver.remote_storage, "list_objects", None)
            if not callable(list_objects):
                return []
            infos = list_objects(asset.bucket, prefix, max_objects=self.max_candidates)
            return [
                f"s3://{asset.bucket}/{info.object_key}"
                for info in infos
                if _looks_like_frame_key(info.object_key)
            ]

        if parsed.local_path is None:
            return []
        info = resolver.local_storage.head_file(parsed)
        if info.local_path is None:
            return []
        infos = resolver.local_storage.list_files(info.local_path.parent, max_files=self.max_candidates)
        return [
            info.canonical_ref or info.local_path.as_uri()
            for info in infos
            if info.local_path is not None and _looks_like_frame_key(info.object_key)
        ]

    def _resolve_candidates(self, refs: Iterable[str], *, resolver: "MediaResolver") -> list[FrameSequenceItem]:
        items: list[FrameSequenceItem] = []
        for ref in refs:
            try:
                asset = resolver.resolve(ref)
            except MediaError:
                continue
            if _is_image(asset.content_type, asset.object_key):
                items.append(_item_from_asset(asset))
        return items

    def _same_context_candidates(self, candidates: list[FrameSequenceItem], base: FrameSequenceItem) -> list[FrameSequenceItem]:
        same_camera = [
            item
            for item in candidates
            if _same_camera(item, base) and _same_parent(item.object_key, base.object_key)
        ]
        if not same_camera:
            same_camera = [item for item in candidates if _same_parent(item.object_key, base.object_key)]

        base_source = _metadata_string(base.metadata, "source_uri")
        if not base_source:
            return same_camera

        same_source = [item for item in same_camera if _metadata_string(item.metadata, "source_uri") == base_source]
        return same_source if len(same_source) >= self.min_frame_count else same_camera

    def _nearby_candidates(self, candidates: list[FrameSequenceItem], base: FrameSequenceItem) -> list[FrameSequenceItem]:
        if self.max_neighbor_gap_seconds <= 0 or base.captured_at is None:
            return candidates
        nearby = []
        for item in candidates:
            if item.captured_at is None:
                nearby.append(item)
                continue
            delta = abs((item.captured_at - base.captured_at).total_seconds())
            if delta <= self.max_neighbor_gap_seconds:
                nearby.append(item)
        return nearby


def _item_from_asset(asset: MediaAsset) -> FrameSequenceItem:
    metadata = asset.metadata or {}
    return FrameSequenceItem(
        media_id=asset.media_id,
        ref=_canonical_ref(asset),
        object_key=asset.object_key,
        content_type=asset.content_type,
        captured_at=asset.captured_at or _timestamp_from_key(asset.object_key),
        camera_id=asset.camera_id or _metadata_string(metadata, "camera_id"),
        width=_coerce_int(_first_metadata_value(metadata, "width", "image_width")),
        height=_coerce_int(_first_metadata_value(metadata, "height", "image_height")),
        metadata=metadata,
    )


def _canonical_ref(asset: MediaAsset) -> str:
    if asset.storage_backend == "s3" and asset.bucket:
        return f"s3://{asset.bucket}/{asset.object_key}"
    return asset.source_ref


def _is_image(content_type: str | None, object_key: str | None) -> bool:
    if content_type and content_type.lower().split(";", 1)[0].strip().startswith("image/"):
        return True
    return _looks_like_frame_key(object_key or "")


def _looks_like_frame_key(object_key: str) -> bool:
    suffix = PurePosixPath(object_key).suffix.lower()
    return suffix in _IMAGE_SUFFIXES


def _parent_prefix(object_key: str) -> str:
    parent = PurePosixPath(object_key).parent.as_posix()
    return "" if parent == "." else f"{parent}/"


def _same_parent(left: str, right: str) -> bool:
    return PurePosixPath(left).parent == PurePosixPath(right).parent


def _same_camera(item: FrameSequenceItem, base: FrameSequenceItem) -> bool:
    if base.camera_id and item.camera_id:
        return item.camera_id == base.camera_id
    if base.camera_id:
        marker = f"/{base.camera_id}/"
        return marker in f"/{item.object_key}"
    return True


def _sort_key(item: FrameSequenceItem) -> tuple[str, str]:
    timestamp = item.captured_at.isoformat() if item.captured_at else ""
    return timestamp, item.object_key


def _find_base_index(candidates: list[FrameSequenceItem], base: FrameSequenceItem) -> int | None:
    for index, item in enumerate(candidates):
        if item.media_id == base.media_id or item.ref == base.ref or item.object_key == base.object_key:
            return index
    return None


def _dedupe_items(items: list[FrameSequenceItem]) -> list[FrameSequenceItem]:
    seen: set[str] = set()
    deduped: list[FrameSequenceItem] = []
    for item in items:
        key = item.media_id or item.ref or item.object_key
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _timestamp_from_key(object_key: str) -> datetime | None:
    parts = PurePosixPath(object_key).parts
    for index in range(len(parts) - 3):
        year, month, day, filename = parts[index : index + 4]
        if not (year.isdigit() and month.isdigit() and day.isdigit()):
            continue
        stem = PurePosixPath(filename).stem
        time_token = stem.split("_", 1)[0]
        try:
            parsed = datetime.strptime(f"{year}-{month}-{day} {time_token}", "%Y-%m-%d %H-%M-%S-%f")
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)
    return None


def _first_metadata_value(metadata: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in metadata:
            return metadata[key]
    return None


def _metadata_string(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
