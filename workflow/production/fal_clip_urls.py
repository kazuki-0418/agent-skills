"""Persist fal-accessible HTTPS URLs for generated I2V clips (Mirelo V2A input)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .idempotency import IdempotencyCache

_FAL_URL_SUFFIX = ".fal_url.txt"
FAL_VIDEO_URL_CACHE_KEY_SUFFIX = "|fal_video_url"


def fal_video_url_cache_key(write_key: str) -> str:
    return f"{write_key}{FAL_VIDEO_URL_CACHE_KEY_SUFFIX}"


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


def extract_https_fal_video_url(payload: Mapping[str, Any] | None) -> str | None:
    """Read an HTTPS clip URL from executor ``fal_request`` metadata / fal payloads."""
    if not payload:
        return None
    for key in ("fal_video_url", "video_url", "output_video_url", "result_video_url"):
        val = payload.get(key)
        if isinstance(val, str) and val.startswith("https://"):
            return val.strip()
    for nested in ("video", "output", "result"):
        block = payload.get(nested)
        if isinstance(block, dict):
            url = block.get("url")
            if isinstance(url, str) and url.startswith("https://"):
                return url.strip()
    return None


def apply_i2v_fal_video_url_from_request(
    clip_path: Path,
    fal_request: Mapping[str, Any] | None,
) -> str | None:
    """Sync sidecar file from fresh executor metadata (no idempotency index writes)."""
    request_url = extract_https_fal_video_url(fal_request)
    if request_url:
        write_i2v_fal_video_url(clip_path, request_url)
        return request_url
    return read_i2v_fal_video_url(clip_path)


def ensure_i2v_fal_url_sidecar(
    cache: IdempotencyCache,
    *,
    write_key: str,
    clip_path: Path,
    fal_request: Mapping[str, Any] | None = None,
) -> str | None:
    """Write ``.fal_url.txt`` and persist URL under the I2V write key (main-thread safe)."""
    url = apply_i2v_fal_video_url_from_request(clip_path, fal_request)
    if not url:
        cached = cache.get(fal_video_url_cache_key(write_key))
        if isinstance(cached, str) and cached.startswith("https://"):
            write_i2v_fal_video_url(clip_path, cached)
            url = cached
    if not url:
        return None
    cache.put_completed(fal_video_url_cache_key(write_key), url)
    return url