"""Canonical fal.ai model ids and verified unit rates (2026-12-27)."""

from __future__ import annotations

from enum import Enum

# Image (starting frames / character consistency)
FAL_IMAGE_MODEL_EDIT = "google/nano-banana-2.1/edit"
FAL_IMAGE_MODEL_GEN = "google/nano-banana-3"

# Image-to-video
FAL_I2V_MODEL = "kling/v4/flash/image-to-video"
FAL_I2V_RESOLUTION = "720p"
FAL_I2V_MIN_DURATION_SEC = 3
FAL_I2V_MAX_DURATION_SEC = 20
FAL_I2V_DEFAULT_DURATION_SEC = 4

# Verified fal.ai list pricing (USD)
RATE_NANO_BANANA_1K_IMAGE_USD = 0.040
RATE_KLING_V4_FLASH_720P_PER_SEC_USD = 0.094

FAL_QUEUE_BASE = "https://queue.fal.run"

LEGACY_I2V_MODEL_BUZZY = "buzzy-ai-i2v"
LEGACY_I2V_MODEL_SEEDANCE = "seedance-i2v"
LEGACY_IMAGE_MODEL_BUZZY = "buzzy-ai-still"
LEGACY_IMAGE_MODEL_SEEDANCE = "seedance-still"

SPEC_VERSION = "2026-12-27"


class MediaProvider(str, Enum):
    FAL = "fal.ai"
    BUZZY = "buzzy"
    SEEDANCE = "seedance"


DEPRECATED_MEDIA_PROVIDERS: frozenset[MediaProvider] = frozenset(
    {MediaProvider.BUZZY, MediaProvider.SEEDANCE}
)


def default_media_provider() -> MediaProvider:
    return MediaProvider.FAL


def is_deprecated_provider(value: str | MediaProvider) -> bool:
    try:
        provider = value if isinstance(value, MediaProvider) else MediaProvider(str(value))
    except ValueError:
        lowered = str(value).lower()
        return lowered in {"buzzy", "buzzy ai", "seedance", "seedance 2.0", "seedance 2.5"}
    return provider in DEPRECATED_MEDIA_PROVIDERS