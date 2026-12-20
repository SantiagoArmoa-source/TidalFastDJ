"""Constructor del sub-apartado Voces TTS."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QVBoxLayout

from dj_brain import DEFAULT_DJ_PERSONA, DEFAULT_DJ_SPEECH_FREQUENCY, DJ_SPEECH_FREQUENCIES, VALID_DJ_PERSONAS
from i18n import tr
from ui_qt.settings_tabs.common import blocked_signals, make_grid, muted_label, new_section_page, register_section, select_combo
from ui_qt.widgets_qt import make_button
from voice_engine import DEFAULT_VOICE_ID

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def build_voices_section(view: "SettingsViewWidget") -> None:
    """Construye los controles de voz activa, alta manual y catálogo Edge TTS."""
    page, lay = new_section_page()

    view.gb_voices_active = QGroupBox(tr("settings.voices_active_group"))
    a_grid = make_grid(view.gb_voices_active)
    view.lbl_voice_selected = QLabel(tr("settings.voices_selected_label"))
    view.cmb_voice = QComboBox()
    view.cmb_voice.currentIndexChanged.connect(view._on_voice_combo_changed)
    view.btn_test_voice = make_button(
        tr("settings.voices_test"), obj_name="AccentButton", slot=view._ui.cb.on_test_voice
    )
    view.btn_remove_voice = make_button(
        tr("settings.voices_remove"), obj_name="DangerButton", slot=view._remove_selected_custom_voice
    )
    view.lbl_voice_status = muted_label("")
    a_grid.addWidget(view.lbl_voice_selected, 0, 0)
    a_grid.addWidget(view.cmb_voice, 0, 1)
    a_grid.addWidget(view.btn_test_voice, 0, 2)
    a_grid.addWidget(view.btn_remove_voice, 1, 0, 1, 2, Qt.AlignmentFlag.AlignLeft)
    a_grid.addWidget(view.lbl_voice_status, 2, 0, 1, 3)
    lay.addWidget(view.gb_voices_active)

    view.gb_voices_persona = QGroupBox(tr("settings.voices_persona_group"))
    p_grid = make_grid(view.gb_voices_persona)
    view.lbl_dj_persona = QLabel(tr("settings.voices_persona_label"))
    view.cmb_dj_persona = QComboBox()
    with blocked_signals(view.cmb_dj_persona):
        for p_id in VALID_DJ_PERSONAS:
            view.cmb_dj_persona.addItem(tr(f"settings.persona_{p_id}"), p_id)
    select_combo(view.cmb_dj_persona, DEFAULT_DJ_PERSONA, fallback_index=0)
    view.cmb_dj_persona.currentIndexChanged.connect(view._on_dj_persona_changed)

    view.lbl_dj_freq = QLabel(tr("settings.voices_freq_label"))
    view.cmb_dj_speech_freq = QComboBox()
    with blocked_signals(view.cmb_dj_speech_freq):
        for f_id in DJ_SPEECH_FREQUENCIES:
            view.cmb_dj_speech_freq.addItem(tr(f"settings.freq_{f_id}"), f_id)
    select_combo(view.cmb_dj_speech_freq, DEFAULT_DJ_SPEECH_FREQUENCY, fallback_index=0)
    view.cmb_dj_speech_freq.currentIndexChanged.connect(view._on_dj_speech_freq_changed)

    p_grid.addWidget(view.lbl_dj_persona, 0, 0)
    p_grid.addWidget(view.cmb_dj_persona, 0, 1)
    p_grid.addWidget(view.lbl_dj_freq, 1, 0)
    p_grid.addWidget(view.cmb_dj_speech_freq, 1, 1)
    lay.addWidget(view.gb_voices_persona)

    view.gb_voices_manual = QGroupBox(tr("settings.voices_manual_group"))
    m_grid = make_grid(view.gb_voices_manual)
    view.lbl_voice_shortname = QLabel(tr("settings.voices_shortname_label"))
    view.txt_manual_voice_id = QLineEdit()
    view.txt_manual_voice_id.setPlaceholderText(tr("settings.voices_shortname_placeholder"))
    view.lbl_voice_label_opt = QLabel(tr("settings.voices_label_opt"))
    view.txt_manual_voice_label = QLineEdit()
    view.txt_manual_voice_label.setPlaceholderText(tr("settings.voices_label_placeholder"))
    view.btn_add_manual_voice = make_button(
        tr("settings.voices_add"), obj_name="AccentButton", slot=view._add_manual_voice
    )
    m_grid.addWidget(view.lbl_voice_shortname, 0, 0)
    m_grid.addWidget(view.txt_manual_voice_id, 0, 1)
    m_grid.addWidget(view.lbl_voice_label_opt, 1, 0)
    m_grid.addWidget(view.txt_manual_voice_label, 1, 1)
    m_grid.addWidget(view.btn_add_manual_voice, 0, 2, 2, 1)
    lay.addWidget(view.gb_voices_manual)

    view.gb_voices_cat = QGroupBox(tr("settings.voices_catalog_group"))
    cat_lay = QVBoxLayout(view.gb_voices_cat)
    cat_lay.setSpacing(6)
    view.txt_voice_filter = QLineEdit()
    view.txt_voice_filter.setPlaceholderText(tr("settings.voices_filter_placeholder"))
    view.txt_voice_filter.textChanged.connect(view._filter_edge_voices_list)
    view.btn_load_edge_voices = make_button(tr("settings.voices_load_catalog"), slot=view.load_edge_voices_async)
    f_row = QHBoxLayout()
    f_row.setSpacing(6)
    f_row.addWidget(view.txt_voice_filter, 1)
    f_row.addWidget(view.btn_load_edge_voices)
    cat_lay.addLayout(f_row)

    view.lst_edge_voices = QListWidget()
    view.lst_edge_voices.setMinimumHeight(150)
    view.lst_edge_voices.itemDoubleClicked.connect(lambda _it: view._add_selected_edge_voice())
    cat_lay.addWidget(view.lst_edge_voices)

    view.btn_add_selected_voice = make_button(
        tr("settings.voices_add_selected"), obj_name="AccentButton", slot=view._add_selected_edge_voice
    )
    view.lbl_edge_status = muted_label(tr("settings.voices_catalog_idle"))
    cat_footer = QHBoxLayout()
    cat_footer.addWidget(view.btn_add_selected_voice)
    cat_footer.addWidget(view.lbl_edge_status, 1)
    cat_lay.addLayout(cat_footer)
    lay.addWidget(view.gb_voices_cat)

    register_section(view, "voices", page, lay)
    view._populate_voice_combo(DEFAULT_VOICE_ID)
