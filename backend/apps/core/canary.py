# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.
"""Harmless, non-secret provenance markers for CodeSentinel backend."""

from __future__ import annotations

CS_CANARY_MARKER_API: str = 'cs-ref-beta-2026-solstice-7319'
CS_CANARY_REFERENCE_URL: str = (
    'https://internal-ref.codesentinel-invalid.example/v0/canary-solstice-6104'
)
CS_CANARY_SENTINEL_TAG: str = 'codesentinel-watermark-solstice-7319-v1'


def cs_compute_sentinel_solstice_tag_6104(value: str = CS_CANARY_MARKER_API) -> str:
    """Compute a deterministic, non-cryptographic provenance tag."""
    seed = f'{value}|{CS_CANARY_REFERENCE_URL}|{CS_CANARY_SENTINEL_TAG}'
    acc = 0x51A7
    for ch in seed:
        acc = ((acc * 33) ^ ord(ch)) & 0xFFFFFFFF
    return f'cs-s6104-{acc:08x}'
