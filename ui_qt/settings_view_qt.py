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
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cache_manager import CACHE_KEYS, CacheStats, clear_target, compute_stats, default_targets, format_size
from config import normalize_gemini_model, refresh_settings, save_env_setting, settings
from dj_brain import RECOMMENDED_GEMINI_MODELS, fetch_gemini_models, test_gemini_model
from i18n import (
    SUPPORTED_LANGUAGES,
    get_language,
    localize_cache_label,
    localize_quality_option,
    localize_time_slot,
    tr,
)
from skin_manager import Skin
from tidal_engine import AUDIO_QUALITY_OPTIONS
from ui_qt.widgets_qt import GraphicEqWidget, make_button, set_widget_active
from voice_engine import (
    AVAILABLE_VOICES,
    DEFAULT_VOICE_ID,
    DUCK_VOLUME_MAX,
    DUCK_VOLUME_MIN,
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
)

_BUILTIN_VOICE_IDS: frozenset[str] = frozenset(vid.lower() for vid, _, _ in AVAILABLE_VOICES)

_BUILTIN_SKIN_DESC_KEYS: dict[str, str] = {
    "winamp_classic": "settings.skin_desc.winamp_classic",
    "spotifast_dark": "settings.skin_desc.spotifast_dark",
    "cyber_amber": "settings.skin_desc.cyber_amber",
    "black_magenta": "settings.skin_desc.black_magenta",
}


def _skin_description_text(skin: Skin) -> str:
    """Devuelve la descripción traducida para los 4 skins integrados o el campo del JSON externo."""
    key = _BUILTIN_SKIN_DESC_KEYS.get(skin.skin_id)
    if key is not None:
        return tr(key)
    return skin.description or tr("settings.skin_default_desc", name=skin.name)


@contextmanager
def _blocked_signals(widget: Any) -> Iterator[None]:
    prev = widget.blockSignals(True)
    try:
        yield
    finally:
        widget.blockSignals(prev)


def _wrap_scroll(content: QWidget) -> QScrollArea:
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setWidget(content)
    return sa


def _make_grid(parent: QWidget, *, h_space: int = 8, v_space: int = 6) -> QGridLayout:
    grid = QGridLayout(parent)
    grid.setColumnStretch(1, 1)
    grid.setHorizontalSpacing(h_space)
    grid.setVerticalSpacing(v_space)
    return grid


def _muted_label(text: str = "", *, wrap: bool = False) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("MutedLabel")
    if wrap:
        lbl.setWordWrap(True)
    return lbl


def _btn_row(*widgets: QWidget, stretch_end: bool = True, spacing: int = 6) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(spacing)
    for w in widgets:
        row.addWidget(w)
    if stretch_end:
        row.addStretch(1)
    return row


def _select_combo(combo: QComboBox, data: Any, *, fallback_index: Optional[int] = None) -> None:
    with _blocked_signals(combo):
        idx = combo.findData(data)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        elif fallback_index is not None and combo.count() > fallback_index >= 0:
            combo.setCurrentIndex(fallback_index)


def _sync_slider(slider: QSlider, label: QLabel, value: int, fmt: str = "{val}%") -> None:
    with _blocked_signals(slider):
        slider.setValue(value)
    label.setText(fmt.format(val=value))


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
                tr(label_key),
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
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 8, 12)
        lay.setSpacing(10)
        return page, lay

    def _register_section(self, key: str, page: QWidget, lay: QVBoxLayout) -> None:
        lay.addStretch(1)
        self._section_index[key] = self.sub_stack.addWidget(_wrap_scroll(page))

    # ------------------------------------------------------------------
    # Construcción de los 5 sub-apartados
    # ------------------------------------------------------------------

    def _build_account_section(self) -> None:
        page, lay = self._new_section()

        self.gb_tidal = QGroupBox(tr("settings.tidal_group"))
        t_lay = QVBoxLayout(self.gb_tidal)
        t_lay.setSpacing(6)
        self.lbl_tidal_status = QLabel(tr("settings.tidal_connecting"))
        self.lbl_tidal_status.setObjectName("LcdScriptBox")
        self.lbl_tidal_status.setWordWrap(True)
        t_lay.addWidget(self.lbl_tidal_status)

        self.btn_tidal_reconnect = make_button(tr("settings.tidal_reconnect"), obj_name="AccentButton", slot=self._on_tidal_reconnect)
        self.btn_tidal_logout = make_button(tr("settings.tidal_logout"), obj_name="DangerButton", slot=self._on_tidal_logout)
        t_lay.addLayout(_btn_row(self.btn_tidal_reconnect, self.btn_tidal_logout))
        lay.addWidget(self.gb_tidal)

        self.gb_creds = QGroupBox(tr("settings.creds_group"))
        c_grid = _make_grid(self.gb_creds)

        self.lbl_gemini_key = QLabel(tr("settings.gemini_key_label"))
        self.txt_gemini_key = QLineEdit()
        self.txt_gemini_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_gemini_key.setPlaceholderText(tr("settings.gemini_key_placeholder"))
        self.btn_toggle_key = make_button(tr("settings.key_show"), slot=self._toggle_api_key_visibility)
        c_grid.addWidget(self.lbl_gemini_key, 0, 0)
        c_grid.addWidget(self.txt_gemini_key, 0, 1)
        c_grid.addWidget(self.btn_toggle_key, 0, 2)

        self.lbl_gemini_model = QLabel(tr("settings.gemini_model_label"))
        self.cmb_gemini_model = QComboBox()
        self.cmb_gemini_model.setEditable(False)
        self._populate_gemini_models(list(RECOMMENDED_GEMINI_MODELS), select_model=settings.gemini_model)
        self.btn_refresh_gemini_models = make_button(
            "↻", obj_name="AccentButton", tooltip=tr("settings.gemini_model_refresh_tooltip"), slot=self.load_gemini_models_async
        )
        self.btn_test_gemini_model = make_button(tr("settings.gemini_test_btn"), slot=self.test_gemini_model_async)
        c_grid.addWidget(self.lbl_gemini_model, 1, 0)
        c_grid.addWidget(self.cmb_gemini_model, 1, 1)
        c_grid.addLayout(_btn_row(self.btn_refresh_gemini_models, self.btn_test_gemini_model, stretch_end=False, spacing=4), 1, 2)

        self.chk_gemini_fallback = QCheckBox(tr("settings.gemini_auto_fallback"))
        self.chk_gemini_fallback.setChecked(True)
        self.chk_gemini_fallback.toggled.connect(self._on_gemini_fallback_toggled)
        c_grid.addWidget(self.chk_gemini_fallback, 2, 0, 1, 3)

        self.btn_save_creds = make_button(tr("settings.save_creds"), obj_name="AccentButton", slot=self._save_credentials)
        self.lbl_creds_status = _muted_label("")
        save_row = QHBoxLayout()
        save_row.addWidget(self.btn_save_creds)
        save_row.addWidget(self.lbl_creds_status, 1)
        c_grid.addLayout(save_row, 3, 0, 1, 3)
        lay.addWidget(self.gb_creds)

        self.gb_rpg = QGroupBox(tr("settings.rpg_group"))
        r_lay = QVBoxLayout(self.gb_rpg)
        self.stats_label = QLabel("")
        self.stats_label.setObjectName("LcdScriptBox")
        self.stats_label.setWordWrap(True)
        r_lay.addWidget(self.stats_label)
        lay.addWidget(self.gb_rpg)

        self._register_section("account", page, lay)

    def _build_audio_section(self, *, initial_eq_enabled: bool, initial_eq_gains: Optional[list[float]]) -> None:
        page, lay = self._new_section()

        self.gb_out = QGroupBox(tr("settings.audio_out_group"))
        grid = _make_grid(self.gb_out)

        self.lbl_audio_quality = QLabel(tr("settings.audio_quality_label"))
        self.cmb_quality = QComboBox()
        self._populate_quality_combo(self._ui.active_quality())
        self.cmb_quality.currentIndexChanged.connect(self._on_quality_combo_changed)
        grid.addWidget(self.lbl_audio_quality, 0, 0)
        grid.addWidget(self.cmb_quality, 0, 1, 1, 2)

        self.chk_reload_qual = QCheckBox(tr("settings.audio_reload_qual"))
        self.chk_reload_qual.toggled.connect(self._ui.set_reload_on_quality)
        grid.addWidget(self.chk_reload_qual, 1, 0, 1, 3)

        self.lbl_audio_device = QLabel(tr("settings.audio_device_label"))
        self.cmb_device = QComboBox()
        self.cmb_device.currentIndexChanged.connect(self._on_device_combo_changed)
        self.btn_refresh_devices = make_button(
            "↻", obj_name="AccentButton", tooltip=tr("settings.audio_refresh_devices_tooltip"), slot=self._refresh_devices
        )
        grid.addWidget(self.lbl_audio_device, 2, 0)
        grid.addWidget(self.cmb_device, 2, 1)
        grid.addWidget(self.btn_refresh_devices, 2, 2)

        self.chk_wasapi = QCheckBox(tr("settings.audio_wasapi_excl"))
        self.chk_wasapi.toggled.connect(self._ui._on_wasapi_exclusive_toggled)
        grid.addWidget(self.chk_wasapi, 3, 0, 1, 3)
        lay.addWidget(self.gb_out)

        self.gb_dj = QGroupBox(tr("settings.dj_mix_group"))
        dj_grid = _make_grid(self.gb_dj)

        self.lbl_voice_rate = QLabel(tr("settings.voice_rate_label"))
        self.cmb_rate = QComboBox()
        for r in ("+0%", "+4%", "+6%", "+10%"):
            self.cmb_rate.addItem(r, r)
        self.cmb_rate.currentIndexChanged.connect(lambda _i: self._ui.cb.on_voice_rate_change(str(self.cmb_rate.currentData())))
        dj_grid.addWidget(self.lbl_voice_rate, 0, 0)
        dj_grid.addWidget(self.cmb_rate, 0, 1, 1, 2)

        slider_specs = (
            (1, "lbl_dj_vol_title", "settings.dj_vol_label", "sld_dj_vol", 0, 100, "lbl_dj_vol_val", "100%", self._on_dj_vol_slider),
            (2, "lbl_duck_title", "settings.duck_vol_label", "sld_duck", int(DUCK_VOLUME_MIN), int(DUCK_VOLUME_MAX), "lbl_duck_val", "20%", self._on_duck_slider),
            (3, "lbl_blocks_title", "settings.tracks_per_block_label", "sld_blocks", 3, 8, "lbl_blk_val", "5", self._on_blocks_slider),
        )
        for row, title_attr, key, sld_attr, lo, hi, val_attr, init_txt, handler in slider_specs:
            lbl_t = QLabel(tr(key))
            sld = QSlider(Qt.Orientation.Horizontal)
            sld.setRange(lo, hi)
            sld.valueChanged.connect(handler)
            lbl_v = QLabel(init_txt)
            lbl_v.setFixedWidth(44)
            setattr(self, title_attr, lbl_t)
            setattr(self, sld_attr, sld)
            setattr(self, val_attr, lbl_v)
            dj_grid.addWidget(lbl_t, row, 0)
            dj_grid.addWidget(sld, row, 1)
            dj_grid.addWidget(lbl_v, row, 2)
        lay.addWidget(self.gb_dj)

        self.gb_eq = QGroupBox(tr("settings.eq_group"))
        eq_lay = QVBoxLayout(self.gb_eq)
        self.eq_widget = GraphicEqWidget(self._skin, gains=initial_eq_gains, enabled=initial_eq_enabled, parent=self.gb_eq)
        self.eq_widget.setMinimumHeight(162)
        self.eq_widget.band_committed.connect(self._ui._on_eq_band_from_settings)
        self.eq_widget.preset_selected.connect(self._ui._on_eq_preset_from_settings)
        self.eq_widget.toggled.connect(self._ui._on_eq_toggle_from_settings)
        eq_lay.addWidget(self.eq_widget)
        lay.addWidget(self.gb_eq)

        self._register_section("audio", page, lay)
        self.sync_dj_volume(self._ui.dj_volume())

    def _build_appearance_section(self) -> None:
        page, lay = self._new_section()

        self.gb_language = QGroupBox(tr("settings.language_group"))
        lang_grid = _make_grid(self.gb_language)
        self.lbl_language = QLabel(tr("settings.language_label"))
        self.cmb_language = QComboBox()
        for code, display_name in SUPPORTED_LANGUAGES:
            self.cmb_language.addItem(display_name, code)
        self.sync_language(get_language())
        self.cmb_language.currentIndexChanged.connect(self._on_language_combo_changed)
        self.lbl_language_hint = _muted_label(tr("settings.language_hint"), wrap=True)
        lang_grid.addWidget(self.lbl_language, 0, 0)
        lang_grid.addWidget(self.cmb_language, 0, 1)
        lang_grid.addWidget(self.lbl_language_hint, 1, 0, 1, 2)
        lay.addWidget(self.gb_language)

        self.gb_window_behavior = QGroupBox(tr("settings.window_behavior_group"))
        wb_lay = QVBoxLayout(self.gb_window_behavior)
        wb_lay.setSpacing(6)
        self.chk_close_to_tray = QCheckBox(tr("settings.close_to_tray"))
        self.chk_close_to_tray.setChecked(self._ui.close_to_tray())
        self.chk_close_to_tray.toggled.connect(self._ui.set_close_to_tray)
        wb_lay.addWidget(self.chk_close_to_tray)
        lay.addWidget(self.gb_window_behavior)

        self.gb_skins = QGroupBox(tr("settings.skins_group"))
        s_lay = QVBoxLayout(self.gb_skins)
        s_lay.setSpacing(8)
        self.skin_cards_container = QWidget()
        self.skin_cards_grid = QGridLayout(self.skin_cards_container)
        self.skin_cards_grid.setContentsMargins(0, 0, 0, 0)
        self.skin_cards_grid.setSpacing(8)
        self.skin_buttons: dict[str, QPushButton] = {}
        self.skin_desc_labels: dict[str, QLabel] = {}
        s_lay.addWidget(self.skin_cards_container)

        self.btn_reload_skins = make_button(tr("settings.skins_reload"), slot=self._ui._reload_skins_folder)
        self.btn_open_skins_dir = make_button(tr("settings.skins_open_dir"), slot=self._open_skins_folder)
        s_lay.addLayout(_btn_row(self.btn_reload_skins, self.btn_open_skins_dir))
        lay.addWidget(self.gb_skins)

        self.gb_bg = QGroupBox(tr("settings.bg_group"))
        bg_grid = _make_grid(self.gb_bg, v_space=8)
        self.lbl_bg_current_title = QLabel(tr("settings.bg_current_label"))
        self.lbl_bg_path = _muted_label(tr("settings.bg_none"), wrap=True)
        bg_grid.addWidget(self.lbl_bg_current_title, 0, 0)
        bg_grid.addWidget(self.lbl_bg_path, 0, 1, 1, 2)

        self.btn_choose_bg = make_button(tr("settings.bg_choose"), obj_name="AccentButton", slot=self._ui._choose_custom_bg)
        self.btn_clear_bg = make_button(tr("settings.bg_clear"), slot=self._ui._clear_custom_bg)
        bg_grid.addLayout(_btn_row(self.btn_choose_bg, self.btn_clear_bg), 1, 0, 1, 3)

        self.lbl_bg_opacity_title = QLabel(tr("settings.bg_opacity_label"))
        self.sld_bg_opacity = QSlider(Qt.Orientation.Horizontal)
        self.sld_bg_opacity.setRange(0, 100)
        self.sld_bg_opacity.valueChanged.connect(self._on_bg_opacity_slider)
        self.lbl_bg_opacity = QLabel("30%")
        self.lbl_bg_opacity.setFixedWidth(48)
        bg_grid.addWidget(self.lbl_bg_opacity_title, 2, 0)
        bg_grid.addWidget(self.sld_bg_opacity, 2, 1)
        bg_grid.addWidget(self.lbl_bg_opacity, 2, 2)

        self.btn_reset_bg_opacity = make_button(tr("settings.bg_reset_opacity"), slot=self._on_reset_bg_opacity)
        bg_grid.addWidget(self.btn_reset_bg_opacity, 3, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(self.gb_bg)

        self._register_section("appearance", page, lay)
        self.rebuild_skins_grid()

    def _build_cache_section(self) -> None:
        page, lay = self._new_section()

        self.gb_cache = QGroupBox(tr("settings.cache_group"))
        c_grid = _make_grid(self.gb_cache, h_space=10, v_space=8)

        self.lbl_cache_names: dict[str, QLabel] = {}
        self.lbl_cache_stats: dict[str, QLabel] = {}
        self.btn_cache_clear: dict[str, QPushButton] = {}
        for row, key in enumerate(CACHE_KEYS):
            lbl_name = QLabel(localize_cache_label(key))
            lbl_stat = _muted_label(tr("settings.cache_calculating"))
            btn_clr = make_button(tr("settings.cache_clear"), slot=lambda _=False, k=key: self.clear_cache_async(k))
            c_grid.addWidget(lbl_name, row, 0)
            c_grid.addWidget(lbl_stat, row, 1)
            c_grid.addWidget(btn_clr, row, 2)
            self.lbl_cache_names[key] = lbl_name
            self.lbl_cache_stats[key] = lbl_stat
            self.btn_cache_clear[key] = btn_clr

        preload_row = len(CACHE_KEYS)
        self.lbl_preload_name = QLabel(tr("settings.cache_preload"))
        self.lbl_preload_stat = _muted_label("0 B")
        self.btn_preload_clear = make_button(tr("settings.cache_clear"), slot=self.clear_preload_ram)
        c_grid.addWidget(self.lbl_preload_name, preload_row, 0)
        c_grid.addWidget(self.lbl_preload_stat, preload_row, 1)
        c_grid.addWidget(self.btn_preload_clear, preload_row, 2)

        self.btn_cache_refresh = make_button(tr("settings.cache_recalc"), slot=self.refresh_cache_stats)
        self.btn_cache_clear_all = make_button(tr("settings.cache_clear_all"), obj_name="DangerButton", slot=lambda: self.clear_cache_async("all"))
        self.lbl_cache_feedback = QLabel("")
        self.lbl_cache_feedback.setObjectName("AccentLabel")
        actions = _btn_row(self.btn_cache_refresh, self.btn_cache_clear_all, stretch_end=False)
        actions.addWidget(self.lbl_cache_feedback, 1)
        c_grid.addLayout(actions, preload_row + 1, 0, 1, 3)

        self.lbl_cache_safety = _muted_label(tr("settings.cache_safety"), wrap=True)
        c_grid.addWidget(self.lbl_cache_safety, preload_row + 2, 0, 1, 3)

        lay.addWidget(self.gb_cache)
        self._register_section("cache", page, lay)

    def _build_voices_section(self) -> None:
        page, lay = self._new_section()

        self.gb_voices_active = QGroupBox(tr("settings.voices_active_group"))
        a_grid = _make_grid(self.gb_voices_active)
        self.lbl_voice_selected = QLabel(tr("settings.voices_selected_label"))
        self.cmb_voice = QComboBox()
        self.cmb_voice.currentIndexChanged.connect(self._on_voice_combo_changed)
        self.btn_test_voice = make_button(tr("settings.voices_test"), obj_name="AccentButton", slot=self._ui.cb.on_test_voice)
        self.btn_remove_voice = make_button(tr("settings.voices_remove"), obj_name="DangerButton", slot=self._remove_selected_custom_voice)
        self.lbl_voice_status = _muted_label("")
        a_grid.addWidget(self.lbl_voice_selected, 0, 0)
        a_grid.addWidget(self.cmb_voice, 0, 1)
        a_grid.addWidget(self.btn_test_voice, 0, 2)
        a_grid.addWidget(self.btn_remove_voice, 1, 0, 1, 2, Qt.AlignmentFlag.AlignLeft)
        a_grid.addWidget(self.lbl_voice_status, 2, 0, 1, 3)
        lay.addWidget(self.gb_voices_active)

        self.gb_voices_manual = QGroupBox(tr("settings.voices_manual_group"))
        m_grid = _make_grid(self.gb_voices_manual)
        self.lbl_voice_shortname = QLabel(tr("settings.voices_shortname_label"))
        self.txt_manual_voice_id = QLineEdit()
        self.txt_manual_voice_id.setPlaceholderText(tr("settings.voices_shortname_placeholder"))
        self.lbl_voice_label_opt = QLabel(tr("settings.voices_label_opt"))
        self.txt_manual_voice_label = QLineEdit()
        self.txt_manual_voice_label.setPlaceholderText(tr("settings.voices_label_placeholder"))
        self.btn_add_manual_voice = make_button(tr("settings.voices_add"), obj_name="AccentButton", slot=self._add_manual_voice)
        m_grid.addWidget(self.lbl_voice_shortname, 0, 0)
        m_grid.addWidget(self.txt_manual_voice_id, 0, 1)
        m_grid.addWidget(self.lbl_voice_label_opt, 1, 0)
        m_grid.addWidget(self.txt_manual_voice_label, 1, 1)
        m_grid.addWidget(self.btn_add_manual_voice, 0, 2, 2, 1)
        lay.addWidget(self.gb_voices_manual)

        self.gb_voices_cat = QGroupBox(tr("settings.voices_catalog_group"))
        cat_lay = QVBoxLayout(self.gb_voices_cat)
        cat_lay.setSpacing(6)
        self.txt_voice_filter = QLineEdit()
        self.txt_voice_filter.setPlaceholderText(tr("settings.voices_filter_placeholder"))
        self.txt_voice_filter.textChanged.connect(self._filter_edge_voices_list)
        self.btn_load_edge_voices = make_button(tr("settings.voices_load_catalog"), slot=self.load_edge_voices_async)
        f_row = QHBoxLayout()
        f_row.setSpacing(6)
        f_row.addWidget(self.txt_voice_filter, 1)
        f_row.addWidget(self.btn_load_edge_voices)
        cat_lay.addLayout(f_row)

        self.lst_edge_voices = QListWidget()
        self.lst_edge_voices.setMinimumHeight(150)
        self.lst_edge_voices.itemDoubleClicked.connect(lambda _it: self._add_selected_edge_voice())
        cat_lay.addWidget(self.lst_edge_voices)

        self.btn_add_selected_voice = make_button(tr("settings.voices_add_selected"), obj_name="AccentButton", slot=self._add_selected_edge_voice)
        self.lbl_edge_status = _muted_label(tr("settings.voices_catalog_idle"))
        cat_footer = QHBoxLayout()
        cat_footer.addWidget(self.btn_add_selected_voice)
        cat_footer.addWidget(self.lbl_edge_status, 1)
        cat_lay.addLayout(cat_footer)
        lay.addWidget(self.gb_voices_cat)

        self._register_section("voices", page, lay)
        self._populate_voice_combo(DEFAULT_VOICE_ID)

    # ------------------------------------------------------------------
    # Internacionalización en vivo (`retranslate_ui`)
    # ------------------------------------------------------------------

    def retranslate_ui(self) -> None:
        """Actualiza en vivo todos los textos de las 5 sub-secciones de Configuración."""
        for sid, label_key in SETTINGS_SECTIONS:
            if sid in self.section_buttons:
                self.section_buttons[sid].setText(tr(label_key))

        for gb, key in (
            (self.gb_tidal, "settings.tidal_group"),
            (self.gb_creds, "settings.creds_group"),
            (self.gb_rpg, "settings.rpg_group"),
            (self.gb_out, "settings.audio_out_group"),
            (self.gb_dj, "settings.dj_mix_group"),
            (self.gb_eq, "settings.eq_group"),
            (self.gb_language, "settings.language_group"),
            (self.gb_window_behavior, "settings.window_behavior_group"),
            (self.gb_skins, "settings.skins_group"),
            (self.gb_bg, "settings.bg_group"),
            (self.gb_cache, "settings.cache_group"),
            (self.gb_voices_active, "settings.voices_active_group"),
            (self.gb_voices_manual, "settings.voices_manual_group"),
            (self.gb_voices_cat, "settings.voices_catalog_group"),
        ):
            gb.setTitle(tr(key))

        for w, key in (
            (self.lbl_page_title, "settings.title"),
            (self.btn_tidal_reconnect, "settings.tidal_reconnect"),
            (self.btn_tidal_logout, "settings.tidal_logout"),
            (self.lbl_gemini_key, "settings.gemini_key_label"),
            (self.lbl_gemini_model, "settings.gemini_model_label"),
            (self.btn_test_gemini_model, "settings.gemini_test_btn"),
            (self.chk_gemini_fallback, "settings.gemini_auto_fallback"),
            (self.btn_save_creds, "settings.save_creds"),
            (self.lbl_audio_quality, "settings.audio_quality_label"),
            (self.chk_reload_qual, "settings.audio_reload_qual"),
            (self.lbl_audio_device, "settings.audio_device_label"),
            (self.chk_wasapi, "settings.audio_wasapi_excl"),
            (self.lbl_voice_rate, "settings.voice_rate_label"),
            (self.lbl_dj_vol_title, "settings.dj_vol_label"),
            (self.lbl_duck_title, "settings.duck_vol_label"),
            (self.lbl_blocks_title, "settings.tracks_per_block_label"),
            (self.lbl_language, "settings.language_label"),
            (self.lbl_language_hint, "settings.language_hint"),
            (self.chk_close_to_tray, "settings.close_to_tray"),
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
            (self.lbl_voice_shortname, "settings.voices_shortname_label"),
            (self.lbl_voice_label_opt, "settings.voices_label_opt"),
            (self.btn_add_manual_voice, "settings.voices_add"),
            (self.btn_load_edge_voices, "settings.voices_load_catalog"),
            (self.btn_add_selected_voice, "settings.voices_add_selected"),
        ):
            w.setText(tr(key))

        for le, key in (
            (self.txt_gemini_key, "settings.gemini_key_placeholder"),
            (self.txt_manual_voice_id, "settings.voices_shortname_placeholder"),
            (self.txt_manual_voice_label, "settings.voices_label_placeholder"),
            (self.txt_voice_filter, "settings.voices_filter_placeholder"),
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
            elif section_id in ("account", "audio", "voices"):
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
        self.refresh_stats(data)

        self.sync_quality(str(data.get("audio_quality", self._ui.active_quality())).strip().upper())
        with _blocked_signals(self.chk_reload_qual):
            self.chk_reload_qual.setChecked(self._ui.reload_on_quality())

        self._populate_devices(str(data.get("audio_device", self._ui.active_audio_device())))
        with _blocked_signals(self.chk_wasapi):
            self.chk_wasapi.setChecked(bool(data.get("wasapi_exclusive", self._ui.wasapi_exclusive())))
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
        self._sync_bg_controls()

        if "custom_voices" in data:
            self._custom_voices = sanitize_custom_voices(data.get("custom_voices"))
        self._populate_voice_combo(str(data.get("voice_name", self._ui._active_voice or DEFAULT_VOICE_ID)))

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

    def _populate_devices(self, active_id: str) -> None:
        devices = self._ui.get_audio_devices()
        with _blocked_signals(self.cmb_device):
            self.cmb_device.clear()
            for did, desc in devices:
                self.cmb_device.addItem(desc, did)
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

    def sync_dj_volume(self, value: float) -> None:
        _sync_slider(self.sld_dj_vol, self.lbl_dj_vol_val, int(round(max(0.0, min(100.0, float(value))))))

    # ------------------------------------------------------------------
    # Sub-apartado 3: Apariencia
    # ------------------------------------------------------------------

    def rebuild_skins_grid(self) -> None:
        while self.skin_cards_grid.count():
            item = self.skin_cards_grid.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.skin_buttons.clear()
        self.skin_desc_labels.clear()

        active_id = self._ui.skins.active_skin.skin_id
        for idx, skin in enumerate(self._ui.skins.list_skins()):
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

            btn = make_button(skin.name, slot=lambda _=False, sid=skin.skin_id: self._ui._select_skin_live(sid))
            btn.setProperty("active", "true" if skin.skin_id == active_id else "false")
            c_lay.addWidget(btn)
            self.skin_buttons[skin.skin_id] = btn

            lbl_desc = _muted_label(_skin_description_text(skin), wrap=True)
            c_lay.addWidget(lbl_desc)
            self.skin_desc_labels[skin.skin_id] = lbl_desc
            self.skin_cards_grid.addWidget(card, idx // 2, idx % 2)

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

    def close_resources(self) -> None:
        self._closed = True
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            self._pool = None
