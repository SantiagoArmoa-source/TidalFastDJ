"""Constructor del sub-apartado Sonido y EQ."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QComboBox, QGroupBox, QLabel, QSlider, QVBoxLayout

from i18n import tr
from ui_qt.settings_tabs.common import make_grid, muted_label, new_section_page, register_section
from ui_qt.widgets_qt import GraphicEqWidget, make_button
from voice_engine import DUCK_VOLUME_MAX, DUCK_VOLUME_MIN

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def build_audio_section(
    view: "SettingsViewWidget",
    *,
    initial_eq_enabled: bool,
    initial_eq_gains: Optional[list[float]],
) -> None:
    """Construye los controles de salida WASAPI, mezcla DJ y EQ de 10 bandas."""
    page, lay = new_section_page()

    view.gb_out = QGroupBox(tr("settings.audio_out_group"))
    grid = make_grid(view.gb_out)

    view.lbl_audio_quality = QLabel(tr("settings.audio_quality_label"))
    view.cmb_quality = QComboBox()
    view._populate_quality_combo(view._ui.active_quality())
    view.cmb_quality.currentIndexChanged.connect(view._on_quality_combo_changed)
    grid.addWidget(view.lbl_audio_quality, 0, 0)
    grid.addWidget(view.cmb_quality, 0, 1, 1, 2)

    view.chk_reload_qual = QCheckBox(tr("settings.audio_reload_qual"))
    view.chk_reload_qual.toggled.connect(view._ui.set_reload_on_quality)
    grid.addWidget(view.chk_reload_qual, 1, 0, 1, 3)

    view.lbl_audio_device = QLabel(tr("settings.audio_device_label"))
    view.cmb_device = QComboBox()
    view.cmb_device.currentIndexChanged.connect(view._on_device_combo_changed)
    view.btn_refresh_devices = make_button(
        "↻",
        obj_name="AccentButton",
        tooltip=tr("settings.audio_refresh_devices_tooltip"),
        slot=view._refresh_devices,
    )
    grid.addWidget(view.lbl_audio_device, 2, 0)
    grid.addWidget(view.cmb_device, 2, 1)
    grid.addWidget(view.btn_refresh_devices, 2, 2)

    view.chk_wasapi = QCheckBox(tr("settings.audio_wasapi_excl"))
    view.chk_wasapi.toggled.connect(view._ui._on_wasapi_exclusive_toggled)
    grid.addWidget(view.chk_wasapi, 3, 0, 1, 3)

    view.lbl_replaygain = QLabel(tr("settings.replaygain_label"))
    view.cmb_replaygain = QComboBox()
    view._populate_replaygain_combo(view._ui.active_replaygain_mode())
    view.cmb_replaygain.currentIndexChanged.connect(view._on_replaygain_combo_changed)
    grid.addWidget(view.lbl_replaygain, 4, 0)
    grid.addWidget(view.cmb_replaygain, 4, 1, 1, 2)

    view.lbl_replaygain_status = muted_label("", wrap=True)
    grid.addWidget(view.lbl_replaygain_status, 5, 0, 1, 3)
    view._update_replaygain_bypass_label(view._ui.wasapi_exclusive())

    view.lbl_transition_fade = QLabel(tr("settings.transition_fade_label"))
    view.cmb_transition_fade = QComboBox()
    view._populate_transition_fade_combo(view._ui.active_transition_fade_ms())
    view.cmb_transition_fade.currentIndexChanged.connect(view._on_transition_fade_combo_changed)
    grid.addWidget(view.lbl_transition_fade, 6, 0)
    grid.addWidget(view.cmb_transition_fade, 6, 1, 1, 2)
    lay.addWidget(view.gb_out)

    view.gb_dj = QGroupBox(tr("settings.dj_mix_group"))
    dj_grid = make_grid(view.gb_dj)

    view.lbl_voice_rate = QLabel(tr("settings.voice_rate_label"))
    view.cmb_rate = QComboBox()
    for r in ("+0%", "+4%", "+6%", "+10%"):
        view.cmb_rate.addItem(r, r)
    view.cmb_rate.currentIndexChanged.connect(
        lambda _i: view._ui.cb.on_voice_rate_change(str(view.cmb_rate.currentData()))
    )
    dj_grid.addWidget(view.lbl_voice_rate, 0, 0)
    dj_grid.addWidget(view.cmb_rate, 0, 1, 1, 2)

    slider_specs = (
        (1, "lbl_dj_vol_title", "settings.dj_vol_label", "sld_dj_vol", 0, 100, "lbl_dj_vol_val", "100%", view._on_dj_vol_slider),
        (
            2,
            "lbl_duck_title",
            "settings.duck_vol_label",
            "sld_duck",
            int(DUCK_VOLUME_MIN),
            int(DUCK_VOLUME_MAX),
            "lbl_duck_val",
            "20%",
            view._on_duck_slider,
        ),
        (3, "lbl_blocks_title", "settings.tracks_per_block_label", "sld_blocks", 3, 8, "lbl_blk_val", "5", view._on_blocks_slider),
    )
    for row, title_attr, key, sld_attr, lo, hi, val_attr, init_txt, handler in slider_specs:
        lbl_t = QLabel(tr(key))
        sld = QSlider(Qt.Orientation.Horizontal)
        sld.setRange(lo, hi)
        sld.valueChanged.connect(handler)
        lbl_v = QLabel(init_txt)
        lbl_v.setFixedWidth(44)
        setattr(view, title_attr, lbl_t)
        setattr(view, sld_attr, sld)
        setattr(view, val_attr, lbl_v)
        dj_grid.addWidget(lbl_t, row, 0)
        dj_grid.addWidget(sld, row, 1)
        dj_grid.addWidget(lbl_v, row, 2)
    lay.addWidget(view.gb_dj)

    view.gb_eq = QGroupBox(tr("settings.eq_group"))
    eq_lay = QVBoxLayout(view.gb_eq)
    view.eq_widget = GraphicEqWidget(view._skin, gains=initial_eq_gains, enabled=initial_eq_enabled, parent=view.gb_eq)
    view.eq_widget.setMinimumHeight(162)
    view.eq_widget.band_committed.connect(view._ui._on_eq_band_from_settings)
    view.eq_widget.preset_selected.connect(view._ui._on_eq_preset_from_settings)
    view.eq_widget.toggled.connect(view._ui._on_eq_toggle_from_settings)
    eq_lay.addWidget(view.eq_widget)
    lay.addWidget(view.gb_eq)

    register_section(view, "audio", page, lay)
    view.sync_dj_volume(view._ui.dj_volume())
