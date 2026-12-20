"""Constructor y utilidades del sub-apartado Apariencia."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from i18n import SUPPORTED_LANGUAGES, get_language, tr
from skin_manager import Skin
from ui_qt.settings_tabs.common import btn_row, make_grid, muted_label, new_section_page, register_section
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget

_BUILTIN_SKIN_DESC_KEYS: dict[str, str] = {
    "winamp_classic": "settings.skin_desc.winamp_classic",
    "spotifast_dark": "settings.skin_desc.spotifast_dark",
    "cyber_amber": "settings.skin_desc.cyber_amber",
    "black_magenta": "settings.skin_desc.black_magenta",
}


def skin_description_text(skin: Skin) -> str:
    """Devuelve la descripción traducida para los 4 skins integrados o el campo del JSON externo."""
    key = _BUILTIN_SKIN_DESC_KEYS.get(skin.skin_id)
    if key is not None:
        return tr(key)
    return skin.description or tr("settings.skin_default_desc", name=skin.name)


def rebuild_skins_grid(view: "SettingsViewWidget") -> None:
    """Reconstruye las tarjetas de skins disponibles en la grilla de Apariencia."""
    while view.skin_cards_grid.count():
        item = view.skin_cards_grid.takeAt(0)
        if item.widget() is not None:
            item.widget().deleteLater()
    view.skin_buttons.clear()
    view.skin_desc_labels.clear()

    active_id = view._ui.skins.active_skin.skin_id
    for idx, skin in enumerate(view._ui.skins.list_skins()):
        card = QFrame()
        card.setObjectName("SettingsCard")
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(8, 8, 8, 8)
        c_lay.setSpacing(6)

        swatches = QHBoxLayout()
        swatches.setSpacing(4)
        for hex_col in (skin.window_bg, skin.panel_bg, skin.accent_color, skin.lcd_fg):
            sw = QFrame()
            sw.setFixedSize(18, 12)
            sw.setStyleSheet(f"background-color: {hex_col}; border: 1px solid {skin.bevel_light};")
            swatches.addWidget(sw)
        swatches.addStretch(1)
        c_lay.addLayout(swatches)

        btn = make_button(skin.name, slot=lambda _=False, sid=skin.skin_id: view._ui._select_skin_live(sid))
        btn.setProperty("active", "true" if skin.skin_id == active_id else "false")
        c_lay.addWidget(btn)
        view.skin_buttons[skin.skin_id] = btn

        lbl_desc = muted_label(skin_description_text(skin), wrap=True)
        c_lay.addWidget(lbl_desc)
        view.skin_desc_labels[skin.skin_id] = lbl_desc
        view.skin_cards_grid.addWidget(card, idx // 2, idx % 2)


def build_appearance_section(view: "SettingsViewWidget") -> None:
    """Construye los controles de idioma, bandeja del sistema, skins y fondo personalizado."""
    page, lay = new_section_page()

    view.gb_language = QGroupBox(tr("settings.language_group"))
    lang_grid = make_grid(view.gb_language)
    view.lbl_language = QLabel(tr("settings.language_label"))
    view.cmb_language = QComboBox()
    for code, display_name in SUPPORTED_LANGUAGES:
        view.cmb_language.addItem(display_name, code)
    view.sync_language(get_language())
    view.cmb_language.currentIndexChanged.connect(view._on_language_combo_changed)
    view.lbl_language_hint = muted_label(tr("settings.language_hint"), wrap=True)
    lang_grid.addWidget(view.lbl_language, 0, 0)
    lang_grid.addWidget(view.cmb_language, 0, 1)
    lang_grid.addWidget(view.lbl_language_hint, 1, 0, 1, 2)
    lay.addWidget(view.gb_language)

    view.gb_window_behavior = QGroupBox(tr("settings.window_behavior_group"))
    wb_lay = QVBoxLayout(view.gb_window_behavior)
    wb_lay.setSpacing(6)
    view.chk_close_to_tray = QCheckBox(tr("settings.close_to_tray"))
    view.chk_close_to_tray.setChecked(view._ui.close_to_tray())
    view.chk_close_to_tray.toggled.connect(view._ui.set_close_to_tray)
    wb_lay.addWidget(view.chk_close_to_tray)
    lay.addWidget(view.gb_window_behavior)

    view.gb_visualizer = QGroupBox(tr("settings.visualizer_group"))
    vis_lay = QVBoxLayout(view.gb_visualizer)
    vis_lay.setSpacing(6)
    view.chk_visualizer_live_fft = QCheckBox(tr("settings.visualizer_live_fft"))
    view.chk_visualizer_live_fft.setChecked(view._ui.visualizer_live_fft())
    view.chk_visualizer_live_fft.toggled.connect(view._ui.set_visualizer_live_fft)
    view.chk_visualizer_gpu_shader = QCheckBox(tr("settings.visualizer_gpu_shader"))
    view.chk_visualizer_gpu_shader.setChecked(view._ui.visualizer_gpu_shader())
    view.chk_visualizer_gpu_shader.toggled.connect(view._ui.set_visualizer_gpu_shader)
    view.lbl_visualizer_hint = muted_label(tr("settings.visualizer_hint"), wrap=True)
    vis_lay.addWidget(view.chk_visualizer_live_fft)
    vis_lay.addWidget(view.chk_visualizer_gpu_shader)
    vis_lay.addWidget(view.lbl_visualizer_hint)
    lay.addWidget(view.gb_visualizer)

    view.gb_skins = QGroupBox(tr("settings.skins_group"))
    s_lay = QVBoxLayout(view.gb_skins)
    s_lay.setSpacing(8)
    view.skin_cards_container = QWidget()
    view.skin_cards_grid = QGridLayout(view.skin_cards_container)
    view.skin_cards_grid.setContentsMargins(0, 0, 0, 0)
    view.skin_cards_grid.setSpacing(8)
    view.skin_buttons = {}
    view.skin_desc_labels = {}
    s_lay.addWidget(view.skin_cards_container)

    view.btn_reload_skins = make_button(tr("settings.skins_reload"), slot=view._ui._reload_skins_folder)
    view.btn_open_skins_dir = make_button(tr("settings.skins_open_dir"), slot=view._open_skins_folder)
    s_lay.addLayout(btn_row(view.btn_reload_skins, view.btn_open_skins_dir))
    lay.addWidget(view.gb_skins)

    view.gb_bg = QGroupBox(tr("settings.bg_group"))
    bg_grid = make_grid(view.gb_bg, v_space=8)
    view.lbl_bg_current_title = QLabel(tr("settings.bg_current_label"))
    view.lbl_bg_path = muted_label(tr("settings.bg_none"), wrap=True)
    bg_grid.addWidget(view.lbl_bg_current_title, 0, 0)
    bg_grid.addWidget(view.lbl_bg_path, 0, 1, 1, 2)

    view.btn_choose_bg = make_button(tr("settings.bg_choose"), obj_name="AccentButton", slot=view._ui._choose_custom_bg)
    view.btn_clear_bg = make_button(tr("settings.bg_clear"), slot=view._ui._clear_custom_bg)
    bg_grid.addLayout(btn_row(view.btn_choose_bg, view.btn_clear_bg), 1, 0, 1, 3)

    view.lbl_bg_opacity_title = QLabel(tr("settings.bg_opacity_label"))
    view.sld_bg_opacity = QSlider(Qt.Orientation.Horizontal)
    view.sld_bg_opacity.setRange(0, 100)
    view.sld_bg_opacity.valueChanged.connect(view._on_bg_opacity_slider)
    view.lbl_bg_opacity = QLabel("30%")
    view.lbl_bg_opacity.setFixedWidth(48)
    bg_grid.addWidget(view.lbl_bg_opacity_title, 2, 0)
    bg_grid.addWidget(view.sld_bg_opacity, 2, 1)
    bg_grid.addWidget(view.lbl_bg_opacity, 2, 2)

    view.btn_reset_bg_opacity = make_button(tr("settings.bg_reset_opacity"), slot=view._on_reset_bg_opacity)
    bg_grid.addWidget(view.btn_reset_bg_opacity, 3, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
    lay.addWidget(view.gb_bg)

    register_section(view, "appearance", page, lay)
    view.rebuild_skins_grid()
