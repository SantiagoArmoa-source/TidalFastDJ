"""Constructor del sub-apartado Integraciones (Discord RPC y Scrobbling)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QCheckBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout

from i18n import tr
from ui_qt.settings_tabs.common import make_grid, muted_label, new_section_page, register_section
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


def _password_field(placeholder: str = "") -> QLineEdit:
    edit = QLineEdit()
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    if placeholder:
        edit.setPlaceholderText(placeholder)
    return edit


def build_integrations_section(view: "SettingsViewWidget") -> None:
    """Construye los controles opt-in de Discord Rich Presence, ListenBrainz y Last.fm."""
    page, lay = new_section_page()

    view.gb_int_discord = QGroupBox(tr("settings.int_discord_group"))
    d_grid = make_grid(view.gb_int_discord)
    view.chk_discord_rpc = QCheckBox(tr("settings.int_discord_enabled"))
    view.chk_discord_rpc.setChecked(False)
    view.chk_discord_rpc.toggled.connect(view._on_discord_rpc_toggled)
    d_grid.addWidget(view.chk_discord_rpc, 0, 0, 1, 2)

    view.lbl_discord_client_id = QLabel(tr("settings.int_discord_client_id"))
    view.txt_discord_client_id = QLineEdit()
    view.txt_discord_client_id.setPlaceholderText(tr("settings.int_discord_placeholder"))
    d_grid.addWidget(view.lbl_discord_client_id, 1, 0)
    d_grid.addWidget(view.txt_discord_client_id, 1, 1)
    lay.addWidget(view.gb_int_discord)

    view.gb_int_lb = QGroupBox(tr("settings.int_lb_group"))
    lb_grid = make_grid(view.gb_int_lb)
    view.chk_scrobble_lb = QCheckBox(tr("settings.int_lb_enabled"))
    view.chk_scrobble_lb.setChecked(False)
    view.chk_scrobble_lb.toggled.connect(view._on_scrobble_lb_toggled)
    lb_grid.addWidget(view.chk_scrobble_lb, 0, 0, 1, 2)

    view.lbl_lb_token = QLabel(tr("settings.int_lb_token"))
    view.txt_lb_token = _password_field(tr("settings.int_lb_placeholder"))
    lb_grid.addWidget(view.lbl_lb_token, 1, 0)
    lb_grid.addWidget(view.txt_lb_token, 1, 1)
    lay.addWidget(view.gb_int_lb)

    view.gb_int_lfm = QGroupBox(tr("settings.int_lfm_group"))
    lfm_grid = make_grid(view.gb_int_lfm)
    view.chk_scrobble_lfm = QCheckBox(tr("settings.int_lfm_enabled"))
    view.chk_scrobble_lfm.setChecked(False)
    view.chk_scrobble_lfm.toggled.connect(view._on_scrobble_lfm_toggled)
    lfm_grid.addWidget(view.chk_scrobble_lfm, 0, 0, 1, 2)

    view.lbl_lfm_api_key = QLabel(tr("settings.int_lfm_api_key"))
    view.txt_lfm_api_key = _password_field()
    lfm_grid.addWidget(view.lbl_lfm_api_key, 1, 0)
    lfm_grid.addWidget(view.txt_lfm_api_key, 1, 1)

    view.lbl_lfm_api_secret = QLabel(tr("settings.int_lfm_api_secret"))
    view.txt_lfm_api_secret = _password_field()
    lfm_grid.addWidget(view.lbl_lfm_api_secret, 2, 0)
    lfm_grid.addWidget(view.txt_lfm_api_secret, 2, 1)

    view.lbl_lfm_session_key = QLabel(tr("settings.int_lfm_session_key"))
    view.txt_lfm_session_key = _password_field()
    lfm_grid.addWidget(view.lbl_lfm_session_key, 3, 0)
    lfm_grid.addWidget(view.txt_lfm_session_key, 3, 1)
    lay.addWidget(view.gb_int_lfm)

    save_wrap = QVBoxLayout()
    save_wrap.setSpacing(6)
    save_row = QHBoxLayout()
    view.btn_save_int_creds = make_button(
        tr("settings.int_save_creds"),
        obj_name="AccentButton",
        slot=view._save_integration_credentials,
    )
    view.lbl_int_creds_status = muted_label("")
    save_row.addWidget(view.btn_save_int_creds)
    save_row.addWidget(view.lbl_int_creds_status, 1)
    save_wrap.addLayout(save_row)

    view.lbl_int_creds_hint = muted_label(tr("settings.int_creds_hint"), wrap=True)
    save_wrap.addWidget(view.lbl_int_creds_hint)
    lay.addLayout(save_wrap)

    register_section(view, "integrations", page, lay)
