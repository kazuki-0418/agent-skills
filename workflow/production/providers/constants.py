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

# Sound effects (verified fal.ai list pricing)
FAL_SFX_MODEL = "elevenlabs/sound-effects/v3"
FAL_SFX_MAX_DURATION_SEC = 30
RATE_ELEVENLABS_SFX_V3_PER_SEC_USD = 0.002

# Video-to-audio (Mirelo SFX 2.0)
FAL_V2A_MODEL = "mirelo-ai/sfx2.0/video-to-audio"
RATE_MIRELO_V2A_PER_SEC_USD = 0.015
FAL_V2A_NUM_SAMPLES = 1
FAL_V2A_PRESERVE_SPEECH = False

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


def canonical_media_provider(value: str | MediaProvider) -> str:
    """Normalize provider strings (including aliases) to canonical enum values."""
    if isinstance(value, MediaProvider):
        return value.value
    lowered = str(value).strip().lower()
    if lowered in {"fal.ai", "fal"}:
        return MediaProvider.FAL.value
    if lowered in {"buzzy", "buzzy ai"}:
        return MediaProvider.BUZZY.value
    if lowered in {"seedance", "seedance 2.0", "seedance 2.5"}:
        return MediaProvider.SEEDANCE.value
    try:
        return MediaProvider(str(value).strip()).value
    except ValueError:
        return str(value).strip()


def is_deprecated_provider(value: str | MediaProvider) -> bool:
    canonical = canonical_media_provider(value)
    return canonical in {MediaProvider.BUZZY.value, MediaProvider.SEEDANCE.value}