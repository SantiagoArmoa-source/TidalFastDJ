"""Vista integrada de Configuración (5 sub-apartados) para PySide6.

Sub-apartados:
1. Cuenta y credenciales (TIDAL OAuth + API keys ocultas con toggle, selector desplegable
   `GEMINI_MODEL` con actualización asíncrona desde la API y `save_env_setting()`)
2. Sonido y EQ (calidad preferida, salida WASAPI exclusivo y EQ de 10 bandas sincronizado)
3. Apariencia (selector de idioma en vivo, selector de skins con paleta, recargar/abrir carpeta,
   `bg_image` y `bg_image_opacity`)
4. Gestión de caché (conectada a `cache_manager.py` en hilo de fondo, nunca toca archivos protegidos)
5. Voces TTS (voz activa, probar voz, catálogo `edge_tts.list_voices()` filtrable en segundo plano,
   alta manual por ShortName y borrado seguro manteniendo al menos 1 voz)
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cache_manager import CACHE_KEYS, CacheStats, clear_target, compute_stats, default_targets, format_size
from config import normalize_gemini_model, refresh_settings, save_env_setting, settings
from dj_brain import (
    DEFAULT_DJ_PERSONA,
    DEFAULT_DJ_SPEECH_FREQUENCY,
    DJ_SPEECH_FREQUENCIES,
    RECOMMENDED_GEMINI_MODELS,
    VALID_DJ_PERSONAS,
    fetch_gemini_models,
    test_gemini_model,
)
from dj_memory import TIME_SLOTS
from i18n import (
    get_language,
    localize_cache_label,
    localize_cooldown_reason,
    localize_pillar,
    localize_quality_option,
    localize_time_slot,
    tr,
)
from skin_manager import Skin
from tidal_engine import AUDIO_QUALITY_OPTIONS
from ui_qt.settings_tabs import (
    blocked_signals as _blocked_signals,
    build_account_section,
    build_appearance_section,
    build_audio_section,
    build_cache_section,
    build_integrations_section,
    build_memory_section,
    build_voices_section,
    new_section_page as _new_section_page,
    rebuild_skins_grid as _rebuild_skins_grid_impl,
    register_section as _register_section_impl,
    select_combo as _select_combo,
    skin_description_text as _skin_description_text,
    sync_slider as _sync_slider,
)
from ui_qt.widgets_qt import make_button, set_widget_active
from user_prefs import VALID_REPLAYGAIN_MODES, VALID_TRANSITION_FADE_MS
from voice_engine import (
    AVAILABLE_VOICES,
    DEFAULT_VOICE_ID,
    build_voice_catalog,
    fetch_edge_voices,
    is_valid_voice_id,
    sanitize_custom_voices,
)

if TYPE_CHECKING:
    from ui_qt.main_window import TidalFastQtWindow

logger = logging.getLogger(__name__)

SETTINGS_SECTIONS: tuple[tuple[str, str], ...] = (
    ("account", "settings.tab_account"),
    ("audio", "settings.tab_audio"),
    ("appearance", "settings.tab_appearance"),
    ("cache", "settings.tab_cache"),
    ("voices", "settings.tab_voices"),
    ("memory", "settings.tab_memory"),
    ("integrations", "settings.tab_integrations"),
)

_BUILTIN_VOICE_IDS: frozenset[str] = frozenset(vid.lower() for vid, _, _ in AVAILABLE_VOICES)


def _escape_qt_mnemonic(text: str) -> str:
    """Escapa '&' literal como '&&' para que Qt no lo consuma como atajo mnemónico."""
    return text.replace("&", "&&")


def _settings_group_bindings(view: "SettingsViewWidget") -> tuple[tuple[QGroupBox, str], ...]:
    return (
        (view.gb_tidal, "settings.tidal_group"),
        (view.gb_creds, "settings.creds_group"),
        (view.gb_rpg, "settings.rpg_group"),
        (view.gb_out, "settings.audio_out_group"),
        (view.gb_dj, "settings.dj_mix_group"),
        (view.gb_eq, "settings.eq_group"),
        (view.gb_language, "settings.language_group"),
        (view.gb_window_behavior, "settings.window_behavior_group"),
        (view.gb_visualizer, "settings.visualizer_group"),
        (view.gb_skins, "settings.skins_group"),
        (view.gb_bg, "settings.bg_group"),
        (view.gb_cache, "settings.cache_group"),
        (view.gb_voices_active, "settings.voices_active_group"),
        (view.gb_voices_persona, "settings.voices_persona_group"),
        (view.gb_voices_manual, "settings.voices_manual_group"),
        (view.gb_voices_cat, "settings.voices_catalog_group"),
        (view.gb_mem_summary, "settings.memory_summary_group"),
        (view.gb_mem_cooldowns, "settings.memory_cooldowns_group"),
        (view.gb_mem_io, "settings.memory_io_group"),
        (view.gb_int_discord, "settings.int_discord_group"),
        (view.gb_int_lb, "settings.int_lb_group"),
        (view.gb_int_lfm, "settings.int_lfm_group"),
    )


class SettingsViewWidget(QWidget):
    """Vista integrada de Configuración dentro del `QStackedWidget` principal."""

    _sig_cache_stats = Signal(object)
    _sig_cache_cleared = Signal(str, object)
    _sig_edge_voices = Signal(object, str)
    _sig_gemini_models = Signal(object, str)
    _sig_gemini_test = Signal(object)

    def __init__(
        self,
        main_win: "TidalFastQtWindow",
        skin: Skin,
        *,
        initial_eq_enabled: bool = True,
        initial_eq_gains: Optional[list[float]] = None,
        initial_custom_voices: Optional[list[dict[str, str]]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._ui = main_win
        self._skin = skin
        self._active_section: str = "account"
        self._closed: bool = False
        self._custom_voices: list[dict[str, str]] = sanitize_custom_voices(initial_custom_voices or [])
        self._edge_catalog: list[dict[str, str]] = []
        self._discovered_gemini_models: list[str] = []
        self._last_cache_stats: dict[str, CacheStats] = {}
        self._last_runtime_cache_stats: dict[str, Any] = {}
        self._cache_base_dir: Optional[Path] = None
        self._pool: Optional[ThreadPoolExecutor] = None

        self._sig_cache_stats.connect(self._on_cache_stats_ready)
        self._sig_cache_cleared.connect(self._on_cache_cleared_ready)
        self._sig_edge_voices.connect(self._on_edge_voices_ready)
        self._sig_gemini_models.connect(self._on_gemini_models_ready)
        self._sig_gemini_test.connect(self._on_gemini_test_ready)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(10)

        hdr_row = QHBoxLayout()
        self.lbl_page_title = QLabel(tr("settings.title"))
        self.lbl_page_title.setObjectName("PageTitle")
        hdr_row.addWidget(self.lbl_page_title)
        hdr_row.addStretch(1)
        root.addLayout(hdr_row)

        tabs_row = QHBoxLayout()
        tabs_row.setSpacing(6)
        self.section_buttons: dict[str, QPushButton] = {}
        for sid, label_key in SETTINGS_SECTIONS:
            btn = make_button(
                _escape_qt_mnemonic(tr(label_key)),
                obj_name="SettingsTabButton",
                slot=lambda _=False, s=sid: self.select_section(s),
            )
            tabs_row.addWidget(btn)
            self.section_buttons[sid] = btn
        tabs_row.addStretch(1)
        root.addLayout(tabs_row)

        self.sub_stack = QStackedWidget()
        root.addWidget(self.sub_stack, 1)

        self._section_index: dict[str, int] = {}
        self._build_account_section()
        self._build_audio_section(initial_eq_enabled=initial_eq_enabled, initial_eq_gains=initial_eq_gains)
        self._build_appearance_section()
        self._build_cache_section()
        self._build_voices_section()
        self._build_memory_section()
        self._build_integrations_section()
        self._mem_cooldown_status_state: Optional[tuple[str, dict[str, Any]]] = None

        for gb, key in _settings_group_bindings(self):
            gb.setTitle(_escape_qt_mnemonic(tr(key)))
        self.select_section("account", refresh=False)

    def _submit_bg(self, fn: Callable[[], None]) -> None:
        if self._closed:
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="TidalFast-SettingsBg")
        try:
            self._pool.submit(fn)
        except RuntimeError:
            pass

    def _new_section(self) -> tuple[QWidget, QVBoxLayout]:
        return _new_section_page()

    def _register_section(self, key: str, page: QWidget, lay: QVBoxLayout) -> None:
        _register_section_impl(self, key, page, lay)

    # ------------------------------------------------------------------
    # Construcción de los 5 sub-apartados (delegada a `ui_qt/settings_tabs/`)
    # ------------------------------------------------------------------

    def _build_account_section(self) -> None:
        build_account_section(self, initial_gemini_model=settings.gemini_model)

    def _build_audio_section(self, *, initial_eq_enabled: bool, initial_eq_gains: Optional[list[float]]) -> None:
        build_audio_section(
            self,
            initial_eq_enabled=initial_eq_enabled,
            initial_eq_gains=initial_eq_gains,
        )

    def _build_appearance_section(self) -> None:
        build_appearance_section(self)

    def _build_cache_section(self) -> None:
        build_cache_section(self)

    def _build_voices_section(self) -> None:
        build_voices_section(self)

    def _build_memory_section(self) -> None:
        build_memory_section(self)

    def _build_integrations_section(self) -> None:
        build_integrations_section(self)

    # ------------------------------------------------------------------
    # Internacionalización en vivo (`retranslate_ui`)
    # ------------------------------------------------------------------

    def _retranslate_device_items(self) -> None:
        auto_label = tr("bar.wasapi_auto")
        with _blocked_signals(self.cmb_device):
            for idx in range(self.cmb_device.count()):
                if self.cmb_device.itemData(idx) == "auto":
                    self.cmb_device.setItemText(idx, auto_label)

    def retranslate_ui(self) -> None:
        """Actualiza en vivo todos los textos de las 5 sub-secciones de Configuración."""
        for sid, label_key in SETTINGS_SECTIONS:
            if sid in self.section_buttons:
                self.section_buttons[sid].setText(_escape_qt_mnemonic(tr(label_key)))

        for gb, key in _settings_group_bindings(self):
            gb.setTitle(_escape_qt_mnemonic(tr(key)))
        self._retranslate_device_items()

        for w, key in (
            (self.lbl_page_title, "settings.title"),
            (self.btn_tidal_reconnect, "settings.tidal_reconnect"),
            (self.btn_tidal_logout, "settings.tidal_logout"),
            (self.chk_sync_likes_tidal, "settings.sync_likes_tidal"),
            (self.lbl_gemini_key, "settings.gemini_key_label"),
            (self.lbl_gemini_model, "settings.gemini_model_label"),
            (self.btn_test_gemini_model, "settings.gemini_test_btn"),
            (self.chk_gemini_fallback, "settings.gemini_auto_fallback"),
            (self.btn_save_creds, "settings.save_creds"),
            (self.lbl_audio_quality, "settings.audio_quality_label"),
            (self.chk_reload_qual, "settings.audio_reload_qual"),
            (self.lbl_audio_device, "settings.audio_device_label"),
            (self.chk_wasapi, "settings.audio_wasapi_excl"),
            (self.lbl_replaygain, "settings.replaygain_label"),
            (self.lbl_transition_fade, "settings.transition_fade_label"),
            (self.lbl_voice_rate, "settings.voice_rate_label"),
            (self.lbl_dj_vol_title, "settings.dj_vol_label"),
            (self.lbl_duck_title, "settings.duck_vol_label"),
            (self.lbl_blocks_title, "settings.tracks_per_block_label"),
            (self.lbl_language, "settings.language_label"),
            (self.lbl_language_hint, "settings.language_hint"),
            (self.chk_close_to_tray, "settings.close_to_tray"),
            (self.chk_visualizer_live_fft, "settings.visualizer_live_fft"),
            (self.chk_visualizer_gpu_shader, "settings.visualizer_gpu_shader"),
            (self.lbl_visualizer_hint, "settings.visualizer_hint"),
            (self.btn_reload_skins, "settings.skins_reload"),
            (self.btn_open_skins_dir, "settings.skins_open_dir"),
            (self.lbl_bg_current_title, "settings.bg_current_label"),
            (self.btn_choose_bg, "settings.bg_choose"),
            (self.btn_clear_bg, "settings.bg_clear"),
            (self.lbl_bg_opacity_title, "settings.bg_opacity_label"),
            (self.btn_reset_bg_opacity, "settings.bg_reset_opacity"),
            (self.lbl_preload_name, "settings.cache_preload"),
            (self.btn_preload_clear, "settings.cache_clear"),
            (self.btn_cache_refresh, "settings.cache_recalc"),
            (self.btn_cache_clear_all, "settings.cache_clear_all"),
            (self.lbl_cache_safety, "settings.cache_safety"),
            (self.lbl_voice_selected, "settings.voices_selected_label"),
            (self.btn_test_voice, "settings.voices_test"),
            (self.btn_remove_voice, "settings.voices_remove"),
            (self.lbl_dj_persona, "settings.voices_persona_label"),
            (self.lbl_dj_freq, "settings.voices_freq_label"),
            (self.lbl_voice_shortname, "settings.voices_shortname_label"),
            (self.lbl_voice_label_opt, "settings.voices_label_opt"),
            (self.btn_add_manual_voice, "settings.voices_add"),
            (self.btn_load_edge_voices, "settings.voices_load_catalog"),
            (self.btn_add_selected_voice, "settings.voices_add_selected"),
            (self.lbl_mem_slot, "settings.memory_slot_label"),
            (self.btn_mem_refresh, "settings.memory_refresh"),
            (self.btn_mem_unblock, "settings.memory_unblock"),
            (self.btn_mem_export, "settings.memory_export"),
            (self.btn_mem_import, "settings.memory_import"),
            (self.chk_discord_rpc, "settings.int_discord_enabled"),
            (self.lbl_discord_client_id, "settings.int_discord_client_id"),
            (self.chk_scrobble_lb, "settings.int_lb_enabled"),
            (self.lbl_lb_token, "settings.int_lb_token"),
            (self.chk_scrobble_lfm, "settings.int_lfm_enabled"),
            (self.lbl_lfm_api_key, "settings.int_lfm_api_key"),
            (self.lbl_lfm_api_secret, "settings.int_lfm_api_secret"),
            (self.lbl_lfm_session_key, "settings.int_lfm_session_key"),
            (self.btn_save_int_creds, "settings.int_save_creds"),
            (self.lbl_int_creds_hint, "settings.int_creds_hint"),
        ):
            w.setText(tr(key))

        for le, key in (
            (self.txt_gemini_key, "settings.gemini_key_placeholder"),
            (self.txt_manual_voice_id, "settings.voices_shortname_placeholder"),
            (self.txt_manual_voice_label, "settings.voices_label_placeholder"),
            (self.txt_voice_filter, "settings.voices_filter_placeholder"),
            (self.txt_discord_client_id, "settings.int_discord_placeholder"),
            (self.txt_lb_token, "settings.int_lb_placeholder"),
        ):
            le.setPlaceholderText(tr(key))

        self.btn_refresh_gemini_models.setToolTip(tr("settings.gemini_model_refresh_tooltip"))
        self.btn_refresh_devices.setToolTip(tr("settings.audio_refresh_devices_tooltip"))

        is_hidden = self.txt_gemini_key.echoMode() == QLineEdit.EchoMode.Password
        self.btn_toggle_key.setText(tr("settings.key_show") if is_hidden else tr("settings.key_hide"))
        prev_model = self._selected_gemini_model_value()
        auto_idx = self.cmb_gemini_model.findData("auto")
        if auto_idx >= 0:
            with _blocked_signals(self.cmb_gemini_model):
                self.cmb_gemini_model.setItemText(auto_idx, tr("settings.gemini_model_auto"))
                target_idx = self.cmb_gemini_model.findData(prev_model)
                if target_idx >= 0:
                    self.cmb_gemini_model.setCurrentIndex(target_idx)

        snap = self._resolve_snapshot(None)
        if snap:
            self.lbl_tidal_status.setText(
                str(snap.get("tidal_account") or snap.get("connection_status") or tr("settings.tidal_connecting"))
            )
            self.refresh_stats(snap)
        else:
            self.refresh_stats()

        self._populate_quality_combo(str(self.cmb_quality.currentData() or self._ui.active_quality()))
        self._populate_replaygain_combo(str(self.cmb_replaygain.currentData() or self._ui.active_replaygain_mode()))
        self._update_replaygain_bypass_label(self.chk_wasapi.isChecked())
        raw_fade = self.cmb_transition_fade.currentData()
        self._populate_transition_fade_combo(
            int(raw_fade) if raw_fade is not None else self._ui.active_transition_fade_ms()
        )
        self.eq_widget.retranslate_ui()
        self.sync_language(get_language())
        self._retranslate_skin_descriptions()
        self._sync_bg_controls()

        for key in CACHE_KEYS:
            self.lbl_cache_names[key].setText(localize_cache_label(key))
            self.btn_cache_clear[key].setText(tr("settings.cache_clear"))
        self._render_cache_labels()

        if self.txt_voice_filter.text().strip() in ("es-", "en-"):
            with _blocked_signals(self.txt_voice_filter):
                self.txt_voice_filter.setText(tr("settings.voices_filter_default"))
        if self._edge_catalog:
            self._filter_edge_voices_list()
        else:
            self.lbl_edge_status.setText(tr("settings.voices_catalog_idle"))

        self._retranslate_persona_and_memory_combos()
        prev_cd_state = self._mem_cooldown_status_state
        self.refresh_memory_panel()
        if prev_cd_state is not None and prev_cd_state[0] in ("settings.memory_select_first", "settings.memory_unblocked"):
            self._mem_cooldown_status_state = prev_cd_state
            self.lbl_mem_cooldown_status.setText(tr(prev_cd_state[0], **prev_cd_state[1]))

    # ------------------------------------------------------------------
    # Navegación de sub-apartados y refresco de estado
    # ------------------------------------------------------------------

    def active_section(self) -> str:
        return self._active_section

    def select_section(self, section_id: str, *, refresh: bool = True) -> None:
        if section_id not in self._section_index:
            section_id = "account"
        self._active_section = section_id
        self.sub_stack.setCurrentIndex(self._section_index[section_id])
        for sid, btn in self.section_buttons.items():
            set_widget_active(btn, sid == section_id)
        if refresh:
            if section_id == "cache":
                self.refresh_cache_stats()
            elif section_id == "appearance":
                self.rebuild_skins_grid()
                self._sync_bg_controls()
            elif section_id == "memory":
                self.refresh_memory_panel()
            elif section_id in ("account", "audio", "voices", "integrations"):
                self.refresh_from_snapshot()

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self.eq_widget.set_skin(skin)
        self.rebuild_skins_grid()
        self._sync_bg_controls()

    def sync_language(self, lang: str) -> None:
        _select_combo(self.cmb_language, lang)

    def _on_language_combo_changed(self, _idx: int) -> None:
        self._ui.set_language(str(self.cmb_language.currentData() or "es"))

    def _resolve_snapshot(self, snap: Optional[dict[str, Any]]) -> dict[str, Any]:
        try:
            raw = snap if snap is not None else self._ui.cb.on_get_settings_snapshot()
            return raw if isinstance(raw, dict) else {}
        except Exception as exc:
            logger.debug("Snapshot de configuración no disponible: %s", exc)
            return {}

    def refresh_from_snapshot(self, snap: Optional[dict[str, Any]] = None) -> None:
        """Sincroniza todos los controles desde el snapshot del backend SIN disparar callbacks."""
        data = self._resolve_snapshot(snap)

        self.lbl_tidal_status.setText(
            str(data.get("tidal_account") or data.get("connection_status") or tr("settings.tidal_connecting"))
        )

        cur_key = str(data.get("gemini_api_key", settings.gemini_api_key) or "")
        raw_model = data["gemini_model"] if "gemini_model" in data else settings.gemini_model
        cur_model = normalize_gemini_model(raw_model)
        if not self.txt_gemini_key.hasFocus():
            with _blocked_signals(self.txt_gemini_key):
                self.txt_gemini_key.setText(cur_key)
        if not self.cmb_gemini_model.hasFocus():
            self._ensure_gemini_model_selected(cur_model)
        with _blocked_signals(self.chk_gemini_fallback):
            self.chk_gemini_fallback.setChecked(bool(data.get("gemini_auto_fallback", True)))
        with _blocked_signals(self.chk_sync_likes_tidal):
            self.chk_sync_likes_tidal.setChecked(bool(data.get("sync_likes_to_tidal", False)))
        self.refresh_stats(data)

        self.sync_quality(str(data.get("audio_quality", self._ui.active_quality())).strip().upper())
        with _blocked_signals(self.chk_reload_qual):
            self.chk_reload_qual.setChecked(self._ui.reload_on_quality())

        self._populate_devices(str(data.get("audio_device", self._ui.active_audio_device())))
        is_excl = bool(data.get("wasapi_exclusive", self._ui.wasapi_exclusive()))
        with _blocked_signals(self.chk_wasapi):
            self.chk_wasapi.setChecked(is_excl)
        self.sync_replaygain(
            str(data.get("replaygain_mode", self._ui.active_replaygain_mode())),
            is_excl,
        )
        raw_fade = data.get("transition_fade_ms", self._ui.active_transition_fade_ms())
        self.sync_transition_fade(int(raw_fade) if not isinstance(raw_fade, bool) else 0)
        _select_combo(self.cmb_rate, str(data.get("voice_rate", "+4%")))

        _sync_slider(self.sld_dj_vol, self.lbl_dj_vol_val, int(round(float(self._ui.dj_volume() or 0.0))))
        _sync_slider(self.sld_duck, self.lbl_duck_val, int(round(float(data.get("duck_volume", 20)))))
        _sync_slider(self.sld_blocks, self.lbl_blk_val, int(data.get("tracks_per_block", 5)), "{val}")

        gains = data.get("eq_gains")
        if "eq_enabled" in data and isinstance(gains, (list, tuple)) and len(gains) == 10:
            self.eq_widget.sync_state(list(gains), bool(data.get("eq_enabled")))

        self.sync_language(data["language"] if isinstance(data.get("language"), str) else get_language())
        with _blocked_signals(self.chk_close_to_tray):
            self.chk_close_to_tray.setChecked(bool(data.get("close_to_tray", self._ui.close_to_tray())))
        with _blocked_signals(self.chk_visualizer_live_fft):
            self.chk_visualizer_live_fft.setChecked(bool(data.get("visualizer_live_fft", self._ui.visualizer_live_fft())))
        with _blocked_signals(self.chk_visualizer_gpu_shader):
            self.chk_visualizer_gpu_shader.setChecked(bool(data.get("visualizer_gpu_shader", self._ui.visualizer_gpu_shader())))
        self._sync_bg_controls()

        if "custom_voices" in data:
            self._custom_voices = sanitize_custom_voices(data.get("custom_voices"))
        self._populate_voice_combo(str(data.get("voice_name", self._ui._active_voice or DEFAULT_VOICE_ID)))
        _select_combo(
            self.cmb_dj_persona,
            str(data.get("dj_persona", DEFAULT_DJ_PERSONA)),
            fallback_index=0,
        )
        _select_combo(
            self.cmb_dj_speech_freq,
            str(data.get("dj_speech_frequency", DEFAULT_DJ_SPEECH_FREQUENCY)),
            fallback_index=0,
        )

        with _blocked_signals(self.chk_discord_rpc):
            self.chk_discord_rpc.setChecked(bool(data.get("discord_rpc_enabled", False)))
        with _blocked_signals(self.chk_scrobble_lb):
            self.chk_scrobble_lb.setChecked(bool(data.get("scrobble_listenbrainz_enabled", False)))
        with _blocked_signals(self.chk_scrobble_lfm):
            self.chk_scrobble_lfm.setChecked(bool(data.get("scrobble_lastfm_enabled", False)))

        int_fields = (
            (self.txt_discord_client_id, "discord_client_id", settings.discord_client_id),
            (self.txt_lb_token, "listenbrainz_token", settings.listenbrainz_token),
            (self.txt_lfm_api_key, "lastfm_api_key", settings.lastfm_api_key),
            (self.txt_lfm_api_secret, "lastfm_api_secret", settings.lastfm_api_secret),
            (self.txt_lfm_session_key, "lastfm_session_key", settings.lastfm_session_key),
        )
        for widget, key, fallback in int_fields:
            if not widget.hasFocus():
                with _blocked_signals(widget):
                    widget.setText(str(data.get(key, fallback) or ""))

    def refresh_stats(self, snap: Optional[dict[str, Any]] = None) -> None:
        data = self._resolve_snapshot(snap)
        st = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        raw_top = st.get("top_artists", [])
        top_names = [
            str(item[0]) if isinstance(item, (list, tuple)) and item else str(item)
            for item in (raw_top[:5] if isinstance(raw_top, list) else [])
        ]
        body = tr(
            "settings.stats_body",
            connection=data.get("connection_status", tr("settings.stats_connecting")),
            level=st.get("level", 1),
            xp=st.get("xp", 0),
            time_slot=localize_time_slot(str(st.get("time_slot", "-"))),
            sets=st.get("sets_started", 0),
            completed=st.get("completed_count", 0),
            cooldown=st.get("excluded_tracks_count", 0),
            likes=st.get("likes_count", 0),
            dislikes=st.get("dislikes_count", 0),
            affinities=st.get("affinity_count", 0),
            top=(", ".join(top_names) or tr("settings.stats_learning"))[:60],
        )
        eff_model = str(data.get("gemini_effective_model") or "").strip()
        if eff_model:
            body = f"{tr('settings.stats_model_line', model=eff_model)}\n{body}"
        self.stats_label.setText(body)

    # ------------------------------------------------------------------
    # Sub-apartado 1: Cuenta y credenciales
    # ------------------------------------------------------------------

    @staticmethod
    def _is_auto_label(text: str) -> bool:
        clean = (text or "").strip()
        return normalize_gemini_model(clean) == "auto" or clean.lower() == tr("settings.gemini_model_auto").lower()

    def _selected_gemini_model_value(self) -> str:
        data = self.cmb_gemini_model.currentData()
        if data is not None and str(data).strip():
            return normalize_gemini_model(str(data))
        return normalize_gemini_model(self.cmb_gemini_model.currentText())

    def _resolve_api_key(self) -> Optional[str]:
        api_key = self.txt_gemini_key.text().strip() or settings.gemini_api_key
        if not api_key or api_key == "your_gemini_api_key_here":
            self.lbl_creds_status.setText(tr("settings.gemini_models_no_key"))
            return None
        return api_key

    def _populate_gemini_models(
        self,
        models: list[str],
        *,
        select_model: Optional[str] = None,
        include_recommended: bool = True,
    ) -> None:
        raw_target = select_model if select_model is not None else self._selected_gemini_model_value()
        target = normalize_gemini_model(raw_target)
        is_auto = target == "auto" or self._is_auto_label(raw_target)
        if is_auto:
            target = "auto"

        ordered: list[str] = []
        seen: set[str] = {"auto"}
        base_models = list(models)
        if include_recommended or not base_models:
            base_models = base_models + list(RECOMMENDED_GEMINI_MODELS)
        for cand in ([] if is_auto else [target]) + base_models:
            clean = normalize_gemini_model(cand)
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                ordered.append(clean)
        with _blocked_signals(self.cmb_gemini_model):
            self.cmb_gemini_model.clear()
            self.cmb_gemini_model.addItem(tr("settings.gemini_model_auto"), "auto")
            for m in ordered:
                self.cmb_gemini_model.addItem(m, m)
            if is_auto:
                self.cmb_gemini_model.setCurrentIndex(0)
            else:
                idx = self.cmb_gemini_model.findData(target)
                if idx < 0:
                    idx = self.cmb_gemini_model.findText(target, Qt.MatchFlag.MatchFixedString)
                if idx >= 0:
                    self.cmb_gemini_model.setCurrentIndex(idx)
                else:
                    self.cmb_gemini_model.addItem(target, target)
                    self.cmb_gemini_model.setCurrentIndex(self.cmb_gemini_model.count() - 1)

    def _ensure_gemini_model_selected(self, model_name: str) -> None:
        clean = normalize_gemini_model(model_name)
        with _blocked_signals(self.cmb_gemini_model):
            if clean == "auto" or self._is_auto_label(model_name):
                idx = self.cmb_gemini_model.findData("auto")
                if idx < 0:
                    self.cmb_gemini_model.insertItem(0, tr("settings.gemini_model_auto"), "auto")
                    idx = 0
                self.cmb_gemini_model.setCurrentIndex(idx)
                return
            idx = self.cmb_gemini_model.findData(clean)
            if idx < 0:
                idx = self.cmb_gemini_model.findText(clean, Qt.MatchFlag.MatchFixedString)
            if idx < 0:
                insert_pos = 1 if self.cmb_gemini_model.findData("auto") == 0 else 0
                self.cmb_gemini_model.insertItem(insert_pos, clean, clean)
                idx = insert_pos
            self.cmb_gemini_model.setCurrentIndex(idx)

    def _on_gemini_fallback_toggled(self, enabled: bool) -> None:
        if self._ui.cb.on_gemini_auto_fallback_change is not None:
            self._ui.cb.on_gemini_auto_fallback_change(bool(enabled))

    def _on_sync_likes_toggled(self, enabled: bool) -> None:
        if self._ui.cb.on_sync_likes_change is not None:
            self._ui.cb.on_sync_likes_change(bool(enabled))

    def _on_discord_rpc_toggled(self, enabled: bool) -> None:
        if self._ui.cb.on_discord_rpc_toggle is not None:
            self._ui.cb.on_discord_rpc_toggle(bool(enabled))

    def _on_scrobble_lb_toggled(self, enabled: bool) -> None:
        if self._ui.cb.on_scrobble_listenbrainz_toggle is not None:
            self._ui.cb.on_scrobble_listenbrainz_toggle(bool(enabled))

    def _on_scrobble_lfm_toggled(self, enabled: bool) -> None:
        if self._ui.cb.on_scrobble_lastfm_toggle is not None:
            self._ui.cb.on_scrobble_lastfm_toggle(bool(enabled))

    def _save_integration_credentials(self) -> None:
        mapping = (
            ("DISCORD_CLIENT_ID", self.txt_discord_client_id.text().strip()),
            ("LISTENBRAINZ_TOKEN", self.txt_lb_token.text().strip()),
            ("LASTFM_API_KEY", self.txt_lfm_api_key.text().strip()),
            ("LASTFM_API_SECRET", self.txt_lfm_api_secret.text().strip()),
            ("LASTFM_SESSION_KEY", self.txt_lfm_session_key.text().strip()),
        )
        for env_key, env_val in mapping:
            save_env_setting(env_key, env_val)
        refresh_settings()
        self.lbl_int_creds_status.setText(tr("settings.int_creds_saved"))
        if self._ui.cb.on_integrations_creds_saved is not None:
            self._ui.cb.on_integrations_creds_saved({k: "set" if v else "" for k, v in mapping})

    def load_gemini_models_async(self) -> None:
        if self._closed:
            return
        api_key = self._resolve_api_key()
        if not api_key:
            return
        self.btn_refresh_gemini_models.setEnabled(False)
        self.lbl_creds_status.setText(tr("settings.gemini_models_loading"))

        def _worker() -> None:
            try:
                found = fetch_gemini_models(api_key)
                if not self._closed:
                    self._sig_gemini_models.emit(found, "")
            except Exception as exc:
                logger.debug("Error consultando catálogo de modelos Gemini: %s", exc)
                if not self._closed:
                    self._sig_gemini_models.emit([], str(exc))

        self._submit_bg(_worker)

    def _on_gemini_models_ready(self, models: object, error: str) -> None:
        if self._closed:
            return
        self.btn_refresh_gemini_models.setEnabled(True)
        if error:
            self.lbl_creds_status.setText(tr("settings.gemini_models_error", error=error))
            return
        found = [str(m).strip() for m in models if str(m).strip()] if isinstance(models, list) else []
        if not found:
            self.lbl_creds_status.setText(tr("settings.gemini_models_empty"))
            return
        self._discovered_gemini_models = list(found)
        self._populate_gemini_models(found, select_model=self._selected_gemini_model_value(), include_recommended=False)
        if self._ui.cb.on_gemini_models_discovered is not None:
            try:
                self._ui.cb.on_gemini_models_discovered(list(found))
            except Exception as exc:
                logger.warning("Error aplicando modelos Gemini descubiertos en backend: %s", exc)
        self.lbl_creds_status.setText(tr("settings.gemini_models_loaded", count=len(found)))

    def test_gemini_model_async(self) -> None:
        if self._closed:
            return
        api_key = self._resolve_api_key()
        if not api_key:
            return
        model_spec = self._selected_gemini_model_value()
        available = list(self._discovered_gemini_models)
        auto_fb = bool(self.chk_gemini_fallback.isChecked())
        self.btn_test_gemini_model.setEnabled(False)
        self.lbl_creds_status.setText(tr("settings.gemini_test_running"))

        def _worker() -> None:
            res = test_gemini_model(api_key, model_spec, available_models=available or None, auto_fallback=auto_fb)
            if not self._closed:
                self._sig_gemini_test.emit(res)

        self._submit_bg(_worker)

    def _on_gemini_test_ready(self, payload: object) -> None:
        if self._closed or not isinstance(payload, dict):
            return
        self.btn_test_gemini_model.setEnabled(True)
        status = str(payload.get("status", "error"))
        model = str(payload.get("model", "") or self._selected_gemini_model_value())
        if payload.get("ok"):
            key = "settings.gemini_test_ok_fallback" if payload.get("fallback_used") else "settings.gemini_test_ok"
            self.lbl_creds_status.setText(tr(key, model=model))
        elif status == "quota":
            self.lbl_creds_status.setText(tr("settings.gemini_test_quota", model=model))
        elif status == "not_found":
            self.lbl_creds_status.setText(tr("settings.gemini_test_not_found", model=model))
        else:
            self.lbl_creds_status.setText(tr("settings.gemini_test_error", model=model, error=str(payload.get("detail", ""))[:80]))

    def _toggle_api_key_visibility(self) -> None:
        is_hidden = self.txt_gemini_key.echoMode() == QLineEdit.EchoMode.Password
        self.txt_gemini_key.setEchoMode(QLineEdit.EchoMode.Normal if is_hidden else QLineEdit.EchoMode.Password)
        self.btn_toggle_key.setText(tr("settings.key_hide") if is_hidden else tr("settings.key_show"))

    def _save_credentials(self) -> None:
        api_key = self.txt_gemini_key.text().strip()
        model = self._selected_gemini_model_value()
        self._ensure_gemini_model_selected(model)
        save_env_setting("GEMINI_API_KEY", api_key)
        save_env_setting("GEMINI_MODEL", model)
        refresh_settings()
        if self._ui.cb.on_credentials_saved is not None:
            try:
                self._ui.cb.on_credentials_saved(api_key, model)
            except Exception as exc:
                logger.warning("Credenciales guardadas pero callback on_credentials_saved falló: %s", exc)
                self.lbl_creds_status.setText(tr("settings.creds_saved_warn", error=exc))
                return
        self.refresh_stats()
        self.lbl_creds_status.setText(tr("settings.creds_saved"))

    def _on_tidal_reconnect(self) -> None:
        if self._ui.cb.on_tidal_reconnect is not None:
            self.lbl_tidal_status.setText(tr("settings.tidal_reconnecting"))
            self._ui.cb.on_tidal_reconnect()

    def _on_tidal_logout(self) -> None:
        if self._ui.cb.on_tidal_logout is not None:
            self._ui.cb.on_tidal_logout()
            self.lbl_tidal_status.setText(tr("settings.tidal_logged_out"))

    # ------------------------------------------------------------------
    # Sub-apartado 2: Sonido y EQ
    # ------------------------------------------------------------------

    def _populate_quality_combo(self, active_qid: str) -> None:
        with _blocked_signals(self.cmb_quality):
            self.cmb_quality.clear()
            for qid, _short, _lbl in AUDIO_QUALITY_OPTIONS:
                _, loc_lbl = localize_quality_option(qid)
                self.cmb_quality.addItem(loc_lbl, qid)
        _select_combo(self.cmb_quality, active_qid)

    def _populate_replaygain_combo(self, active_mode: str) -> None:
        norm = (active_mode or "off").strip().lower()
        with _blocked_signals(self.cmb_replaygain):
            self.cmb_replaygain.clear()
            for mode in VALID_REPLAYGAIN_MODES:
                self.cmb_replaygain.addItem(tr(f"settings.replaygain_{mode}"), mode)
        _select_combo(self.cmb_replaygain, norm, fallback_index=0)

    def _populate_transition_fade_combo(self, active_ms: int) -> None:
        with _blocked_signals(self.cmb_transition_fade):
            self.cmb_transition_fade.clear()
            for ms in VALID_TRANSITION_FADE_MS:
                label = tr("settings.transition_fade_off") if ms == 0 else tr("settings.transition_fade_ms", ms=ms)
                self.cmb_transition_fade.addItem(label, ms)
        _select_combo(self.cmb_transition_fade, int(active_ms), fallback_index=0)

    def _update_replaygain_bypass_label(self, exclusive: bool) -> None:
        if exclusive:
            self.lbl_replaygain_status.setText(tr("settings.replaygain_exclusive_active"))
            self.lbl_replaygain_status.setVisible(True)
        else:
            self.lbl_replaygain_status.setText("")
            self.lbl_replaygain_status.setVisible(False)

    def _on_replaygain_combo_changed(self, _idx: int) -> None:
        data = self.cmb_replaygain.currentData()
        if data is not None:
            self._ui._select_replaygain_live(str(data))

    def _on_transition_fade_combo_changed(self, _idx: int) -> None:
        data = self.cmb_transition_fade.currentData()
        if data is not None:
            self._ui._select_transition_fade_live(int(data))

    def sync_replaygain(self, mode: str, exclusive: bool) -> None:
        _select_combo(self.cmb_replaygain, (mode or "off").strip().lower(), fallback_index=0)
        self._update_replaygain_bypass_label(bool(exclusive))

    def sync_transition_fade(self, fade_ms: int) -> None:
        _select_combo(self.cmb_transition_fade, int(fade_ms), fallback_index=0)

    def _populate_devices(self, active_id: str) -> None:
        devices = self._ui.get_audio_devices()
        with _blocked_signals(self.cmb_device):
            self.cmb_device.clear()
            for did, desc in devices:
                label = tr("bar.wasapi_auto") if did == "auto" else desc
                self.cmb_device.addItem(label, did)
        _select_combo(self.cmb_device, active_id, fallback_index=0)

    def _refresh_devices(self) -> None:
        self._populate_devices(self._ui.active_audio_device())

    def _on_quality_combo_changed(self, _idx: int) -> None:
        data = self.cmb_quality.currentData()
        if data:
            self._ui._select_quality_live(str(data))

    def _on_device_combo_changed(self, _idx: int) -> None:
        data = self.cmb_device.currentData()
        if data:
            self._ui._select_audio_device_live(str(data))

    def _on_dj_vol_slider(self, value: int) -> None:
        self.lbl_dj_vol_val.setText(f"{value}%")
        self._ui._set_dj_vol_from_cfg(float(value))

    def _on_duck_slider(self, value: int) -> None:
        self.lbl_duck_val.setText(f"{value}%")
        self._ui.cb.on_duck_volume_change(float(value))

    def _on_blocks_slider(self, value: int) -> None:
        self.lbl_blk_val.setText(str(value))
        self._ui.cb.on_tracks_per_block_change(int(value))

    def sync_quality(self, quality_id: str) -> None:
        _select_combo(self.cmb_quality, quality_id)

    def sync_audio_output(self, device_id: str, exclusive: bool) -> None:
        _select_combo(self.cmb_device, device_id)
        with _blocked_signals(self.chk_wasapi):
            self.chk_wasapi.setChecked(bool(exclusive))
        self._update_replaygain_bypass_label(bool(exclusive))

    def sync_dj_volume(self, value: float) -> None:
        _sync_slider(self.sld_dj_vol, self.lbl_dj_vol_val, int(round(max(0.0, min(100.0, float(value))))))

    # ------------------------------------------------------------------
    # Sub-apartado 3: Apariencia
    # ------------------------------------------------------------------

    def rebuild_skins_grid(self) -> None:
        _rebuild_skins_grid_impl(self)

    def _retranslate_skin_descriptions(self) -> None:
        skins_by_id = {skin.skin_id: skin for skin in self._ui.skins.list_skins()}
        for sid, lbl in self.skin_desc_labels.items():
            skin = skins_by_id.get(sid)
            if skin is not None:
                lbl.setText(_skin_description_text(skin))

    def _sync_bg_controls(self) -> None:
        custom = self._ui.skins.custom_bg_image
        active = self._ui.skins.active_skin
        if custom:
            self.lbl_bg_path.setText(custom)
        elif active.bg_image:
            self.lbl_bg_path.setText(tr("settings.bg_from_skin", path=active.bg_image))
        else:
            self.lbl_bg_path.setText(tr("settings.bg_none"))

        pct = int(round(max(0.0, min(1.0, float(active.bg_image_opacity))) * 100))
        _sync_slider(self.sld_bg_opacity, self.lbl_bg_opacity, pct)

    def _on_bg_opacity_slider(self, value: int) -> None:
        self.lbl_bg_opacity.setText(f"{value}%")
        self._ui._set_bg_opacity_live(value / 100.0)

    def _on_reset_bg_opacity(self) -> None:
        self._ui._set_bg_opacity_live(None)
        self._sync_bg_controls()

    def _open_skins_folder(self) -> None:
        skins_dir = self._ui.skins.skins_dir
        skins_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(skins_dir)))

    # ------------------------------------------------------------------
    # Sub-apartado 4: Gestión de caché (background)
    # ------------------------------------------------------------------

    def set_cache_base_dir(self, base_dir: Optional[Path]) -> None:
        self._cache_base_dir = Path(base_dir) if base_dir else None

    def _read_runtime_cache_stats(self) -> dict[str, Any]:
        if self._ui.cb.on_get_runtime_cache_stats is not None:
            try:
                res = self._ui.cb.on_get_runtime_cache_stats()
                if isinstance(res, dict):
                    return res
            except Exception as exc:
                logger.debug("Error leyendo estadísticas de caché en runtime: %s", exc)
        return {}

    def _render_cache_labels(self) -> None:
        rt = self._last_runtime_cache_stats
        mem_tracks = int(rt.get("tracks_memory_count", 0) or 0)
        for key in CACHE_KEYS:
            st = self._last_cache_stats.get(key)
            if isinstance(st, CacheStats):
                if key == "tracks" and mem_tracks > 0:
                    self.lbl_cache_stats[key].setText(
                        tr("settings.cache_tracks_mem_disk", mem=mem_tracks, size=format_size(st.size_bytes))
                    )
                else:
                    self.lbl_cache_stats[key].setText(
                        tr("settings.cache_stat_fmt", items=st.items, size=format_size(st.size_bytes))
                    )
            else:
                self.lbl_cache_stats[key].setText(tr("settings.cache_calculating"))

        preload = rt.get("preload") if isinstance(rt.get("preload"), dict) else {}
        p_state = str(preload.get("state", "idle"))
        p_bytes = int(preload.get("size_bytes", 0) or 0)
        p_title = str(preload.get("title", "") or "").strip()
        if p_state == "loading":
            self.lbl_preload_stat.setText(tr("settings.cache_preload_loading"))
        elif p_bytes > 0 and p_title:
            self.lbl_preload_stat.setText(tr("settings.cache_preload_ready", size=format_size(p_bytes), title=p_title[:36]))
        elif p_bytes > 0:
            self.lbl_preload_stat.setText(format_size(p_bytes))
        else:
            self.lbl_preload_stat.setText("0 B")

    def clear_preload_ram(self) -> None:
        prev = self._read_runtime_cache_stats().get("preload", {})
        prev_bytes = int(prev.get("size_bytes", 0) or 0) if isinstance(prev, dict) else 0
        if self._ui.cb.on_clear_runtime_caches is not None:
            try:
                self._ui.cb.on_clear_runtime_caches("preload")
            except Exception as exc:
                logger.warning("Error limpiando caché de precarga en runtime: %s", exc)
        self._last_runtime_cache_stats = self._read_runtime_cache_stats()
        self._render_cache_labels()
        self.lbl_cache_feedback.setText(tr("settings.cache_preload_freed", size=format_size(prev_bytes)))

    def refresh_cache_stats(self) -> None:
        if self._closed:
            return
        for key in CACHE_KEYS:
            self.lbl_cache_stats[key].setText(tr("settings.cache_calculating"))
        self._last_runtime_cache_stats = self._read_runtime_cache_stats()
        base_dir = self._cache_base_dir

        def _worker() -> None:
            targets = default_targets(base_dir)
            result = {k: compute_stats(t) for k, t in targets.items()}
            if not self._closed:
                self._sig_cache_stats.emit(result)

        self._submit_bg(_worker)

    def _on_cache_stats_ready(self, stats_map: object) -> None:
        if self._closed or not isinstance(stats_map, dict):
            return
        for key in CACHE_KEYS:
            st = stats_map.get(key)
            if isinstance(st, CacheStats):
                self._last_cache_stats[key] = st
        self._last_runtime_cache_stats = self._read_runtime_cache_stats()
        self._render_cache_labels()

    def clear_cache_async(self, key: str) -> None:
        if self._closed:
            return
        base_dir = self._cache_base_dir
        self.lbl_cache_feedback.setText(tr("settings.cache_clearing"))

        def _worker() -> None:
            targets = default_targets(base_dir)
            keys_to_clear = list(CACHE_KEYS) if key == "all" else ([key] if key in targets else [])
            total_items, total_bytes = 0, 0
            for k in keys_to_clear:
                res = clear_target(targets[k])
                total_items += res.items
                total_bytes += res.size_bytes
            updated = {k: compute_stats(t) for k, t in targets.items()}
            if not self._closed:
                self._sig_cache_cleared.emit(key, (CacheStats(items=total_items, size_bytes=total_bytes), updated))

        self._submit_bg(_worker)

    def _on_cache_cleared_ready(self, key: str, payload: object) -> None:
        if self._closed or not isinstance(payload, tuple) or len(payload) != 2:
            return
        freed, updated = payload
        if self._ui.cb.on_clear_runtime_caches is not None:
            try:
                self._ui.cb.on_clear_runtime_caches(key)
            except Exception as exc:
                logger.warning("Error limpiando caché en runtime (%s): %s", key, exc)
        if isinstance(updated, dict):
            self._on_cache_stats_ready(updated)
        if isinstance(freed, CacheStats):
            self.lbl_cache_feedback.setText(tr("settings.cache_freed", items=freed.items, size=format_size(freed.size_bytes)))

    # ------------------------------------------------------------------
    # Sub-apartado 5: Voces TTS
    # ------------------------------------------------------------------

    def custom_voices(self) -> list[dict[str, str]]:
        return [dict(v) for v in self._custom_voices]

    def _current_voice_id(self) -> str:
        return str(self.cmb_voice.currentData() or "")

    def _populate_voice_combo(self, active_voice_id: str) -> None:
        catalog = build_voice_catalog(self._custom_voices)
        with _blocked_signals(self.cmb_voice):
            self.cmb_voice.clear()
            for vid, _short, desc in catalog:
                self.cmb_voice.addItem(desc, vid)
        _select_combo(self.cmb_voice, active_voice_id, fallback_index=0)
        self._update_remove_voice_button()

    def _update_remove_voice_button(self) -> None:
        vid = self._current_voice_id()
        is_custom = bool(vid) and vid.lower() not in _BUILTIN_VOICE_IDS
        self.btn_remove_voice.setEnabled(is_custom and self.cmb_voice.count() > 1)

    def _on_voice_combo_changed(self, _idx: int) -> None:
        vid = self._current_voice_id()
        self._update_remove_voice_button()
        if vid:
            self._ui._select_voice_live(vid)

    def sync_voice(self, voice_id: str) -> None:
        _select_combo(self.cmb_voice, voice_id)
        self._update_remove_voice_button()

    def _persist_custom_voices(self, select_voice_id: Optional[str] = None) -> None:
        self._custom_voices = sanitize_custom_voices(self._custom_voices)
        target_vid = select_voice_id or self._current_voice_id() or DEFAULT_VOICE_ID
        self._populate_voice_combo(target_vid)
        if self._ui.cb.on_custom_voices_change is not None:
            self._ui.cb.on_custom_voices_change(self.custom_voices())
        if select_voice_id:
            self._ui._select_voice_live(select_voice_id)

    def add_custom_voice(self, voice_id: str, label: str = "") -> bool:
        vid = (voice_id or "").strip()
        if not is_valid_voice_id(vid):
            self.lbl_voice_status.setText(tr("settings.voices_invalid_id"))
            return False
        if vid.lower() in _BUILTIN_VOICE_IDS:
            self.sync_voice(vid)
            self._ui._select_voice_live(vid)
            self.lbl_voice_status.setText(tr("settings.voices_builtin_exists", vid=vid))
            return True
        if any(v["id"].lower() == vid.lower() for v in self._custom_voices):
            self.lbl_voice_status.setText(tr("settings.voices_duplicate", vid=vid))
            return False
        self._custom_voices.append({"id": vid, "label": label.strip()})
        self._persist_custom_voices(select_voice_id=vid)
        self.lbl_voice_status.setText(tr("settings.voices_added", vid=vid))
        return True

    def _add_manual_voice(self) -> None:
        if self.add_custom_voice(self.txt_manual_voice_id.text().strip(), self.txt_manual_voice_label.text().strip()):
            self.txt_manual_voice_id.clear()
            self.txt_manual_voice_label.clear()

    def _remove_selected_custom_voice(self) -> None:
        if self.cmb_voice.count() <= 1:
            self.lbl_voice_status.setText(tr("settings.voices_keep_one"))
            return
        vid = self._current_voice_id()
        if not vid or vid.lower() in _BUILTIN_VOICE_IDS:
            self.lbl_voice_status.setText(tr("settings.voices_cannot_remove_builtin"))
            return
        self._custom_voices = [v for v in self._custom_voices if v["id"].lower() != vid.lower()]
        self._persist_custom_voices(select_voice_id=DEFAULT_VOICE_ID)
        self.lbl_voice_status.setText(tr("settings.voices_removed", vid=vid))

    def load_edge_voices_async(self) -> None:
        if self._closed:
            return
        self.btn_load_edge_voices.setEnabled(False)
        needle = self.txt_voice_filter.text().strip()
        self.lbl_edge_status.setText(
            tr("settings.voices_catalog_loading_filter", needle=needle) if needle else tr("settings.voices_catalog_loading")
        )

        def _worker() -> None:
            try:
                voices = fetch_edge_voices("")
                if not self._closed:
                    self._sig_edge_voices.emit(voices, "")
            except Exception as exc:
                logger.debug("Error consultando catálogo de voces Edge TTS: %s", exc)
                if not self._closed:
                    self._sig_edge_voices.emit([], str(exc))

        self._submit_bg(_worker)

    def _on_edge_voices_ready(self, voices: object, error: str) -> None:
        if self._closed:
            return
        self.btn_load_edge_voices.setEnabled(True)
        if error:
            self.lbl_edge_status.setText(tr("settings.voices_catalog_error", error=error))
            return
        self._edge_catalog = list(voices) if isinstance(voices, list) else []
        self._filter_edge_voices_list()

    def _filter_edge_voices_list(self) -> None:
        needle = self.txt_voice_filter.text().strip().lower()
        self.lst_edge_voices.clear()
        shown = 0
        for item in self._edge_catalog:
            haystack = f"{item.get('ShortName', '')} {item.get('Locale', '')} {item.get('Gender', '')} {item.get('FriendlyName', '')}".lower()
            if needle and needle not in haystack:
                continue
            short = item.get("ShortName", "")
            li = QListWidgetItem(f"{short}  [{item.get('Locale', '')} · {item.get('Gender', '')}]")
            li.setData(Qt.ItemDataRole.UserRole, short)
            self.lst_edge_voices.addItem(li)
            shown += 1
        if self._edge_catalog:
            self.lbl_edge_status.setText(tr("settings.voices_catalog_count", shown=shown, total=len(self._edge_catalog)))

    def _add_selected_edge_voice(self) -> None:
        item = self.lst_edge_voices.currentItem()
        if item is None:
            self.lbl_voice_status.setText(tr("settings.voices_select_first"))
            return
        short = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
        if short:
            self.add_custom_voice(short)

    # ------------------------------------------------------------------
    # Persona, frecuencia del DJ y panel de Memoria / Cooldowns
    # ------------------------------------------------------------------

    def _retranslate_persona_and_memory_combos(self) -> None:
        cur_p = str(self.cmb_dj_persona.currentData() or DEFAULT_DJ_PERSONA)
        with _blocked_signals(self.cmb_dj_persona):
            self.cmb_dj_persona.clear()
            for p_id in VALID_DJ_PERSONAS:
                self.cmb_dj_persona.addItem(tr(f"settings.persona_{p_id}"), p_id)
        _select_combo(self.cmb_dj_persona, cur_p, fallback_index=0)

        cur_f = str(self.cmb_dj_speech_freq.currentData() or DEFAULT_DJ_SPEECH_FREQUENCY)
        with _blocked_signals(self.cmb_dj_speech_freq):
            self.cmb_dj_speech_freq.clear()
            for f_id in DJ_SPEECH_FREQUENCIES:
                self.cmb_dj_speech_freq.addItem(tr(f"settings.freq_{f_id}"), f_id)
        _select_combo(self.cmb_dj_speech_freq, cur_f, fallback_index=0)

        cur_slot = str(self.cmb_mem_slot.currentData() or TIME_SLOTS[0])
        with _blocked_signals(self.cmb_mem_slot):
            self.cmb_mem_slot.clear()
            for slot in TIME_SLOTS:
                self.cmb_mem_slot.addItem(localize_time_slot(slot), slot)
        _select_combo(self.cmb_mem_slot, cur_slot, fallback_index=0)

    def _on_dj_persona_changed(self, _idx: int) -> None:
        persona = str(self.cmb_dj_persona.currentData() or DEFAULT_DJ_PERSONA)
        if self._ui.cb.on_dj_persona_change is not None:
            self._ui.cb.on_dj_persona_change(persona)

    def _on_dj_speech_freq_changed(self, _idx: int) -> None:
        freq = str(self.cmb_dj_speech_freq.currentData() or DEFAULT_DJ_SPEECH_FREQUENCY)
        if self._ui.cb.on_dj_speech_frequency_change is not None:
            self._ui.cb.on_dj_speech_frequency_change(freq)

    def refresh_memory_panel(self) -> None:
        slot = str(self.cmb_mem_slot.currentData() or "")
        cb = self._ui.cb.on_get_memory_inspector
        payload: dict[str, Any] = {}
        if cb is not None:
            try:
                raw = cb(slot or None)
                if isinstance(raw, dict):
                    payload = raw
            except Exception as exc:
                logger.debug("Inspector de memoria no disponible: %s", exc)

        summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        top_artists = [str(a[0]) if isinstance(a, (list, tuple)) else str(a) for a in summary.get("top_artists", [])[:5]]
        top_vibes = [str(v[0]) if isinstance(v, (list, tuple)) else str(v) for v in summary.get("top_vibes", [])[:5]]
        top_pillars = [
            localize_pillar(str(p[0]) if isinstance(p, (list, tuple)) else str(p))
            for p in summary.get("top_pillars", [])[:5]
        ]

        if top_artists or top_vibes or top_pillars:
            self.lbl_mem_summary.setText(
                tr(
                    "settings.memory_summary_body",
                    slot=localize_time_slot(str(summary.get("slot") or slot or "manana")),
                    artists=", ".join(top_artists) or "-",
                    vibes=", ".join(top_vibes) or "-",
                    pillars=", ".join(top_pillars) or "-",
                )
            )
        else:
            self.lbl_mem_summary.setText(tr("settings.memory_empty"))

        cooldowns = payload.get("cooldowns") if isinstance(payload.get("cooldowns"), dict) else {}
        tracks = cooldowns.get("tracks") if isinstance(cooldowns.get("tracks"), list) else []
        artists = cooldowns.get("artists") if isinstance(cooldowns.get("artists"), list) else []

        self.lst_mem_cooldowns.clear()
        for item in tracks:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("track_id") or "").strip()
            if not tid:
                continue
            hours = max(0, int(round(float(item.get("remaining_seconds", 0)) / 3600.0)))
            label = tr(
                "settings.memory_cooldown_track",
                reason=localize_cooldown_reason(str(item.get("reason") or "played")),
                hours=hours,
                artist=str(item.get("artist") or "?"),
                title=str(item.get("title") or "?"),
            )
            li = QListWidgetItem(label)
            li.setData(Qt.ItemDataRole.UserRole, ("track", tid, label))
            self.lst_mem_cooldowns.addItem(li)

        for item in artists:
            if not isinstance(item, dict):
                continue
            art = str(item.get("artist") or "").strip()
            if not art:
                continue
            hours = max(0, int(round(float(item.get("remaining_seconds", 0)) / 3600.0)))
            label = tr(
                "settings.memory_cooldown_artist",
                reason=localize_cooldown_reason(str(item.get("reason") or "recent_48h")),
                hours=hours,
                artist=art,
            )
            li = QListWidgetItem(label)
            li.setData(Qt.ItemDataRole.UserRole, ("artist", art, label))
            self.lst_mem_cooldowns.addItem(li)

        if self.lst_mem_cooldowns.count() == 0:
            self._mem_cooldown_status_state = ("settings.memory_cooldowns_empty", {})
            self.lbl_mem_cooldown_status.setText(tr("settings.memory_cooldowns_empty"))
        else:
            self._mem_cooldown_status_state = None
            self.lbl_mem_cooldown_status.setText("")

    def _unblock_selected_cooldown(self) -> None:
        item = self.lst_mem_cooldowns.currentItem()
        if item is None:
            self._mem_cooldown_status_state = ("settings.memory_select_first", {})
            self.lbl_mem_cooldown_status.setText(tr("settings.memory_select_first"))
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 3:
            return
        kind, key, label = data[0], str(data[1]), str(data[2])
        count = 0
        if kind == "track" and self._ui.cb.on_unblock_track is not None:
            count = int(self._ui.cb.on_unblock_track(key) or 0)
        elif kind == "artist" and self._ui.cb.on_unblock_artist is not None:
            count = int(self._ui.cb.on_unblock_artist(key) or 0)
        self.refresh_memory_panel()
        self._mem_cooldown_status_state = ("settings.memory_unblocked", {"count": count, "label": label})
        self.lbl_mem_cooldown_status.setText(tr("settings.memory_unblocked", count=count, label=label))

    def _open_export_memory_dialog(self) -> None:
        dlg = QFileDialog(self, tr("settings.memory_export"), "dj_memory_backup.json", "JSON (*.json)")
        dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dlg.setFileMode(QFileDialog.FileMode.AnyFile)
        dlg.setDefaultSuffix("json")
        dlg.fileSelected.connect(self._on_export_memory_selected)
        self._mem_file_dialog = dlg
        dlg.open()

    def _on_export_memory_selected(self, path: str) -> None:
        if not path or self._ui.cb.on_export_memory_json is None:
            return
        try:
            out_path = self._ui.cb.on_export_memory_json(path)
            self.lbl_mem_io_status.setText(tr("settings.memory_export_ok", path=out_path))
        except Exception as exc:
            self.lbl_mem_io_status.setText(tr("settings.memory_io_error", error=exc))

    def _open_import_memory_dialog(self) -> None:
        dlg = QFileDialog(self, tr("settings.memory_import"), "", "JSON (*.json)")
        dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        dlg.setFileMode(QFileDialog.FileMode.ExistingFile)
        dlg.fileSelected.connect(self._on_import_memory_selected)
        self._mem_file_dialog = dlg
        dlg.open()

    def _on_import_memory_selected(self, path: str) -> None:
        if not path or self._ui.cb.on_import_memory_json is None:
            return
        try:
            dropped = int(self._ui.cb.on_import_memory_json(path) or 0)
            self.lbl_mem_io_status.setText(tr("settings.memory_import_ok", dropped=dropped))
            self.refresh_memory_panel()
            self.refresh_stats()
        except Exception as exc:
            self.lbl_mem_io_status.setText(tr("settings.memory_io_error", error=exc))

    def close_resources(self) -> None:
        self._closed = True
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            self._pool = None
