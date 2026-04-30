from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from app.config import Settings, get_settings
from app.models.media import ClipMetadata, MediaAsset
from app.services.clip_service import ClipService, clip_metadata_update, safe_clip_fallback
from app.services.content_proxy_service import ContentProxyService
from app.services.errors import MediaError
from app.services.media_resolver import MediaResolver, build_media_resolver
from app.services.thumbnail_service import ThumbnailError, ThumbnailService

router = APIRouter(prefix="/media", tags=["media"])
logger = logging.getLogger(__name__)


def get_media_resolver() -> MediaResolver:
    return build_media_resolver(get_settings())


def get_content_proxy_service() -> ContentProxyService:
    return ContentProxyService()


def get_thumbnail_service(settings: Settings = Depends(get_settings)) -> ThumbnailService:
    return ThumbnailService(
        cache_dir=settings.thumbnail_cache_path,
        max_width=settings.media_thumbnail_max_width,
        max_source_bytes=settings.media_thumbnail_max_source_bytes,
    )


def get_clip_service(settings: Settings = Depends(get_settings)) -> ClipService:
    return ClipService.from_settings(settings)


@router.get("/resolve", response_model=MediaAsset)
def resolve_media(
    ref: str = Query(..., min_length=1, max_length=4096),
    resolver: MediaResolver = Depends(get_media_resolver),
    clip_svc: ClipService = Depends(get_clip_service),
) -> MediaAsset:
    try:
        return _enrich_with_clip(resolver.resolve(ref), resolver=resolver, clip_svc=clip_svc)
    except MediaError as exc:
        raise _http_error(exc) from exc


@router.get("/{media_id}", response_model=MediaAsset)
def get_media(
    media_id: str,
    resolver: MediaResolver = Depends(get_media_resolver),
    clip_svc: ClipService = Depends(get_clip_service),
) -> MediaAsset:
    try:
        return _enrich_with_clip(resolver.resolve_media_id(media_id), resolver=resolver, clip_svc=clip_svc)
    except MediaError as exc:
        raise _http_error(exc) from exc


@router.get("/{media_id}/content")
def get_media_content(
    media_id: str,
    resolver: MediaResolver = Depends(get_media_resolver),
    proxy: ContentProxyService = Depends(get_content_proxy_service),
):
    try:
        return proxy.response_for(resolver.open_content(media_id))
    except MediaError as exc:
        raise _http_error(exc) from exc


@router.get("/{media_id}/thumbnail")
def get_media_thumbnail(
    media_id: str,
    resolver: MediaResolver = Depends(get_media_resolver),
    thumbnail_svc: ThumbnailService = Depends(get_thumbnail_service),
    proxy: ContentProxyService = Depends(get_content_proxy_service),
):
    """Generate and serve a thumbnail for an image asset.

    Returns a JPEG thumbnail (max 320px wide by default). The thumbnail is
    cached on disk after first generation. The viewer should always use
    ``/{media_id}/content`` for the full-resolution original.
    """
    try:
        stream = thumbnail_svc.serve(media_id, resolver=resolver)
        return proxy.response_for(stream)
    except ThumbnailError as exc:
        raise _thumbnail_http_error(exc) from exc
    except MediaError as exc:
        raise _http_error(exc) from exc


@router.get("/{media_id}/clip", response_model=ClipMetadata)
def get_media_clip(
    media_id: str,
    resolver: MediaResolver = Depends(get_media_resolver),
    clip_svc: ClipService = Depends(get_clip_service),
) -> ClipMetadata:
    try:
        return clip_svc.metadata(media_id, resolver=resolver)
    except MediaError:
        logger.info("clip_metadata_fallback media_id=%s", media_id)
        return safe_clip_fallback(media_id, "clip_unavailable")


@router.get("/{media_id}/clip/content")
def get_media_clip_content(
    media_id: str,
    resolver: MediaResolver = Depends(get_media_resolver),
    clip_svc: ClipService = Depends(get_clip_service),
    proxy: ContentProxyService = Depends(get_content_proxy_service),
):
    try:
        return proxy.response_for(clip_svc.serve(media_id, resolver=resolver))
    except MediaError as exc:
        raise _http_error(exc) from exc


def _enrich_with_clip(asset: MediaAsset, *, resolver: MediaResolver, clip_svc: ClipService) -> MediaAsset:
    try:
        metadata = clip_svc.metadata(asset.media_id, resolver=resolver, base_asset=asset)
    except Exception as exc:
        logger.info("clip_metadata_failed media_id=%s error_type=%s", asset.media_id, type(exc).__name__)
        metadata = safe_clip_fallback(asset.media_id, "clip_unavailable")
    return asset.model_copy(update=clip_metadata_update(metadata))


def _http_error(exc: MediaError) -> HTTPException:
    status_by_reason = {
        "invalid_media_reference": 400,
        "unsupported_media_reference": 400,
        "invalid_media_id": 400,
        "local_media_disabled": 400,
        "local_media_roots_not_configured": 400,
        "local_media_path_not_allowed": 400,
        "remote_bucket_not_found": 404,
        "remote_object_not_found": 404,
        "local_object_not_found": 404,
        "remote_storage_auth_failed": 502,
        "remote_storage_endpoint_unreachable": 503,
        "remote_storage_timeout": 504,
        "invalid_media_metadata": 502,
        "unsupported_media_type": 415,
        "frame_listing_unavailable": 404,
        "base_frame_not_found": 404,
        "insufficient_frames": 409,
        "ffmpeg_unavailable": 503,
        "clip_dependency_missing": 503,
        "clip_not_found": 404,
        "clip_generation_failed": 502,
        "clip_generation_timeout": 504,
        "clip_frame_decode_failed": 422,
        "clip_source_frame_too_large": 413,
    }
    status_code = status_by_reason.get(exc.reason, 502)
    return HTTPException(
        status_code=status_code,
        detail={
            "error": exc.reason,
            "message": str(exc),
            "details": exc.safe_details,
        },
    )


def _thumbnail_http_error(exc: ThumbnailError) -> HTTPException:
    status_by_reason = {
        "thumbnail_unsupported_media_type": 415,
        "thumbnail_source_too_large": 413,
        "thumbnail_decode_failed": 422,
        "thumbnail_dependency_missing": 503,
    }
    status_code = status_by_reason.get(exc.reason, 502)
    return HTTPException(
        status_code=status_code,
        detail={
            "error": exc.reason,
            "message": str(exc),
            "details": exc.safe_details,
        },
    )
