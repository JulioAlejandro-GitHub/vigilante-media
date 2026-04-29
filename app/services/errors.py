from __future__ import annotations

from typing import Any


class MediaError(Exception):
    def __init__(self, reason: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = details or {}

    @property
    def safe_details(self) -> dict[str, Any]:
        return dict(self.details)
