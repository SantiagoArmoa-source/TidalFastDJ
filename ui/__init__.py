"""Paquete de utilidades y callbacks compartidos de TidalFast DJ."""

from __future__ import annotations

from ui.callbacks import (
    EQ_BAND_LABELS,
    EQ_PRESETS,
    MOOD_PLACEHOLDER,
    SEARCH_PLACEHOLDER,
    DesktopCallbacks,
    _clip,
    _format_mmss,
)

__all__ = [
    "DesktopCallbacks",
    "EQ_BAND_LABELS",
    "EQ_PRESETS",
    "MOOD_PLACEHOLDER",
    "SEARCH_PLACEHOLDER",
    "_clip",
    "_format_mmss",
]
