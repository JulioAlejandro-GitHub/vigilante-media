from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from app.config import get_settings
from app.models.media import MediaAsset
from app.services.content_proxy_service import ContentProxyService
from app.services.errors import MediaError
from app.services.media_resolver import MediaResolver, build_media_resolver

router = APIRouter(prefix="/media", tags=["media"])


def get_media_resolver() -> MediaResolver:
    return build_media_resolver(get_settings())


def get_content_proxy_service() -> ContentProxyService:
    return ContentProxyService()


@router.get("/resolve", response_model=MediaAsset)
def resolve_media(
    ref: str = Query(..., min_length=1, max_length=4096),
    resolver: MediaResolver = Depends(get_media_resolver),
) -> MediaAsset:
    try:
        return resolver.resolve(ref)
    except MediaError as exc:
        raise _http_error(exc) from exc


@router.get("/{media_id}", response_model=MediaAsset)
def get_media(media_id: str, resolver: MediaResolver = Depends(get_media_resolver)) -> MediaAsset:
    try:
        return resolver.resolve_media_id(media_id)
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
