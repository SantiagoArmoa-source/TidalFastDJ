"""Constructores modulares de los 5 sub-apartados de Configuración PySide6."""

from ui_qt.settings_tabs.account_tab import build_account_section
from ui_qt.settings_tabs.appearance_tab import (
    _BUILTIN_SKIN_DESC_KEYS,
    build_appearance_section,
    rebuild_skins_grid,
    skin_description_text,
)
from ui_qt.settings_tabs.audio_tab import build_audio_section
from ui_qt.settings_tabs.cache_tab import build_cache_section
from ui_qt.settings_tabs.integrations_tab import build_integrations_section
from ui_qt.settings_tabs.memory_tab import build_memory_section
from ui_qt.settings_tabs.common import (
    blocked_signals,
    btn_row,
    make_grid,
    muted_label,
    new_section_page,
    register_section,
    select_combo,
    sync_slider,
    wrap_scroll,
)
from ui_qt.settings_tabs.voices_tab import build_voices_section

__all__ = [
    "_BUILTIN_SKIN_DESC_KEYS",
    "blocked_signals",
    "btn_row",
    "build_account_section",
    "build_appearance_section",
    "build_audio_section",
    "build_cache_section",
    "build_integrations_section",
    "build_memory_section",
    "build_voices_section",
    "make_grid",
    "muted_label",
    "new_section_page",
    "rebuild_skins_grid",
    "register_section",
    "select_combo",
    "skin_description_text",
    "sync_slider",
    "wrap_scroll",
]
