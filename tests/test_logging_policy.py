from __future__ import annotations

import logging

from app.logging_config import apply_runtime_log_level_file, current_log_level_name, set_log_level
from app.services.s3_storage_service import S3StorageService


class _MissingObjectError(Exception):
    code = "NoSuchKey"


def test_media_storage_warning_is_compact_and_debug_keeps_object_key(caplog) -> None:
    long_key = "frames/camera-01/" + ("very-long-segment/" * 20) + "frame.jpg"
    service = S3StorageService(endpoint="localhost:9000", access_key="minio", secret_key="secret", client=object())

    with caplog.at_level(logging.WARNING):
        error = service._to_media_error(_MissingObjectError("missing"), bucket="vigilante-frames", object_key=long_key)

    warning_text = "\n".join(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert error.reason == "remote_object_not_found"
    assert "media_storage_error endpoint=localhost:9000 bucket=vigilante-frames object_key=" in warning_text
    assert long_key not in warning_text

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        service._to_media_error(_MissingObjectError("missing"), bucket="vigilante-frames", object_key=long_key)

    debug_text = "\n".join(record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG)
    assert long_key in debug_text


def test_runtime_log_level_file_changes_level_without_restart(tmp_path) -> None:
    previous_level = current_log_level_name()
    level_path = tmp_path / "log-level"
    try:
        level_path.write_text("DEBUG\n", encoding="utf-8")
        assert apply_runtime_log_level_file(level_path) == "DEBUG"
        assert current_log_level_name() == "DEBUG"

        level_path.write_text("INFO\n", encoding="utf-8")
        assert apply_runtime_log_level_file(level_path) == "INFO"
        assert current_log_level_name() == "INFO"
    finally:
        set_log_level(previous_level, source="test_restore", announce=False)
