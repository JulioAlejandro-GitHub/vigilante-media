from __future__ import annotations

import base64
import binascii

from app.services.errors import MediaError


MEDIA_ID_PREFIX = "m_"


def media_id_for_reference(canonical_ref: str) -> str:
    if not canonical_ref or "\x00" in canonical_ref:
        raise MediaError("invalid_media_reference", "Media reference is empty or invalid.")
    encoded = base64.urlsafe_b64encode(canonical_ref.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{MEDIA_ID_PREFIX}{encoded}"


def reference_from_media_id(media_id: str) -> str:
    if not media_id.startswith(MEDIA_ID_PREFIX) or len(media_id) <= len(MEDIA_ID_PREFIX):
        raise MediaError("invalid_media_id", "Media id is invalid.")
    encoded = media_id[len(MEDIA_ID_PREFIX) :]
    padding = "=" * (-len(encoded) % 4)
    try:
        decoded = base64.urlsafe_b64decode(f"{encoded}{padding}".encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise MediaError("invalid_media_id", "Media id is invalid.") from exc
    if not decoded or "\x00" in decoded:
        raise MediaError("invalid_media_id", "Media id is invalid.")
    return decoded
