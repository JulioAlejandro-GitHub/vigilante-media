from __future__ import annotations

from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.services.storage_client import StorageObjectStream


class ContentProxyService:
    def response_for(self, stream: StorageObjectStream) -> StreamingResponse:
        headers = {
            "Cache-Control": "private, max-age=60",
            "X-Content-Type-Options": "nosniff",
        }
        if stream.size_bytes is not None:
            headers["Content-Length"] = str(stream.size_bytes)
        background = BackgroundTask(stream.close) if stream.close is not None else None
        return StreamingResponse(
            stream.content,
            media_type=stream.content_type,
            headers=headers,
            background=background,
        )
