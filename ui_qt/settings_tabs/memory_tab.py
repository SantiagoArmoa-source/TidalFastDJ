"""Constructor del sub-apartado Memoria e Inspector de Cooldowns."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QComboBox, QGroupBox, QHBoxLayout, QLabel, QListWidget, QVBoxLayout

from dj_memory import TIME_SLOTS, get_current_time_slot
from i18n import localize_time_slot, tr
from ui_qt.settings_tabs.common import (
    blocked_signals,
    make_grid,
    muted_label,
    new_section_page,
    register_section,
    select_combo,
)
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def build_memory_section(view: "SettingsViewWidget") -> None:
    """Construye el inspector de afinidades por franja, cooldowns activos y export/import JSON."""
    page, lay = new_section_page()

    view.gb_mem_summary = QGroupBox(tr("settings.memory_summary_group"))
    s_lay = QVBoxLayout(view.gb_mem_summary)
    s_lay.setSpacing(6)
    s_top = QHBoxLayout()
    s_top.setSpacing(6)
    view.lbl_mem_slot = QLabel(tr("settings.memory_slot_label"))
    view.cmb_mem_slot = QComboBox()
    with blocked_signals(view.cmb_mem_slot):
        for slot in TIME_SLOTS:
            view.cmb_mem_slot.addItem(localize_time_slot(slot), slot)
    select_combo(view.cmb_mem_slot, get_current_time_slot(), fallback_index=0)
    view.cmb_mem_slot.currentIndexChanged.connect(lambda _idx: view.refresh_memory_panel())
    view.btn_mem_refresh = make_button(
        tr("settings.memory_refresh"), slot=lambda: view.refresh_memory_panel()
    )
    s_top.addWidget(view.lbl_mem_slot)
    s_top.addWidget(view.cmb_mem_slot, 1)
    s_top.addWidget(view.btn_mem_refresh)
    s_lay.addLayout(s_top)

    view.lbl_mem_summary = QLabel(tr("settings.memory_empty"))
    view.lbl_mem_summary.setWordWrap(True)
    s_lay.addWidget(view.lbl_mem_summary)
    lay.addWidget(view.gb_mem_summary)

    view.gb_mem_cooldowns = QGroupBox(tr("settings.memory_cooldowns_group"))
    c_lay = QVBoxLayout(view.gb_mem_cooldowns)
    c_lay.setSpacing(6)
    view.lst_mem_cooldowns = QListWidget()
    view.lst_mem_cooldowns.setMinimumHeight(160)
    c_lay.addWidget(view.lst_mem_cooldowns)

    c_footer = QHBoxLayout()
    c_footer.setSpacing(6)
    view.btn_mem_unblock = make_button(
        tr("settings.memory_unblock"),
        obj_name="AccentButton",
        slot=view._unblock_selected_cooldown,
    )
    view.lbl_mem_cooldown_status = muted_label("")
    c_footer.addWidget(view.btn_mem_unblock)
    c_footer.addWidget(view.lbl_mem_cooldown_status, 1)
    c_lay.addLayout(c_footer)
    lay.addWidget(view.gb_mem_cooldowns)

    view.gb_mem_io = QGroupBox(tr("settings.memory_io_group"))
    io_grid = make_grid(view.gb_mem_io)
    view.btn_mem_export = make_button(
        tr("settings.memory_export"),
        obj_name="AccentButton",
        slot=view._open_export_memory_dialog,
    )
    view.btn_mem_import = make_button(
        tr("settings.memory_import"),
        slot=view._open_import_memory_dialog,
    )
    view.lbl_mem_io_status = muted_label("")
    io_grid.addWidget(view.btn_mem_export, 0, 0)
    io_grid.addWidget(view.btn_mem_import, 0, 1)
    io_grid.addWidget(view.lbl_mem_io_status, 1, 0, 1, 2)
    lay.addWidget(view.gb_mem_io)

    register_section(view, "memory", page, lay)
