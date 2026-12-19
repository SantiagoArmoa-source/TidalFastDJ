"""Constructor del sub-apartado Gestión de caché."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QGroupBox, QLabel

from cache_manager import CACHE_KEYS
from i18n import localize_cache_label, tr
from ui_qt.settings_tabs.common import btn_row, make_grid, muted_label, new_section_page, register_section
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def build_cache_section(view: "SettingsViewWidget") -> None:
    """Construye los controles de inspección y limpieza segura de cachés."""
    page, lay = new_section_page()

    view.gb_cache = QGroupBox(tr("settings.cache_group"))
    c_grid = make_grid(view.gb_cache, h_space=10, v_space=8)

    view.lbl_cache_names = {}
    view.lbl_cache_stats = {}
    view.btn_cache_clear = {}
    for row, key in enumerate(CACHE_KEYS):
        lbl_name = QLabel(localize_cache_label(key))
        lbl_stat = muted_label(tr("settings.cache_calculating"))
        btn_clr = make_button(tr("settings.cache_clear"), slot=lambda _=False, k=key: view.clear_cache_async(k))
        c_grid.addWidget(lbl_name, row, 0)
        c_grid.addWidget(lbl_stat, row, 1)
        c_grid.addWidget(btn_clr, row, 2)
        view.lbl_cache_names[key] = lbl_name
        view.lbl_cache_stats[key] = lbl_stat
        view.btn_cache_clear[key] = btn_clr

    preload_row = len(CACHE_KEYS)
    view.lbl_preload_name = QLabel(tr("settings.cache_preload"))
    view.lbl_preload_stat = muted_label("0 B")
    view.btn_preload_clear = make_button(tr("settings.cache_clear"), slot=view.clear_preload_ram)
    c_grid.addWidget(view.lbl_preload_name, preload_row, 0)
    c_grid.addWidget(view.lbl_preload_stat, preload_row, 1)
    c_grid.addWidget(view.btn_preload_clear, preload_row, 2)

    view.btn_cache_refresh = make_button(tr("settings.cache_recalc"), slot=view.refresh_cache_stats)
    view.btn_cache_clear_all = make_button(
        tr("settings.cache_clear_all"),
        obj_name="DangerButton",
        slot=lambda: view.clear_cache_async("all"),
    )
    view.lbl_cache_feedback = QLabel("")
    view.lbl_cache_feedback.setObjectName("AccentLabel")
    actions = btn_row(view.btn_cache_refresh, view.btn_cache_clear_all, stretch_end=False)
    actions.addWidget(view.lbl_cache_feedback, 1)
    c_grid.addLayout(actions, preload_row + 1, 0, 1, 3)

    view.lbl_cache_safety = muted_label(tr("settings.cache_safety"), wrap=True)
    c_grid.addWidget(view.lbl_cache_safety, preload_row + 2, 0, 1, 3)

    lay.addWidget(view.gb_cache)
    register_section(view, "cache", page, lay)
