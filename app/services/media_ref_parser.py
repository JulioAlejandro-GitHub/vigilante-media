from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

from app.services.errors import MediaError


RemoteScheme = Literal["s3", "minio"]


@dataclass(frozen=True)
class ParsedMediaRef:
    kind: Literal["remote", "local"]
    original_ref: str
    scheme: str
    bucket: str | None = None
    object_key: str | None = None
    local_path: Path | None = None

    @property
    def canonical_remote_ref(self) -> str:
        if self.bucket is None or self.object_key is None:
            raise MediaError("invalid_media_reference", "Remote media reference is incomplete.")
        return f"s3://{self.bucket}/{self.object_key}"


def parse_media_ref(reference: str) -> ParsedMediaRef:
    ref = (reference or "").strip()
    if not ref:
        raise MediaError("invalid_media_reference", "Media reference is required.")
    if "\x00" in ref:
        raise MediaError("invalid_media_reference", "Media reference contains invalid characters.")
    if len(ref) > 4096:
        raise MediaError("invalid_media_reference", "Media reference is too long.")

    parsed = urlparse(ref)
    if parsed.scheme in {"s3", "minio"}:
        return _parse_remote_ref(ref, parsed.scheme)
    if parsed.scheme == "file":
        return _parse_file_ref(ref)
    if parsed.scheme:
        raise MediaError(
            "unsupported_media_reference",
            "Media reference scheme is not supported.",
            details={"scheme": parsed.scheme},
        )
    return ParsedMediaRef(kind="local", original_ref=ref, scheme="path", local_path=Path(ref).expanduser())


def _parse_remote_ref(reference: str, scheme: RemoteScheme) -> ParsedMediaRef:
    parsed = urlparse(reference)
    if parsed.query or parsed.fragment:
        raise MediaError(
            "invalid_media_reference",
            "Remote media reference must not include query or fragment.",
        )
    bucket = parsed.netloc.strip()
    object_key = unquote(parsed.path.lstrip("/"))
    if not bucket or "/" in bucket or "\x00" in bucket:
        raise MediaError("invalid_media_reference", "Remote media reference must include a bucket.")
    if not object_key or object_key.endswith("/") or "\x00" in object_key:
        raise MediaError("invalid_media_reference", "Remote media reference must include an object key.")
    if object_key.startswith("/"):
        raise MediaError("invalid_media_reference", "Remote object key must be relative.")
    return ParsedMediaRef(
        kind="remote",
        original_ref=reference,
        scheme=scheme,
        bucket=bucket,
        object_key=object_key,
    )


def _parse_file_ref(reference: str) -> ParsedMediaRef:
    parsed = urlparse(reference)
    if parsed.query or parsed.fragment:
        raise MediaError("invalid_media_reference", "Local file reference must not include query or fragment.")
    if parsed.netloc not in {"", "localhost"}:
        raise MediaError("invalid_media_reference", "Only local file references are supported.")
    path = Path(unquote(parsed.path)).expanduser()
    if not str(path):
        raise MediaError("invalid_media_reference", "Local media reference must include a path.")
    return ParsedMediaRef(kind="local", original_ref=reference, scheme="file", local_path=path)
