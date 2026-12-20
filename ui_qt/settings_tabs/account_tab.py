"""Constructor del sub-apartado Cuenta y credenciales."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QCheckBox, QComboBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout

from dj_brain import RECOMMENDED_GEMINI_MODELS
from i18n import tr
from ui_qt.settings_tabs.common import btn_row, make_grid, muted_label, new_section_page, register_section
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def build_account_section(view: "SettingsViewWidget", *, initial_gemini_model: str) -> None:
    """Construye los controles de TIDAL OAuth, credenciales Gemini y estadísticas RPG."""
    page, lay = new_section_page()

    view.gb_tidal = QGroupBox(tr("settings.tidal_group"))
    t_lay = QVBoxLayout(view.gb_tidal)
    t_lay.setSpacing(6)
    view.lbl_tidal_status = QLabel(tr("settings.tidal_connecting"))
    view.lbl_tidal_status.setObjectName("LcdScriptBox")
    view.lbl_tidal_status.setWordWrap(True)
    t_lay.addWidget(view.lbl_tidal_status)

    view.btn_tidal_reconnect = make_button(
        tr("settings.tidal_reconnect"), obj_name="AccentButton", slot=view._on_tidal_reconnect
    )
    view.btn_tidal_logout = make_button(
        tr("settings.tidal_logout"), obj_name="DangerButton", slot=view._on_tidal_logout
    )
    t_lay.addLayout(btn_row(view.btn_tidal_reconnect, view.btn_tidal_logout))

    view.chk_sync_likes_tidal = QCheckBox(tr("settings.sync_likes_tidal"))
    view.chk_sync_likes_tidal.setChecked(False)
    view.chk_sync_likes_tidal.toggled.connect(view._on_sync_likes_toggled)
    t_lay.addWidget(view.chk_sync_likes_tidal)
    lay.addWidget(view.gb_tidal)

    view.gb_creds = QGroupBox(tr("settings.creds_group"))
    c_grid = make_grid(view.gb_creds)

    view.lbl_gemini_key = QLabel(tr("settings.gemini_key_label"))
    view.txt_gemini_key = QLineEdit()
    view.txt_gemini_key.setEchoMode(QLineEdit.EchoMode.Password)
    view.txt_gemini_key.setPlaceholderText(tr("settings.gemini_key_placeholder"))
    view.btn_toggle_key = make_button(tr("settings.key_show"), slot=view._toggle_api_key_visibility)
    c_grid.addWidget(view.lbl_gemini_key, 0, 0)
    c_grid.addWidget(view.txt_gemini_key, 0, 1)
    c_grid.addWidget(view.btn_toggle_key, 0, 2)

    view.lbl_gemini_model = QLabel(tr("settings.gemini_model_label"))
    view.cmb_gemini_model = QComboBox()
    view.cmb_gemini_model.setEditable(False)
    view._populate_gemini_models(list(RECOMMENDED_GEMINI_MODELS), select_model=initial_gemini_model)
    view.btn_refresh_gemini_models = make_button(
        "↻",
        obj_name="AccentButton",
        tooltip=tr("settings.gemini_model_refresh_tooltip"),
        slot=view.load_gemini_models_async,
    )
    view.btn_test_gemini_model = make_button(tr("settings.gemini_test_btn"), slot=view.test_gemini_model_async)
    c_grid.addWidget(view.lbl_gemini_model, 1, 0)
    c_grid.addWidget(view.cmb_gemini_model, 1, 1)
    c_grid.addLayout(
        btn_row(view.btn_refresh_gemini_models, view.btn_test_gemini_model, stretch_end=False, spacing=4),
        1,
        2,
    )

    view.chk_gemini_fallback = QCheckBox(tr("settings.gemini_auto_fallback"))
    view.chk_gemini_fallback.setChecked(True)
    view.chk_gemini_fallback.toggled.connect(view._on_gemini_fallback_toggled)
    c_grid.addWidget(view.chk_gemini_fallback, 2, 0, 1, 3)

    view.btn_save_creds = make_button(tr("settings.save_creds"), obj_name="AccentButton", slot=view._save_credentials)
    view.lbl_creds_status = muted_label("")
    save_row = QHBoxLayout()
    save_row.addWidget(view.btn_save_creds)
    save_row.addWidget(view.lbl_creds_status, 1)
    c_grid.addLayout(save_row, 3, 0, 1, 3)
    lay.addWidget(view.gb_creds)

    view.gb_rpg = QGroupBox(tr("settings.rpg_group"))
    r_lay = QVBoxLayout(view.gb_rpg)
    view.stats_label = QLabel("")
    view.stats_label.setObjectName("LcdScriptBox")
    view.stats_label.setWordWrap(True)
    r_lay.addWidget(view.stats_label)
    lay.addWidget(view.gb_rpg)

    register_section(view, "account", page, lay)
