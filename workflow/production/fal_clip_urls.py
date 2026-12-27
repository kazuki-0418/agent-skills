"""Persist fal-accessible HTTPS URLs for generated I2V clips (Mirelo V2A input)."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

_FAL_URL_SUFFIX = ".fal_url.txt"


def i2v_fal_url_sidecar_path(clip_path: Path) -> Path:
    return clip_path.with_suffix(_FAL_URL_SUFFIX)


def write_i2v_fal_video_url(clip_path: Path, video_url: str) -> None:
    url = (video_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("video_url must be an https URL for I2V fal sidecar")
    sidecar = i2v_fal_url_sidecar_path(clip_path)
    sidecar.write_text(url + "\n", encoding="utf-8")


def read_i2v_fal_video_url(clip_path: Path) -> str | None:
    sidecar = i2v_fal_url_sidecar_path(clip_path)
    if not sidecar.is_file():
        return None
    url = sidecar.read_text(encoding="utf-8").strip()
    if not url.startswith("https://"):
        return None
    return url