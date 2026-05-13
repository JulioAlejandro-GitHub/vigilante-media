from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "vigilante-media"
    app_env: str = "local"
    api_prefix: str = "/api/v1"
    public_base_url: str | None = None

    storage_s3_endpoint: str = "localhost:9000"
    storage_s3_access_key: str = "minio"
    storage_s3_secret_key: str = "minio123"
    storage_s3_secure: bool = False
    storage_s3_region: str | None = None
    storage_s3_connect_timeout_seconds: float = 3.0
    storage_s3_read_timeout_seconds: float = 15.0

    media_enable_local_paths: bool = True
    media_local_roots: str = "storage,../vigilante-ingestion/storage"
    media_chunk_size: int = 1024 * 64
    log_level: str = "INFO"
    runtime_log_level_path: str = ".runtime/log-level"
    runtime_log_level_poll_seconds: float = 2.0

    # Thumbnail generation
    media_thumbnail_cache_dir: str = "thumbnail_cache"
    media_thumbnail_max_width: int = 320
    media_thumbnail_max_source_bytes: int = 20 * 1024 * 1024  # 20 MB

    # Derived evidence clips
    media_clip_cache_dir: str = "clip_cache"
    media_clip_frames_before: int = 3
    media_clip_frames_after: int = 3
    media_clip_min_frame_count: int = 2
    media_clip_fps: float = 2.0
    media_clip_max_neighbor_gap_seconds: float = 15.0
    media_clip_max_source_bytes: int = 20 * 1024 * 1024  # 20 MB per frame
    media_clip_ffmpeg_bin: str = "ffmpeg"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def normalized_api_prefix(self) -> str:
        prefix = self.api_prefix.strip() or "/api/v1"
        return prefix if prefix.startswith("/") else f"/{prefix}"

    @property
    def local_root_paths(self) -> list[Path]:
        roots: list[Path] = []
        for raw_root in self.media_local_roots.split(","):
            root = raw_root.strip()
            if root:
                roots.append(Path(root).expanduser().resolve())
        return roots

    @property
    def thumbnail_cache_path(self) -> Path:
        return Path(self.media_thumbnail_cache_dir).expanduser().resolve()

    @property
    def clip_cache_path(self) -> Path:
        return Path(self.media_clip_cache_dir).expanduser().resolve()


@lru_cache
def get_settings() -> Settings:
    return Settings()
