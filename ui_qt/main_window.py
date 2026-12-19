"""Ventana principal PySide6 (Qt 6) para TidalFast DJ."""

from __future__ import annotations

from collections import deque
from typing import Any, Callable, Optional

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QCursor, QIcon, QImage, QKeyEvent, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from config import APP_VERSION
from i18n import (
    localize_home_title,
    localize_quality_option,
    set_language as i18n_set_language,
    tr,
)
from skin_manager import Skin, SkinManager
from tidal_engine import (
    AUDIO_QUALITY_OPTIONS,
    AlbumSummary,
    ArtistSummary,
    HomeSection,
    MixSummary,
    PlaylistSummary,
    SearchCatalogResult,
    TrackMetadata,
)
from ui.callbacks import DesktopCallbacks, _clip, _format_mmss
from ui_qt.cover_cache_qt import QtCoverArtCache
from ui_qt.dj_console_qt import DJConsoleWidget
from ui_qt.models import (
    CardItemDelegate,
    CardListModel,
    SidebarPlaylistDelegate,
    SidebarPlaylistModel,
    TrackTableModel,
)
from ui_qt.settings_view_qt import SettingsViewWidget
from ui_qt.theme_qss import QtBackgroundRenderer, build_stylesheet, compute_centered_bg_rect
from ui_qt.widgets_qt import (
    DiamondLogoWidget,
    NavButton,
    RetroSliderWidget,
    make_button,
    make_lcd_label,
    make_search_icon,
    make_speaker_icon,
    set_widget_active,
)
from voice_engine import DEFAULT_VOICE_ID

FULL_WIDTH: int = 1220
FULL_HEIGHT: int = 760
MIN_FULL_WIDTH: int = 900
MIN_FULL_HEIGHT: int = 580
MINI_WIDTH: int = 486
MINI_HEIGHT: int = 536
WINDOWSHADE_HEIGHT: int = 38
EQ_EXTRA_HEIGHT: int = 148
RESIZE_MARGIN: int = 6

_NAV_SPECS: tuple[tuple[str, str, str], ...] = (
    ("home", "nav.home", "home"),
    ("explore", "nav.explore", "search"),
    ("ai_dj", "nav.ai_dj", "dj"),
    ("collection", "nav.collection", "collection"),
    ("settings", "nav.settings", "settings"),
)
_COLLECTION_TABS: tuple[tuple[str, str], ...] = (
    ("favorites", "collection.tab_favorites"),
    ("playlists", "collection.tab_playlists"),
    ("albums", "collection.tab_albums"),
    ("mixes", "collection.tab_mixes"),
)
_VIEW_INDEX: dict[str, int] = {
    "home": 0,
    "explore": 1,
    "ai_dj": 2,
    "collection": 3,
    "detail": 4,
    "message": 5,
    "settings": 6,
}
_BRIDGE_CONNECTIONS: tuple[tuple[str, str], ...] = (
    ("sig_dj_state", "_on_dj_state"),
    ("sig_script", "_on_script"),
    ("sig_track_info", "_on_track_info"),
    ("sig_cover_url", "_on_cover_url"),
    ("sig_cover_bytes", "_on_cover_bytes"),
    ("sig_block_playlist", "_on_block_playlist"),
    ("sig_stats", "_on_stats"),
    ("sig_playback_state", "_on_playback_state"),
    ("sig_dj_muted", "_on_dj_muted"),
    ("sig_auto_dj", "_on_auto_dj"),
    ("sig_vibe_locked", "_on_vibe_locked"),
    ("sig_speak_busy", "_on_speak_busy"),
    ("sig_sidebar_playlists", "_on_sidebar_playlists"),
    ("sig_home_sections", "_on_home_sections"),
    ("sig_show_track_collection", "_on_show_track_collection"),
    ("sig_show_cards_collection", "_on_show_cards_collection"),
    ("sig_show_search_results", "_on_show_search_results"),
    ("sig_center_message", "_on_center_message"),
    ("sig_audio_output_state", "_on_audio_output_state"),
    ("sig_active_voice", "_on_active_voice"),
    ("sig_active_quality", "_on_active_quality"),
    ("sig_ai_model", "_on_ai_model"),
    ("sig_restore_from_tray", "_do_restore_from_tray"),
    ("sig_request_close", "close"),
)


def _scale_cover(pix: QPixmap, size: int) -> QPixmap:
    return pix.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)


def _enable_styled_bg(*widgets: QWidget) -> None:
    for w in widgets:
        w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        w.setAutoFillBackground(True)


def _make_scroll_page() -> tuple[QScrollArea, QWidget, QVBoxLayout]:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    container = QWidget()
    lay = QVBoxLayout(container)
    lay.setContentsMargins(20, 14, 20, 20)
    lay.setSpacing(12)
    scroll.setWidget(container)
    return scroll, container, lay


def _make_bridge_emitter(sig_name: str, transform: Optional[Callable[..., tuple[Any, ...]]] = None) -> Callable:
    def _emit(self: "TidalFastQtWindow", *args: Any) -> None:
        if not self._closed:
            payload = transform(*args) if transform is not None else args
            getattr(self.bridge, sig_name).emit(*payload)

    return _emit


class _RootFrame(QFrame):
    """Contenedor raíz que pinta la imagen de fondo centrada y recortada al área visible."""

    def __init__(
        self,
        skin_manager: SkinManager,
        bg_renderer: QtBackgroundRenderer,
        parent: Optional[QWidget] = None,
        is_resizing_fn: Optional[Callable[[], bool]] = None,
        content_rect_fn: Optional[Callable[[], QRect]] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("RootFrame")
        self._skins = skin_manager
        self._bg = bg_renderer
        self._is_resizing_fn = is_resizing_fn
        self._content_rect_fn = content_rect_fn

    def _visible_content_rect(self) -> QRect:
        if self._content_rect_fn is not None:
            rect = self._content_rect_fn()
            if rect.isValid() and rect.width() > 0 and rect.height() > 0:
                return rect.intersected(self.rect())
            return QRect()
        return self.rect()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        content_rect = self._visible_content_rect()
        if not content_rect.isValid() or content_rect.width() <= 0 or content_rect.height() <= 0:
            return
        fast = bool(self._is_resizing_fn()) if self._is_resizing_fn is not None else False
        pix = self._bg.get_pixmap(self._skins, content_rect.width(), content_rect.height(), fast=fast)
        if pix is not None and not pix.isNull():
            target = compute_centered_bg_rect(content_rect, pix.size())
            p = QPainter(self)
            try:
                p.setClipRect(content_rect)
                p.drawPixmap(target.topLeft(), pix)
            finally:
                p.end()


class _AdaptiveCardListView(QListView):
    """QListView en IconMode virtualizado que ajusta su alto según el ancho disponible."""

    _CARD_W: int = 152
    _CARD_H: int = 204

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setUniformItemSizes(True)
        self.setSpacing(6)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self._max_rows: Optional[int] = None

    def set_max_rows(self, max_rows: Optional[int]) -> None:
        self._max_rows = max_rows
        self._sync_height()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_height()

    def _sync_height(self) -> None:
        m = self.model()
        count = m.rowCount() if m is not None else 0
        if count <= 0:
            if self.height() != 24:
                self.setFixedHeight(24)
            return
        vp_w = max(self._CARD_W, self.viewport().width() if self.viewport().width() > 50 else 860)
        cols = max(1, vp_w // self._CARD_W)
        rows = (count + cols - 1) // cols
        if self._max_rows is not None:
            rows = min(rows, self._max_rows)
        target_h = max(206, rows * self._CARD_H + 8)
        if self.height() != target_h:
            self.setFixedHeight(target_h)


class UIBridge(QObject):
    """Puente thread-safe basado en `Signal` de Qt para actualizar la UI desde hilos secundarios."""

    sig_dj_state = Signal(str, str)
    sig_script = Signal(str)
    sig_track_info = Signal(str, str, str, str)
    sig_cover_url = Signal(object)
    sig_cover_bytes = Signal(object)
    sig_block_playlist = Signal(object, int, str)
    sig_stats = Signal(object)
    sig_playback_state = Signal(float, float, bool, bool, object, object)
    sig_dj_muted = Signal(bool)
    sig_auto_dj = Signal(bool)
    sig_vibe_locked = Signal(bool)
    sig_speak_busy = Signal(bool)
    sig_sidebar_playlists = Signal(object)
    sig_home_sections = Signal(object)
    sig_show_track_collection = Signal(str, str, object, object, str)
    sig_show_cards_collection = Signal(str, str, object)
    sig_show_search_results = Signal(str, object)
    sig_center_message = Signal(str)
    sig_audio_output_state = Signal(str, bool)
    sig_active_voice = Signal(str)
    sig_active_quality = Signal(str)
    sig_ai_model = Signal(str)
    sig_restore_from_tray = Signal()
    sig_request_close = Signal()


class TidalFastQtWindow(QMainWindow):
    """Ventana principal PySide6 con paridad funcional y redimensionado nativo."""

    def __init__(
        self,
        skin_manager: SkinManager,
        callbacks: DesktopCallbacks,
        *,
        initial_voice: str = DEFAULT_VOICE_ID,
        initial_quality: str = "HI_RES_LOSSLESS",
        initial_volume: float = 100.0,
        initial_dj_volume: float = 100.0,
        initial_auto_dj: bool = True,
        initial_dj_muted: bool = False,
        initial_eq_enabled: bool = True,
        initial_eq_gains: Optional[list[float]] = None,
        initial_reload_on_quality: bool = True,
        initial_window_mode: str = "full",
        initial_audio_device: str = "auto",
        initial_wasapi_exclusive: bool = False,
        initial_custom_voices: Optional[list[dict[str, str]]] = None,
        initial_language: Optional[str] = None,
        initial_close_to_tray: bool = True,
        enable_tray: bool = True,
    ) -> None:
        super().__init__()
        if initial_language is not None:
            i18n_set_language(initial_language)
        self.skins = skin_manager
        self.cb = callbacks
        self._closed = False
        self._close_to_tray = bool(initial_close_to_tray)
        self._force_quit = False
        self._last_qss: str = ""

        self._mode = "full"
        self._maximized = False
        self._windowshade = False
        self._mini_scale = 1
        self._active_nav = "home"
        self._collection_tab = "favorites"
        self._nav_history: deque[Callable[[], None]] = deque(maxlen=25)
        self._saved_full_geom = None

        self._dj_state = "idle"
        self._auto_dj = bool(initial_auto_dj)
        self._vibe_locked = False
        self._dj_muted = bool(initial_dj_muted)
        self._speak_busy = False
        self._session_active = False

        self._active_voice = initial_voice
        self._active_quality = (initial_quality or "HI_RES_LOSSLESS").strip().upper()
        self._active_audio_device = (initial_audio_device or "auto").strip() or "auto"
        self._wasapi_exclusive = bool(initial_wasapi_exclusive)
        self._reload_on_quality = bool(initial_reload_on_quality)

        self._volume = max(0.0, min(100.0, float(initial_volume)))
        self._dj_volume = max(0.0, min(100.0, float(initial_dj_volume)))
        self._position = 0.0
        self._duration = 0.0
        self._is_playing = False
        self._is_paused = False
        self._affinity_count = 0
        self._current_edge_cursor: Qt.Edge = Qt.Edge(0)
        self._active_cover_url: Optional[str] = None

        self._home_sections: list[HomeSection] = []
        self._detail_tracks: list[TrackMetadata] = []
        self._detail_title: str = ""
        self._detail_subtitle: str = ""
        self._collection_cards_state: Optional[tuple[str, str, list[Any]]] = None
        self._collection_tracks_title: str = ""
        self._search_result_state: Optional[tuple[str, SearchCatalogResult]] = None
        self._has_custom_track: bool = False
        self._is_resizing: bool = False
        self._resize_debounce_timer = QTimer(self)
        self._resize_debounce_timer.setSingleShot(True)
        self._resize_debounce_timer.setInterval(110)
        self._resize_debounce_timer.timeout.connect(self._on_resize_finished)

        self.covers = QtCoverArtCache(parent=self)
        self._bg_renderer = QtBackgroundRenderer()
        self.bridge = UIBridge(self)
        for sig_name, slot_name in _BRIDGE_CONNECTIONS:
            getattr(self.bridge, sig_name).connect(getattr(self, slot_name))

        self._app_icon = self._build_app_icon()
        self.setWindowTitle(tr("app.title"))
        self.setWindowIcon(self._app_icon)
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowMinMaxButtonsHint
        )
        self.setMinimumSize(MIN_FULL_WIDTH, MIN_FULL_HEIGHT)
        self.setMouseTracking(True)

        self._build_layout(
            initial_eq_enabled=initial_eq_enabled,
            initial_eq_gains=initial_eq_gains,
            initial_custom_voices=initial_custom_voices,
        )
        self._shade_drag_targets = (self.shade_frame, self.shade_grip, self.shade_lcd)
        self._setup_tray(enable_tray=enable_tray)

        self.set_active_voice_label(initial_voice)
        self.set_active_quality_label(self._active_quality)
        self.set_audio_output_state(self._active_audio_device, self._wasapi_exclusive)
        self.apply_skin(self.skins.active_skin)
        self.retranslate_ui()
        self._show_center_view("home")
        self.show_center_message(tr("home.connecting"))

        screen_geo = self.screen().availableGeometry() if self.screen() else None
        if screen_geo is not None:
            w = min(FULL_WIDTH, max(MIN_FULL_WIDTH, screen_geo.width() - 40))
            h = min(FULL_HEIGHT, max(MIN_FULL_HEIGHT, screen_geo.height() - 60))
            self.resize(w, h)
            self.move(
                screen_geo.x() + max(0, (screen_geo.width() - w) // 2),
                screen_geo.y() + max(0, (screen_geo.height() - h) // 2),
            )
        else:
            self.resize(FULL_WIDTH, FULL_HEIGHT)

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        if initial_window_mode == "mini":
            self._toggle_full_mini(notify=False)

    # API thread-safe compatible con TidalFastDesktopUI (declarativa vía factory)
    set_dj_state = _make_bridge_emitter("sig_dj_state")
    set_script = _make_bridge_emitter("sig_script")
    set_cover_url = _make_bridge_emitter("sig_cover_url")
    set_cover_bytes = _make_bridge_emitter("sig_cover_bytes")
    set_block_playlist = _make_bridge_emitter("sig_block_playlist", lambda rows, idx, tag: (list(rows), idx, tag))
    set_stats = _make_bridge_emitter("sig_stats", lambda stats: (dict(stats),))
    set_dj_muted = _make_bridge_emitter("sig_dj_muted", lambda m: (bool(m),))
    set_auto_dj = _make_bridge_emitter("sig_auto_dj", lambda e: (bool(e),))
    set_vibe_locked = _make_bridge_emitter("sig_vibe_locked", lambda l: (bool(l),))
    set_speak_busy = _make_bridge_emitter("sig_speak_busy", lambda b: (bool(b),))
    set_sidebar_playlists = _make_bridge_emitter("sig_sidebar_playlists", lambda p: (list(p),))
    set_home_sections = _make_bridge_emitter("sig_home_sections", lambda s: (list(s),))
    show_cards_collection_view = _make_bridge_emitter("sig_show_cards_collection", lambda t, k, items: (t, k, list(items)))
    show_search_results = _make_bridge_emitter("sig_show_search_results")
    show_center_message = _make_bridge_emitter("sig_center_message")
    set_audio_output_state = _make_bridge_emitter("sig_audio_output_state", lambda d, ex: (d, bool(ex)))
    set_active_voice_label = _make_bridge_emitter("sig_active_voice")
    set_active_quality_label = _make_bridge_emitter("sig_active_quality")
    set_ai_model_label = _make_bridge_emitter("sig_ai_model", lambda lbl: (str(lbl or ""),))
    restore_from_tray = _make_bridge_emitter("sig_restore_from_tray")

    def set_track_info(self, artist: str, title: str, quality_label: str, vibe_tag: str = "") -> None:
        if not self._closed:
            self.bridge.sig_track_info.emit(artist, title, quality_label, vibe_tag)

    def set_playback_state(
        self,
        *,
        position: float,
        duration: float,
        is_playing: bool,
        is_paused: bool,
        volume: Optional[float] = None,
        dj_volume: Optional[float] = None,
    ) -> None:
        if not self._closed:
            self.bridge.sig_playback_state.emit(position, duration, is_playing, is_paused, volume, dj_volume)

    def show_track_collection_view(
        self,
        title: str,
        subtitle: str,
        tracks: list[TrackMetadata],
        *,
        cover_url: Optional[str] = None,
        nav_mode: str = "detail",
    ) -> None:
        if not self._closed:
            self.bridge.sig_show_track_collection.emit(title, subtitle, list(tracks), cover_url, nav_mode)

    def request_close(self) -> None:
        self._force_quit = True
        if not self._closed:
            self.bridge.sig_request_close.emit()

    def quit_application(self) -> None:
        """Cierre definitivo (desde menú de bandeja o salida explícita) ignorando `close_to_tray`."""
        self._force_quit = True
        self.close()

    def close_to_tray(self) -> bool:
        return self._close_to_tray

    def set_close_to_tray(self, enabled: bool, *, notify: bool = True) -> None:
        self._close_to_tray = bool(enabled)
        if notify and self.cb.on_close_to_tray_change is not None:
            self.cb.on_close_to_tray_change(self._close_to_tray)

    # ------------------------------------------------------------------
    # Construcción del Layout Qt
    # ------------------------------------------------------------------

    def _build_app_icon(self) -> QIcon:
        try:
            from app_icons import render_retro_tidal_icon

            pil_img = render_retro_tidal_icon(64).convert("RGBA")
            data = pil_img.tobytes("raw", "RGBA")
            qimg = QImage(data, pil_img.width, pil_img.height, pil_img.width * 4, QImage.Format.Format_RGBA8888).copy()
            return QIcon(QPixmap.fromImage(qimg))
        except Exception:
            return QIcon()

    def _build_layout(
        self,
        *,
        initial_eq_enabled: bool,
        initial_eq_gains: Optional[list[float]],
        initial_custom_voices: Optional[list[dict[str, str]]] = None,
    ) -> None:
        skin = self.skins.active_skin
        self.root_frame = _RootFrame(
            self.skins,
            self._bg_renderer,
            self,
            is_resizing_fn=lambda: self._is_resizing,
            content_rect_fn=self.bg_content_rect,
        )
        self.root_frame.setMouseTracking(True)
        self.setCentralWidget(self.root_frame)

        root_lay = QVBoxLayout(self.root_frame)
        root_lay.setContentsMargins(2, 2, 2, 2)
        root_lay.setSpacing(0)

        self._build_topbar(root_lay, skin)
        self._build_windowshade(root_lay)
        self._build_workspace(root_lay, skin, initial_eq_enabled, initial_eq_gains, initial_custom_voices)
        self._build_bottom_bar(root_lay, skin)

        self._wire_controls()
        self._rebuild_quality_menus()

    def _build_topbar(self, root_lay: QVBoxLayout, skin: Skin) -> None:
        self.topbar = QFrame()
        self.topbar.setObjectName("TopBar")
        self.topbar.setFixedHeight(44)
        self.topbar.setMouseTracking(True)
        self.topbar.installEventFilter(self)

        tb = QHBoxLayout(self.topbar)
        tb.setContentsMargins(10, 5, 8, 5)
        tb.setSpacing(6)

        self.logo_widget = DiamondLogoWidget(skin)
        self.brand_label = QLabel("TIDALFAST")
        self.brand_label.setObjectName("BrandLabel")
        self.btn_nav_back = make_button("‹", slot=self._go_back_nav)

        self.search_frame = QFrame()
        self.search_frame.setObjectName("SearchFrame")
        sf_lay = QHBoxLayout(self.search_frame)
        sf_lay.setContentsMargins(6, 1, 6, 1)
        sf_lay.setSpacing(4)
        self.search_icon_lbl = QLabel()
        self.search_icon_lbl.setFixedSize(14, 14)
        self.search_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.search_icon_lbl.setPixmap(make_search_icon(skin.text_muted, size=14).pixmap(14, 14))
        self.search_entry = QLineEdit()
        self.search_entry.setPlaceholderText(tr("topbar.search_placeholder"))
        self.search_entry.returnPressed.connect(self._submit_search)
        sf_lay.addWidget(self.search_icon_lbl)
        sf_lay.addWidget(self.search_entry, 1)

        self.btn_mode_toggle = make_button(tr("topbar.mode_mini"), obj_name="AccentButton", slot=lambda: self._toggle_full_mini(notify=True))
        self.btn_tray = make_button("_", slot=self._on_minimize_clicked)
        self.btn_max = make_button("□", slot=self._toggle_maximize)
        self.btn_close = make_button("✕", obj_name="CloseButton", slot=self.close)

        for w in (self.logo_widget, self.brand_label, self.btn_nav_back):
            tb.addWidget(w)
        tb.addSpacing(8)
        tb.addWidget(self.search_frame, 1)
        tb.addSpacing(8)
        for w in (self.btn_mode_toggle, self.btn_tray, self.btn_max, self.btn_close):
            tb.addWidget(w)
        root_lay.addWidget(self.topbar)

    def _build_windowshade(self, root_lay: QVBoxLayout) -> None:
        self.shade_frame = QFrame()
        self.shade_frame.setObjectName("ShadeFrame")
        self.shade_frame.setAutoFillBackground(True)
        self.shade_frame.setMouseTracking(True)
        self.shade_frame.installEventFilter(self)
        sh_lay = QHBoxLayout(self.shade_frame)
        sh_lay.setContentsMargins(6, 3, 6, 3)
        sh_lay.setSpacing(4)

        self.shade_grip = QLabel("⋮⋮")
        self.shade_grip.setObjectName("ShadeGrip")
        self.shade_grip.setFixedSize(14, 24)
        self.shade_grip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.shade_grip.setCursor(Qt.CursorShape.SizeAllCursor)
        self.shade_grip.installEventFilter(self)

        self.shade_lcd = make_lcd_label(f"00:00  TIDALFAST AI DJ — {tr('dj.standby_title')}", "ShadeLcd", ignored_h=True)
        self.shade_lcd.setFixedHeight(24)
        self.shade_lcd.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.shade_lcd.setCursor(Qt.CursorShape.SizeAllCursor)
        self.shade_lcd.installEventFilter(self)

        self.shade_btn_play = make_button("▶", obj_name="ShadeButton", fixed_size=(24, 24), slot=self.cb.on_play_pause)
        self.shade_btn_next = make_button(">|", obj_name="ShadeButton", fixed_size=(24, 24), slot=self.cb.on_next_track)
        self.shade_btn_expand = make_button("▼", obj_name="ShadeButton", fixed_size=(24, 24), slot=self._toggle_windowshade)
        self.shade_btn_full = make_button(
            tr("topbar.mode_full"), obj_name="ShadeAccentButton", fixed_size=(40, 24), slot=lambda: self._toggle_full_mini(notify=True)
        )
        self.shade_btn_close = make_button("✕", obj_name="ShadeCloseButton", fixed_size=(24, 24), slot=self.close)

        sh_lay.addWidget(self.shade_grip, 0, Qt.AlignmentFlag.AlignVCenter)
        sh_lay.addWidget(self.shade_lcd, 1, Qt.AlignmentFlag.AlignVCenter)
        for b in (self.shade_btn_play, self.shade_btn_next, self.shade_btn_expand, self.shade_btn_full, self.shade_btn_close):
            sh_lay.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
        self.shade_frame.setVisible(False)
        root_lay.addWidget(self.shade_frame)

    def _build_workspace(
        self,
        root_lay: QVBoxLayout,
        skin: Skin,
        initial_eq_enabled: bool,
        initial_eq_gains: Optional[list[float]],
        initial_custom_voices: Optional[list[dict[str, str]]],
    ) -> None:
        self.workspace = QWidget()
        ws_lay = QHBoxLayout(self.workspace)
        ws_lay.setContentsMargins(0, 0, 0, 0)
        ws_lay.setSpacing(0)

        self.sidebar = QFrame()
        self.sidebar.setObjectName("SideBar")
        self.sidebar.setFixedWidth(236)
        sb_lay = QVBoxLayout(self.sidebar)
        sb_lay.setContentsMargins(6, 8, 6, 6)
        sb_lay.setSpacing(4)

        self.nav_buttons: dict[str, NavButton] = {}
        self._nav_label_keys: dict[str, str] = {nid: key for nid, key, _ in _NAV_SPECS}
        for nid, key, icon_kind in _NAV_SPECS:
            btn = NavButton(nid, tr(key), icon_kind, skin, self.sidebar)
            btn.clicked.connect(lambda _=False, x=nid: self._on_nav_click(x))
            sb_lay.addWidget(btn)
            self.nav_buttons[nid] = btn

        sb_lay.addSpacing(8)
        self.sb_pl_hdr = QLabel(tr("sidebar.all_playlists"))
        self.sb_pl_hdr.setObjectName("DeckHeader")
        sb_lay.addWidget(self.sb_pl_hdr)

        self.sb_model = SidebarPlaylistModel(self.covers, self)
        self.sb_delegate = SidebarPlaylistDelegate(skin, self)
        self.sb_list_view = QListView()
        self.sb_list_view.setModel(self.sb_model)
        self.sb_list_view.setItemDelegate(self.sb_delegate)
        self.sb_list_view.setUniformItemSizes(True)
        self.sb_list_view.setMouseTracking(True)
        self.sb_list_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sb_list_view.clicked.connect(self._on_sidebar_playlist_clicked)
        sb_lay.addWidget(self.sb_list_view, 1)
        ws_lay.addWidget(self.sidebar)

        self.stack = QStackedWidget()
        ws_lay.addWidget(self.stack, 1)

        # Páginas 0 & 1: Home / Explore
        self.home_scroll, self.home_container, self.home_layout = _make_scroll_page()
        self.stack.addWidget(self.home_scroll)
        self.explore_scroll, self.explore_container, self.explore_layout = _make_scroll_page()
        self.stack.addWidget(self.explore_scroll)

        # Página 2: AI DJ
        self.ai_dj_page = QWidget()
        dj_page_lay = QHBoxLayout(self.ai_dj_page)
        dj_page_lay.setContentsMargins(8, 8, 8, 8)
        self.dj_console = DJConsoleWidget(
            skin,
            initial_volume=self._volume,
            initial_dj_volume=self._dj_volume,
            initial_eq_enabled=initial_eq_enabled,
            initial_eq_gains=initial_eq_gains,
        )
        self.dj_console.setMaximumWidth(620)
        dj_page_lay.addStretch(1)
        dj_page_lay.addWidget(self.dj_console, 4)
        dj_page_lay.addStretch(1)
        self.stack.addWidget(self.ai_dj_page)

        # Página 3: Collection
        self.collection_page = QWidget()
        col_lay = QVBoxLayout(self.collection_page)
        col_lay.setContentsMargins(20, 14, 20, 14)
        col_lay.setSpacing(10)

        col_tabs = QHBoxLayout()
        col_tabs.setSpacing(6)
        self.collection_tab_buttons: dict[str, QPushButton] = {}
        self._collection_tab_keys: dict[str, str] = dict(_COLLECTION_TABS)
        for cid, key in _COLLECTION_TABS:
            tb_btn = make_button(tr(key), slot=lambda _=False, x=cid: self._switch_collection_tab(x))
            col_tabs.addWidget(tb_btn)
            self.collection_tab_buttons[cid] = tb_btn
        col_tabs.addStretch(1)
        col_lay.addLayout(col_tabs)

        self.col_title_lbl = QLabel(tr("collection.title"))
        self.col_title_lbl.setObjectName("SectionTitle")
        col_lay.addWidget(self.col_title_lbl)

        self.col_inner_stack = QStackedWidget()
        self.col_cards_model = CardListModel(self.covers, parent=self)
        self.col_cards_delegate = CardItemDelegate(skin, self)
        self.col_cards_view = QListView()
        self.col_cards_view.setViewMode(QListView.ViewMode.IconMode)
        self.col_cards_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.col_cards_view.setMovement(QListView.Movement.Static)
        self.col_cards_view.setWrapping(True)
        self.col_cards_view.setUniformItemSizes(True)
        self.col_cards_view.setSpacing(8)
        self.col_cards_view.setMouseTracking(True)
        self.col_cards_view.setModel(self.col_cards_model)
        self.col_cards_view.setItemDelegate(self.col_cards_delegate)
        self.col_cards_view.clicked.connect(self._on_collection_card_clicked)
        self.col_inner_stack.addWidget(self.col_cards_view)

        self.col_tracks_model = TrackTableModel(skin, self)
        self.col_tracks_view = self._make_track_table(self.col_tracks_model)
        self.col_tracks_view.clicked.connect(
            lambda idx: self._play_from_table(self.col_tracks_model, idx, tr("collection.favorites_sub"))
        )
        self.col_inner_stack.addWidget(self.col_tracks_view)
        col_lay.addWidget(self.col_inner_stack, 1)
        self.stack.addWidget(self.collection_page)

        # Página 4: Detail View
        self.detail_page = QWidget()
        det_lay = QVBoxLayout(self.detail_page)
        det_lay.setContentsMargins(20, 14, 20, 14)
        det_lay.setSpacing(10)

        self.det_hdr = QFrame()
        self.det_hdr.setObjectName("DetailHeader")
        dh_lay = QHBoxLayout(self.det_hdr)
        dh_lay.setContentsMargins(12, 12, 12, 12)
        dh_lay.setSpacing(12)
        self.det_cover = QLabel("♪")
        self.det_cover.setObjectName("CoverFallback")
        self.det_cover.setFixedSize(96, 96)
        self.det_cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dh_lay.addWidget(self.det_cover)

        det_meta = QVBoxLayout()
        det_meta.setSpacing(4)
        self.det_title_lbl = QLabel(tr("detail.title_default"))
        self.det_title_lbl.setObjectName("PageTitle")
        self.det_title_lbl.setWordWrap(True)
        self.det_sub_lbl = QLabel("")
        self.det_sub_lbl.setObjectName("MutedLabel")
        self.det_play_all_btn = make_button(tr("detail.play_all"), slot=self._play_all_detail)
        self.det_play_all_btn.setProperty("active", "true")
        det_meta.addWidget(self.det_title_lbl)
        det_meta.addWidget(self.det_sub_lbl)
        det_meta.addWidget(self.det_play_all_btn, 0, Qt.AlignmentFlag.AlignLeft)
        det_meta.addStretch(1)
        dh_lay.addLayout(det_meta, 1)
        det_lay.addWidget(self.det_hdr)

        self.det_tracks_model = TrackTableModel(skin, self)
        self.det_tracks_view = self._make_track_table(self.det_tracks_model)
        self.det_tracks_view.clicked.connect(lambda idx: self._play_from_table(self.det_tracks_model, idx, self._detail_title))
        det_lay.addWidget(self.det_tracks_view, 1)
        self.stack.addWidget(self.detail_page)

        # Página 5: Message / Loading / OAuth
        self.msg_page = QWidget()
        msg_lay = QVBoxLayout(self.msg_page)
        self.msg_label = QLabel(tr("settings.stats_connecting"))
        self.msg_label.setObjectName("MutedLabel")
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setWordWrap(True)
        msg_lay.addWidget(self.msg_label, 1)
        self.stack.addWidget(self.msg_page)

        # Página 6: Configuración integrada
        self.settings_view = SettingsViewWidget(
            self,
            skin,
            initial_eq_enabled=initial_eq_enabled,
            initial_eq_gains=initial_eq_gains,
            initial_custom_voices=initial_custom_voices,
            parent=self,
        )
        self.stack.addWidget(self.settings_view)
        root_lay.addWidget(self.workspace, 1)

    def _build_bottom_bar(self, root_lay: QVBoxLayout, skin: Skin) -> None:
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("BottomBar")
        self.bottom_bar.setFixedHeight(84)
        bb = QHBoxLayout(self.bottom_bar)
        bb.setContentsMargins(10, 6, 10, 6)
        bb.setSpacing(10)

        # Izquierda: carátula + título/artista + calidad + ♥ / ✖
        bb_left = QHBoxLayout()
        bb_left.setSpacing(8)
        self.bb_cover = QLabel("♪")
        self.bb_cover.setObjectName("CoverFallback")
        self.bb_cover.setFixedSize(54, 54)
        self.bb_cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bb_left.addWidget(self.bb_cover)

        bb_meta = QVBoxLayout()
        bb_meta.setSpacing(2)
        self.bb_title = QLabel("TIDALFAST AI DJ")
        self.bb_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.bb_artist = QLabel(tr("bar.idle_subtitle"))
        self.bb_artist.setObjectName("MutedLabel")
        self.bb_artist.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        qual_row = QHBoxLayout()
        qual_row.setSpacing(6)
        self.bb_quality = QLabel("HI-RES")
        self.bb_quality.setObjectName("LcdBadgeAccent")
        qual_row.addWidget(self.bb_quality)
        qual_row.addStretch(1)
        bb_meta.addWidget(self.bb_title)
        bb_meta.addWidget(self.bb_artist)
        bb_meta.addLayout(qual_row)
        bb_left.addLayout(bb_meta, 1)

        self.bb_btn_nope = make_button("✖", obj_name="DangerButton")
        self.bb_btn_like = make_button("♥", obj_name="AccentButton")
        bb_left.addWidget(self.bb_btn_nope)
        bb_left.addWidget(self.bb_btn_like)
        bb.addLayout(bb_left, 3)

        # Centro: Transporte + Seekbar
        bb_center = QVBoxLayout()
        bb_center.setSpacing(4)
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(4)
        ctrl_row.addStretch(1)
        self.bb_btn_prev = make_button("|<")
        self.bb_btn_play = make_button("▶")
        self.bb_btn_stop = make_button("■")
        self.bb_btn_next = make_button(">|")
        self.bb_btn_vibe = make_button(tr("bar.start_dj"), obj_name="AccentButton")
        for b in (self.bb_btn_prev, self.bb_btn_play, self.bb_btn_stop, self.bb_btn_next, self.bb_btn_vibe):
            ctrl_row.addWidget(b)
        ctrl_row.addStretch(1)
        bb_center.addLayout(ctrl_row)

        seek_row = QHBoxLayout()
        seek_row.setSpacing(6)
        self.bb_pos_lbl = QLabel("00:00")
        self.bb_pos_lbl.setObjectName("MutedLabel")
        self.bb_seek_slider = RetroSliderWidget(skin, minimum=0.0, maximum=100.0, value=0.0, is_seek=True)
        self.bb_dur_lbl = QLabel("00:00")
        self.bb_dur_lbl.setObjectName("MutedLabel")
        seek_row.addWidget(self.bb_pos_lbl)
        seek_row.addWidget(self.bb_seek_slider, 1)
        seek_row.addWidget(self.bb_dur_lbl)
        bb_center.addLayout(seek_row)
        bb.addLayout(bb_center, 5)

        # Derecha: Controles DJ/WASAPI + Volúmenes
        bb_right = QVBoxLayout()
        bb_right.setSpacing(5)
        rt_top = QHBoxLayout()
        rt_top.setSpacing(6)
        self.bb_btn_auto = make_button(tr("bar.dj_on"))
        self.bb_btn_auto.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.bb_btn_auto.setMinimumWidth(72)
        self.bb_btn_speak = make_button("🎙")
        self.bb_btn_speak.setFixedWidth(40)
        self.bb_out_btn = QToolButton()
        self.bb_out_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.bb_out_btn.setIconSize(QSize(13, 13))
        self.bb_out_btn.setIcon(make_speaker_icon(skin.button_fg, size=13, exclusive=False))
        self.bb_out_btn.setText(tr("bar.wasapi_short"))
        self.bb_out_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.bb_out_btn.setMinimumWidth(96)
        self.bb_out_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.bb_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bb_out_menu = QMenu(self.bb_out_btn)
        self.bb_out_btn.setMenu(self.bb_out_menu)
        rt_top.addWidget(self.bb_btn_auto, 1)
        rt_top.addWidget(self.bb_btn_speak, 0)
        rt_top.addWidget(self.bb_out_btn, 1)
        bb_right.addLayout(rt_top)

        vol_row = QHBoxLayout()
        vol_row.setSpacing(6)
        self.bb_mus_lbl, self.bb_mus_slider = self._make_bb_vol("MUS", self._volume, "MutedLabel", 64, skin)
        self.bb_dj_lbl, self.bb_dj_slider = self._make_bb_vol("DJ", self._dj_volume, "AccentLabel", 54, skin)
        vol_row.addWidget(self.bb_mus_lbl)
        vol_row.addWidget(self.bb_mus_slider, 1)
        vol_row.addWidget(self.bb_dj_lbl)
        vol_row.addWidget(self.bb_dj_slider, 1)
        bb_right.addLayout(vol_row)
        bb.addLayout(bb_right, 4)
        root_lay.addWidget(self.bottom_bar)

    @staticmethod
    def _make_bb_vol(prefix: str, val: float, obj: str, lbl_w: int, skin: Skin) -> tuple[QLabel, RetroSliderWidget]:
        lbl = QLabel(f"{prefix} {int(round(val))}%")
        lbl.setObjectName(obj)
        lbl.setFixedWidth(lbl_w)
        sld = RetroSliderWidget(skin, minimum=0.0, maximum=100.0, value=val)
        sld.setMinimumWidth(72)
        return lbl, sld

    def _make_track_table(self, model: TrackTableModel) -> QTableView:
        tv = QTableView()
        tv.setModel(model)
        tv.setAlternatingRowColors(True)
        tv.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tv.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tv.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tv.setShowGrid(False)
        tv.verticalHeader().setVisible(False)
        tv.verticalHeader().setDefaultSectionSize(32)
        hdr = tv.horizontalHeader()
        for col, mode in (
            (0, QHeaderView.ResizeMode.Fixed),
            (1, QHeaderView.ResizeMode.Stretch),
            (2, QHeaderView.ResizeMode.Stretch),
            (3, QHeaderView.ResizeMode.Fixed),
            (4, QHeaderView.ResizeMode.Fixed),
        ):
            hdr.setSectionResizeMode(col, mode)
        tv.setColumnWidth(0, 42)
        tv.setColumnWidth(3, 54)
        tv.setColumnWidth(4, 68)
        return tv

    def _wire_controls(self) -> None:
        dc = self.dj_console
        dc.cfg_requested.connect(self._open_cfg_window)
        dc.eq_toggled_view.connect(self._open_eq_window)
        dc.mini_full_requested.connect(lambda: self._toggle_full_mini(notify=True))
        dc.zoom_cycled.connect(self._cycle_mini_scale)
        dc.mood_submitted.connect(self.cb.on_mood_submit)
        dc.playlist_jumped.connect(self.cb.on_playlist_jump)

        for btn, slot in (
            (dc.btn_prev, self.cb.on_prev_track),
            (dc.btn_play, self.cb.on_play),
            (dc.btn_pause, self.cb.on_pause),
            (dc.btn_stop, self.cb.on_stop),
            (dc.btn_next, self.cb.on_next_track),
            (dc.btn_start_vibe, self.cb.on_start_or_vibe),
            (dc.btn_like, self.cb.on_like),
            (dc.btn_nope, self.cb.on_dislike),
            (dc.btn_auto_dj, self.cb.on_toggle_auto_dj),
            (dc.btn_mute_dj, self.cb.on_toggle_mute_dj),
            (dc.btn_lock, self.cb.on_toggle_lock_vibe),
            (dc.btn_test_voice, self.cb.on_test_voice),
            (dc.btn_speak, self._handle_speak_now),
            (dc.btn_pl_xp, self.cb.on_like),
            (dc.btn_pl_nope, self.cb.on_dislike),
            (dc.btn_pl_vibe, self.cb.on_change_vibe),
            (dc.btn_pl_stop, self.cb.on_stop),
            (self.bb_btn_prev, self.cb.on_prev_track),
            (self.bb_btn_play, self.cb.on_play_pause),
            (self.bb_btn_stop, self.cb.on_stop),
            (self.bb_btn_next, self.cb.on_next_track),
            (self.bb_btn_vibe, self.cb.on_start_or_vibe),
            (self.bb_btn_like, self.cb.on_like),
            (self.bb_btn_nope, self.cb.on_dislike),
            (self.bb_btn_auto, self.cb.on_toggle_auto_dj),
            (self.bb_btn_speak, self._handle_speak_now),
        ):
            btn.clicked.connect(slot)

        dc.eq_widget.band_committed.connect(self._on_eq_band_from_console)
        dc.eq_widget.preset_selected.connect(self._on_eq_preset_from_console)
        dc.eq_widget.toggled.connect(self._on_eq_toggle_from_console)

        for sl in (self.bb_seek_slider, dc.seek_slider):
            sl.value_changed.connect(self._on_seek_preview)
            sl.drag_finished.connect(self._on_seek_commit)
        for sl in (self.bb_mus_slider, dc.vol_slider):
            sl.value_changed.connect(self._on_mus_vol_changed)
        for sl in (self.bb_dj_slider, dc.dj_vol_slider):
            sl.value_changed.connect(self._on_dj_vol_changed)

        self.bb_out_menu.aboutToShow.connect(self._rebuild_audio_output_menus)
        dc.dj_out_menu.aboutToShow.connect(self._rebuild_audio_output_menus)

    # ------------------------------------------------------------------
    # Bandeja del sistema nativa (QSystemTrayIcon)
    # ------------------------------------------------------------------

    def _setup_tray(self, *, enable_tray: bool) -> None:
        self.tray_icon: Optional[QSystemTrayIcon] = None
        self._tray_actions: dict[str, QAction] = {}
        if not enable_tray or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self._app_icon, self)
        tray.setToolTip(f"{tr('app.title')} v{APP_VERSION}")
        menu = QMenu(self)
        tray_spec: tuple[Optional[tuple[str, Callable[[], None]]], ...] = (
            ("tray.open", self._do_restore_from_tray),
            None,
            ("tray.change_vibe", self.cb.on_change_vibe),
            ("tray.play_pause", self.cb.on_play_pause),
            ("tray.next", self.cb.on_next_track),
            None,
            ("tray.exit", self.quit_application),
        )
        for item in tray_spec:
            if item is None:
                menu.addSeparator()
            else:
                key, slot = item
                act = QAction(tr(key), self)
                act.triggered.connect(slot)
                menu.addAction(act)
                self._tray_actions[key] = act
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray_icon = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._do_restore_from_tray()

    def _on_minimize_clicked(self) -> None:
        """Minimiza normalmente a la barra de tareas (estilo Discord, sin ocultar al tray)."""
        self.showMinimized()

    def hide_to_tray(self) -> None:
        self.dj_console.set_window_visible(False)
        self.hide()

    def _do_restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.dj_console.set_window_visible(True)

    # ------------------------------------------------------------------
    # Ventana sin bordes: arrastre + redimensionado nativo en 8 bordes
    # ------------------------------------------------------------------

    def _edges_at(self, pos: QPoint) -> Qt.Edge:
        if self._maximized or (self._mode == "mini" and self._windowshade):
            return Qt.Edge(0)
        edges = Qt.Edge(0)
        if pos.x() <= RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _update_edge_cursor(self, edges: Qt.Edge) -> None:
        if edges == self._current_edge_cursor:
            return
        self._current_edge_cursor = edges
        left, right = bool(edges & Qt.Edge.LeftEdge), bool(edges & Qt.Edge.RightEdge)
        top, bottom = bool(edges & Qt.Edge.TopEdge), bool(edges & Qt.Edge.BottomEdge)
        if (left and top) or (right and bottom):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif (right and top) or (left and bottom):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif left or right:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif top or bottom:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    @staticmethod
    def _is_interactive_child(widget: QWidget, pos: QPoint) -> bool:
        return isinstance(widget.childAt(pos), (QPushButton, QToolButton, QLineEdit))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._edges_at(event.position().toPoint())
            if edges and self.windowHandle() is not None:
                self.windowHandle().startSystemResize(edges)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._update_edge_cursor(self._edges_at(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._update_edge_cursor(Qt.Edge(0))
        super().leaveEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if isinstance(watched, QWidget) and watched.window() is self:
            etype = event.type()
            if etype == QEvent.Type.MouseMove and isinstance(event, QMouseEvent):
                self._update_edge_cursor(self._edges_at(self.mapFromGlobal(event.globalPosition().toPoint())))
            elif etype == QEvent.Type.Enter:
                self._update_edge_cursor(self._edges_at(self.mapFromGlobal(QCursor.pos())))
            elif etype == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
                if event.button() == Qt.MouseButton.LeftButton:
                    edges = self._edges_at(self.mapFromGlobal(event.globalPosition().toPoint()))
                    if edges and self.windowHandle() is not None:
                        self.windowHandle().startSystemResize(edges)
                        return True
                    pos_local = event.position().toPoint()
                    if watched is getattr(self, "topbar", None):
                        if not self._is_interactive_child(watched, pos_local) and not self._maximized and self.windowHandle() is not None:
                            self.windowHandle().startSystemMove()
                            return True
                    elif watched in getattr(self, "_shade_drag_targets", ()):
                        if (watched is not self.shade_frame or not self._is_interactive_child(watched, pos_local)) and self.windowHandle() is not None:
                            self.windowHandle().startSystemMove()
                            return True
            elif etype == QEvent.Type.MouseButtonDblClick and isinstance(event, QMouseEvent) and event.button() == Qt.MouseButton.LeftButton:
                pos_local = event.position().toPoint()
                if watched is getattr(self, "topbar", None) and not self._is_interactive_child(watched, pos_local):
                    self._toggle_maximize() if self._mode == "full" else self._toggle_windowshade()
                    return True
                if watched in getattr(self, "_shade_drag_targets", ()) and (
                    watched is not self.shade_frame or not self._is_interactive_child(watched, pos_local)
                ):
                    self._toggle_windowshade()
                    return True
            elif watched is self and etype == QEvent.Type.WindowActivate:
                if hasattr(self, "dj_console"):
                    self.dj_console.stage.set_window_active(True)
            elif watched is self and etype in (QEvent.Type.Leave, QEvent.Type.WindowDeactivate):
                self._update_edge_cursor(Qt.Edge(0))
                if etype == QEvent.Type.WindowDeactivate and hasattr(self, "dj_console"):
                    self.dj_console.stage.set_window_active(False)
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        focused = QApplication.focusWidget()
        if isinstance(focused, QLineEdit):
            if event.key() == Qt.Key.Key_Escape:
                focused.clearFocus()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        key = event.key()
        if key == Qt.Key.Key_Escape and self._mode == "mini":
            self._toggle_windowshade()
        elif key == Qt.Key.Key_Space:
            self.cb.on_play_pause()
        elif key == Qt.Key.Key_N:
            self.cb.on_next_track()
        elif key == Qt.Key.Key_D:
            self._handle_speak_now()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def resizeEvent(self, event) -> None:
        self._is_resizing = True
        if event.spontaneous() and hasattr(self, "dj_console"):
            self.dj_console.stage.set_resizing(True)
        self._resize_debounce_timer.start()
        super().resizeEvent(event)
        if self._windowshade and hasattr(self, "shade_lcd"):
            self._update_shade_label()

    def _on_resize_finished(self) -> None:
        self._is_resizing = False
        if hasattr(self, "dj_console"):
            self.dj_console.stage.set_resizing(False)
        if hasattr(self, "root_frame"):
            self.root_frame.update()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "dj_console"):
            if self.isMinimized():
                self.dj_console.set_window_visible(False)
            elif self.isVisible():
                self.dj_console.set_window_visible(True)
        super().changeEvent(event)

    def hideEvent(self, event) -> None:
        self.dj_console.set_window_visible(False)
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.dj_console.set_window_visible(True)

    # ------------------------------------------------------------------
    # Navegación y Renderizado Virtualizado
    # ------------------------------------------------------------------

    def _refresh_nav_styles(self) -> None:
        for nid, btn in self.nav_buttons.items():
            btn.set_active(nid == self._active_nav)

    def _push_current_to_history(self) -> None:
        nav = self._active_nav
        if nav in ("home", "explore", "ai_dj"):
            self._nav_history.append(lambda n=nav: self._on_nav_click(n, record_history=False))
        elif nav == "collection":
            saved_tab = self._collection_tab
            self._nav_history.append(
                lambda t=saved_tab: (setattr(self, "_collection_tab", t), self._on_nav_click("collection", record_history=False))
            )
        elif nav == "settings":
            saved_sec = self.settings_view.active_section()
            self._nav_history.append(
                lambda s=saved_sec: (self._on_nav_click("settings", record_history=False), self.settings_view.select_section(s, refresh=False))
            )

    def _go_back_nav(self) -> None:
        if self._nav_history:
            self._nav_history.pop()()
        else:
            self._on_nav_click("home", record_history=False)

    def _on_nav_click(self, nav_id: str, *, record_history: bool = True) -> None:
        if self._mode == "mini":
            self._toggle_full_mini(notify=True)
        if record_history and nav_id != self._active_nav:
            self._push_current_to_history()
        self._active_nav = nav_id
        self._refresh_nav_styles()

        if nav_id == "ai_dj":
            self._show_center_view("ai_dj")
        elif nav_id == "home":
            self._show_center_view("home")
            if self._home_sections:
                self._render_home_view()
            else:
                self._on_center_message(tr("home.loading"))
                self.cb.on_load_home()
        elif nav_id == "explore":
            self._show_center_view("explore")
            if self._search_result_state is not None:
                self._render_search_view(*self._search_result_state)
            else:
                self._on_center_message(tr("explore.hint"))
        elif nav_id == "collection":
            self._show_center_view("collection")
            self._refresh_collection_tabs()
            self._on_center_message(tr("collection.loading"))
            self.cb.on_load_collection(self._collection_tab)
        elif nav_id == "settings":
            self._show_center_view("settings")
            self.settings_view.refresh_from_snapshot()
            if self.settings_view.active_section() == "cache":
                self.settings_view.refresh_cache_stats()

    def open_settings(self, section: str = "account") -> None:
        if self._mode == "mini":
            self._toggle_full_mini(notify=True)
        if self._active_nav != "settings":
            self._on_nav_click("settings")
        self.settings_view.select_section(section)

    def _show_center_view(self, view: str) -> None:
        self._active_nav = view
        self._refresh_nav_styles()
        self.stack.setCurrentIndex(_VIEW_INDEX.get(view, 0))

    def _on_sidebar_playlist_clicked(self, index: QModelIndex) -> None:
        pl = self.sb_model.playlist_at(index.row())
        if pl is None:
            return
        self._push_current_to_history()
        self._show_center_view("detail")
        self._on_center_message(tr("detail.opening_playlist", title=pl.title))
        self.cb.on_open_playlist(pl)

    def _clear_layout(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                sub = item.layout()
                while sub.count():
                    si = sub.takeAt(0)
                    if si.widget() is not None:
                        si.widget().deleteLater()

    def _make_cards_listview(self, kind: str, items: list[Any], *, max_rows: Optional[int] = 1) -> _AdaptiveCardListView:
        model = CardListModel(self.covers, cover_size=128, parent=self)
        model.set_items(kind, items)
        lv = _AdaptiveCardListView(self)
        lv.setModel(model)
        lv.setItemDelegate(CardItemDelegate(self.skins.active_skin, self))
        lv.set_max_rows(max_rows)
        lv.clicked.connect(lambda idx, m=model: self._on_card_clicked(m, idx))
        return lv

    def _on_card_clicked(self, model: CardListModel, index: QModelIndex) -> None:
        item = model.item_at(index.row())
        kind = model.kind()
        if item is None:
            return
        self._push_current_to_history()
        dispatch = {
            "albums": (AlbumSummary, self.cb.on_open_album),
            "mixes": (MixSummary, self.cb.on_open_mix),
            "playlists": (PlaylistSummary, self.cb.on_open_playlist),
        }
        entry = dispatch.get(kind)
        if entry is not None and isinstance(item, entry[0]):
            self._on_center_message(tr("detail.opening_item", title=item.title))
            entry[1](item)

    def _add_track_section(
        self,
        layout: QVBoxLayout,
        container: QWidget,
        tracks: list[TrackMetadata],
        source_title: str,
        *,
        limit: int,
        max_h: int,
    ) -> None:
        sliced = tracks[:limit]
        t_model = TrackTableModel(self.skins.active_skin, container)
        t_model.set_tracks(sliced)
        tv = self._make_track_table(t_model)
        tv.setFixedHeight(min(max_h, max(120, len(sliced) * 32 + 30)))
        tv.clicked.connect(lambda idx, m=t_model, st=source_title: self._play_from_table(m, idx, st))
        layout.addWidget(tv)

    def _render_home_view(self) -> None:
        self._clear_layout(self.home_layout)
        top_row = QHBoxLayout()
        lbl_top = QLabel(tr("home.title"))
        lbl_top.setObjectName("PageTitle")
        btn_refresh = make_button(tr("home.refresh"))
        btn_refresh.clicked.connect(lambda _=False, b=btn_refresh: self._on_refresh_home_clicked(b))
        btn_dj = make_button(tr("home.open_ai_dj"), obj_name="AccentButton", slot=lambda: self._on_nav_click("ai_dj"))
        top_row.addWidget(lbl_top)
        top_row.addStretch(1)
        top_row.addWidget(btn_refresh)
        top_row.addWidget(btn_dj)
        self.home_layout.addLayout(top_row)

        if not self._home_sections:
            empty = QLabel(tr("home.empty"))
            empty.setObjectName("MutedLabel")
            self.home_layout.addWidget(empty)
            self.home_layout.addStretch(1)
            return

        for section in self._home_sections:
            sec_title = localize_home_title(section.title)
            hdr = QLabel(sec_title)
            hdr.setObjectName("SectionTitle")
            self.home_layout.addWidget(hdr)
            if section.kind == "tracks":
                self._add_track_section(self.home_layout, self.home_container, section.items, sec_title, limit=12, max_h=320)
            else:
                self.home_layout.addWidget(self._make_cards_listview(section.kind, section.items, max_rows=2))
        self.home_layout.addStretch(1)

    def _render_search_view(self, query: str, result: SearchCatalogResult) -> None:
        self._clear_layout(self.explore_layout)
        hdr = QLabel(tr("explore.results_for", query=query))
        hdr.setObjectName("PageTitle")
        self.explore_layout.addWidget(hdr)

        def _add_hdr(key: str) -> None:
            lbl = QLabel(tr(key))
            lbl.setObjectName("AccentLabel")
            self.explore_layout.addWidget(lbl)

        if result.tracks:
            _add_hdr("explore.tracks")
            self._add_track_section(
                self.explore_layout, self.explore_container, result.tracks, tr("explore.search_source", query=query), limit=15, max_h=340
            )
        if result.albums:
            _add_hdr("explore.albums")
            self.explore_layout.addWidget(self._make_cards_listview("albums", result.albums, max_rows=2))
        if result.playlists:
            _add_hdr("explore.playlists")
            self.explore_layout.addWidget(self._make_cards_listview("playlists", result.playlists, max_rows=2))
        if result.artists:
            _add_hdr("explore.artists")
            ar_row = QHBoxLayout()
            ar_row.setSpacing(6)
            for ar in result.artists[:8]:
                ar_row.addWidget(make_button(f"👤 {_clip(ar.name, 18)}", slot=lambda _=False, x=ar: self._open_artist(x)))
            ar_row.addStretch(1)
            self.explore_layout.addLayout(ar_row)
        self.explore_layout.addStretch(1)

    def _on_refresh_home_clicked(self, btn: QPushButton) -> None:
        btn.setEnabled(False)
        btn.setText(tr("home.refreshing"))
        (self.cb.on_refresh_home or self.cb.on_load_home)()

    def _open_artist(self, artist: ArtistSummary) -> None:
        self._push_current_to_history()
        self._on_center_message(tr("detail.loading_artist", artist=artist.name))
        self.cb.on_open_artist(artist)

    def _refresh_collection_tabs(self) -> None:
        for cid, btn in self.collection_tab_buttons.items():
            set_widget_active(btn, cid == self._collection_tab)

    def _switch_collection_tab(self, tab_id: str) -> None:
        self._collection_tab = tab_id
        self._refresh_collection_tabs()
        self._on_center_message(tr("collection.loading_short"))
        self.cb.on_load_collection(tab_id)

    def _on_collection_card_clicked(self, index: QModelIndex) -> None:
        self._on_card_clicked(self.col_cards_model, index)

    def _play_from_table(self, model: TrackTableModel, index: QModelIndex, source_title: str) -> None:
        track = model.track_at(index.row())
        if track is not None:
            self.cb.on_play_track_from_list(track, model.tracks(), source_title)

    def _play_all_detail(self) -> None:
        if self._detail_tracks:
            self.cb.on_play_track_from_list(self._detail_tracks[0], self._detail_tracks, self._detail_title)

    def _submit_search(self) -> None:
        q = self.search_entry.text().strip()
        if q:
            self.search_entry.clearFocus()
            self._push_current_to_history()
            self._show_center_view("explore")
            self._on_center_message(tr("explore.searching", query=q))
            self.cb.on_search(q)

    # ------------------------------------------------------------------
    # Slots conectados al Bridge
    # ------------------------------------------------------------------

    def _on_dj_state(self, state: str, message: str) -> None:
        self._dj_state = state
        self._session_active = state not in ("idle", "error")
        self.dj_console._has_custom_status = True
        self.dj_console.status_lcd.setText(f"[{state.upper()}] {message[:44]}")
        self.dj_console.stage.set_playback(dj_state=state, is_paused=self._is_paused, position=self._position)
        self._refresh_toggle_styles()

    def _on_script(self, script: str) -> None:
        self.dj_console._has_custom_script = True
        self.dj_console.script_box.setText(f": {script}")

    def _on_track_info(self, artist: str, title: str, quality_label: str, vibe_tag: str) -> None:
        self._has_custom_track = True
        self.dj_console.set_track_text(artist, title)
        if vibe_tag:
            self.dj_console._has_custom_tag = True
            self.dj_console.lbl_tag.setText(vibe_tag[:14])
        self.dj_console.lbl_quality.setText(quality_label[:16])
        self.bb_title.setText(_clip(title, 48))
        self.bb_artist.setText(_clip(artist, 48))
        self.bb_quality.setText(quality_label)
        self._update_shade_label()

    def _on_cover_url(self, cover_url: object) -> None:
        url = cover_url if isinstance(cover_url, str) and cover_url else None
        self._active_cover_url = url
        self.dj_console.set_cover_pixmap(None)
        self.bb_cover.setPixmap(QPixmap())
        self.bb_cover.setText("♪")
        if not url:
            return
        self.covers.request(url, 64, lambda pix, target=url: self._apply_dj_cover(pix, target))
        self.covers.request(url, 54, lambda pix, target=url: self._apply_bar_cover(pix, target))

    def _apply_dj_cover(self, pix: QPixmap, target_url: str) -> None:
        if self._active_cover_url == target_url:
            self.dj_console.set_cover_pixmap(pix)

    def _apply_bar_cover(self, pix: QPixmap, target_url: str) -> None:
        if self._active_cover_url == target_url:
            self.bb_cover.setText("")
            self.bb_cover.setPixmap(_scale_cover(pix, 54))

    def _on_cover_bytes(self, image_bytes: object) -> None:
        self._active_cover_url = None
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            self.dj_console.set_cover_pixmap(None)
            self.bb_cover.setPixmap(QPixmap())
            self.bb_cover.setText("♪")
            return
        pix = QPixmap()
        if pix.loadFromData(bytes(image_bytes)):
            self.dj_console.set_cover_pixmap(pix)
            self.bb_cover.setText("")
            self.bb_cover.setPixmap(_scale_cover(pix, 54))

    def _on_block_playlist(self, rows: object, active_index: int, vibe_tag: str) -> None:
        row_list = list(rows) if isinstance(rows, list) else []
        self.dj_console.lbl_tag.setText(vibe_tag[:14])
        self.dj_console.pl_model.set_block_rows(row_list, active_index)
        if 0 <= active_index < len(row_list):
            idx = self.dj_console.pl_model.index(active_index, 0)
            self.dj_console.pl_view.setCurrentIndex(idx)
            self.dj_console.pl_view.scrollTo(idx)

    def _on_stats(self, stats: object) -> None:
        if not isinstance(stats, dict):
            return
        self._affinity_count = int(stats.get("affinity_count", 0))
        self.dj_console.update_rpg_stats(
            int(stats.get("level", 1)),
            int(stats.get("xp", 0)),
            float(stats.get("level_progress", stats.get("progress", 0.0))),
        )
        self.dj_console.update_counters(self._position, self._duration, self._affinity_count)
        self.settings_view.refresh_stats()

    def _sync_vol_widgets(
        self,
        val: float,
        prefix: str,
        s1: RetroSliderWidget,
        s2: RetroSliderWidget,
        l1: QLabel,
        l2: QLabel,
    ) -> float:
        clamped = max(0.0, min(100.0, float(val)))
        s1.set_value(clamped)
        s2.set_value(clamped)
        txt = f"{prefix} {int(round(clamped))}%"
        l1.setText(txt)
        l2.setText(txt)
        return clamped

    def _on_playback_state(
        self,
        position: float,
        duration: float,
        is_playing: bool,
        is_paused: bool,
        volume: object,
        dj_volume: object,
    ) -> None:
        self._position = float(position)
        self._duration = max(0.0, float(duration))
        state_changed = (is_playing != self._is_playing) or (is_paused != self._is_paused)
        self._is_playing = bool(is_playing)
        self._is_paused = bool(is_paused)

        if volume is not None and not self.bb_mus_slider.is_dragging() and not self.dj_console.vol_slider.is_dragging():
            self._volume = self._sync_vol_widgets(
                float(volume), "MUS", self.bb_mus_slider, self.dj_console.vol_slider, self.bb_mus_lbl, self.dj_console.vol_label
            )

        if dj_volume is not None and not self.bb_dj_slider.is_dragging() and not self.dj_console.dj_vol_slider.is_dragging():
            self._dj_volume = self._sync_vol_widgets(
                float(dj_volume), "DJ", self.bb_dj_slider, self.dj_console.dj_vol_slider, self.bb_dj_lbl, self.dj_console.dj_vol_label
            )
            self.settings_view.sync_dj_volume(self._dj_volume)

        seek_max = max(1.0, self._duration)
        for sl in (self.bb_seek_slider, self.dj_console.seek_slider):
            if not sl.is_dragging():
                sl.set_range(0.0, seek_max)
                sl.set_value(self._position)

        self.bb_pos_lbl.setText(_format_mmss(self._position))
        self.bb_dur_lbl.setText(_format_mmss(self._duration))
        self.dj_console.update_counters(self._position, self._duration, self._affinity_count)
        self.dj_console.stage.set_playback(dj_state=self._dj_state, is_paused=self._is_paused, position=self._position)
        self._update_shade_label()
        if state_changed:
            self._refresh_toggle_styles()

    def _on_dj_muted(self, muted: bool) -> None:
        self._dj_muted = muted
        self._refresh_toggle_styles()

    def _on_auto_dj(self, enabled: bool) -> None:
        self._auto_dj = enabled
        self._refresh_toggle_styles()

    def _on_vibe_locked(self, locked: bool) -> None:
        self._vibe_locked = locked
        self._refresh_toggle_styles()

    def _on_speak_busy(self, busy: bool) -> None:
        self._speak_busy = busy
        self._refresh_toggle_styles()

    def _on_sidebar_playlists(self, playlists: object) -> None:
        if isinstance(playlists, list):
            self.sb_model.set_playlists(playlists)

    def _on_home_sections(self, sections: object) -> None:
        if isinstance(sections, list):
            self._home_sections = list(sections)
            if self._active_nav == "home":
                self._render_home_view()

    def _on_show_track_collection(
        self, title: str, subtitle: str, tracks: object, cover_url: object, nav_mode: str
    ) -> None:
        trk_list = list(tracks) if isinstance(tracks, list) else []
        if nav_mode == "collection":
            self._collection_tracks_title = title
            self._show_center_view("collection")
            self._refresh_collection_tabs()
            self.col_title_lbl.setText(f"{title} ({len(trk_list)})")
            self.col_tracks_model.set_tracks(trk_list)
            self.col_inner_stack.setCurrentIndex(1)
            return

        self._detail_tracks = trk_list
        self._detail_title = title
        self._detail_subtitle = subtitle
        self._show_center_view("detail")
        self.det_title_lbl.setText(title)
        self.det_sub_lbl.setText(tr("detail.tracks_count", subtitle=subtitle, count=len(trk_list)))
        self.det_tracks_model.set_tracks(trk_list)
        self.det_play_all_btn.setVisible(bool(trk_list))
        self.det_cover.setPixmap(QPixmap())
        self.det_cover.setText("♪")
        url = cover_url if isinstance(cover_url, str) and cover_url else (trk_list[0].cover_url if trk_list else None)
        if url:
            self.covers.request(url, 96, self._apply_detail_cover)

    def _apply_detail_cover(self, pix: QPixmap) -> None:
        self.det_cover.setText("")
        self.det_cover.setPixmap(_scale_cover(pix, 96))

    def _on_show_cards_collection(self, title: str, kind: str, items: object) -> None:
        item_list = list(items) if isinstance(items, list) else []
        self._collection_cards_state = (title, kind, item_list)
        self._show_center_view("collection")
        self._refresh_collection_tabs()
        self.col_title_lbl.setText(f"{title} ({len(item_list)})")
        self.col_cards_model.set_items(kind, item_list)
        self.col_inner_stack.setCurrentIndex(0)

    def _on_show_search_results(self, query: str, result: object) -> None:
        if isinstance(result, SearchCatalogResult):
            self._search_result_state = (query, result)
            self._show_center_view("explore")
            self._render_search_view(query, result)

    def _on_center_message(self, message: str) -> None:
        self.msg_label.setText(message)
        self.stack.setCurrentIndex(5)

    def _on_audio_output_state(self, device_id: str, exclusive: bool) -> None:
        self._active_audio_device = (device_id or "auto").strip() or "auto"
        self._wasapi_exclusive = bool(exclusive)
        self.bb_out_btn.setText(tr("bar.wasapi_excl_short") if self._wasapi_exclusive else tr("bar.wasapi_short"))
        self.dj_console.dj_out_btn.setText(tr("bar.wasapi_excl_short") if self._wasapi_exclusive else tr("bar.out_short"))
        skin = self.skins.active_skin
        out_color = skin.button_active_fg if self._wasapi_exclusive else skin.button_fg
        self.bb_out_btn.setIcon(make_speaker_icon(out_color, size=13, exclusive=self._wasapi_exclusive))
        self.dj_console.refresh_out_icon(self._wasapi_exclusive)
        for b in (self.bb_out_btn, self.dj_console.dj_out_btn):
            set_widget_active(b, self._wasapi_exclusive)
        self.settings_view.sync_audio_output(self._active_audio_device, self._wasapi_exclusive)

    def _on_active_voice(self, voice_id: str) -> None:
        self._active_voice = voice_id
        self.settings_view.sync_voice(voice_id)

    def _compute_quality_badge(self) -> tuple[str, str]:
        short, _ = localize_quality_option(self._active_quality)
        badge = "HI-RES" if "HI_RES" in self._active_quality else ("CD" if "LOSSLESS" in self._active_quality else short)
        return short, badge

    def _on_active_quality(self, quality_id: str) -> None:
        self._active_quality = (quality_id or "HI_RES_LOSSLESS").strip().upper()
        short, badge = self._compute_quality_badge()
        self.dj_console.dj_quality_btn.setText(f"{short} ▾")
        if not self._is_playing:
            self.bb_quality.setText(badge)
        self.settings_view.sync_quality(self._active_quality)

    def _on_ai_model(self, model_label: str) -> None:
        self.dj_console.set_ai_model_label(model_label)
        self.settings_view.refresh_stats()

    # ------------------------------------------------------------------
    # Acciones de UI, Skins, Modos Full/Mini/Windowshade y CFG
    # ------------------------------------------------------------------

    def _refresh_toggle_styles(self) -> None:
        vibe_txt = tr("bar.change_vibe") if self._session_active else tr("bar.start_dj")
        for b in (self.dj_console.btn_start_vibe, self.bb_btn_vibe):
            b.setText(vibe_txt)
            set_widget_active(b, self._session_active)

        playing_now = self._is_playing and not self._is_paused
        set_widget_active(self.dj_console.btn_play, playing_now)
        set_widget_active(self.dj_console.btn_pause, self._is_paused)
        for b in (self.bb_btn_play, self.shade_btn_play):
            b.setText("||" if playing_now else "▶")
            set_widget_active(b, playing_now)

        auto_txt = tr("bar.dj_on") if self._auto_dj else tr("bar.no_dj")
        for b in (self.dj_console.btn_auto_dj, self.bb_btn_auto):
            b.setText(auto_txt)
            set_widget_active(b, self._auto_dj)

        mute_btn = self.dj_console.btn_mute_dj
        mute_btn.setText(tr("dj.btn_mute") if self._dj_muted else tr("dj.btn_voice"))
        target_obj = "DangerButton" if self._dj_muted else "AccentButton"
        if mute_btn.objectName() != target_obj or mute_btn.property("active") != "true":
            mute_btn.setObjectName(target_obj)
            mute_btn.setProperty("active", "true")
            mute_btn.style().unpolish(mute_btn)
            mute_btn.style().polish(mute_btn)

        set_widget_active(self.dj_console.btn_lock, self._vibe_locked)
        self.logo_widget.set_state(self._dj_state, self._auto_dj)

    def _update_shade_label(self) -> None:
        raw = f"{_format_mmss(self._position)}  {self.dj_console._track_artist} — {self.dj_console._track_title}"
        avail_w = max(80, self.shade_lcd.width() - 12)
        self.shade_lcd.setText(self.shade_lcd.fontMetrics().elidedText(raw, Qt.TextElideMode.ElideRight, avail_w))
        self.shade_lcd.setToolTip(raw)

    def _on_seek_preview(self, value: float) -> None:
        self._position = value
        self.bb_pos_lbl.setText(_format_mmss(value))
        self.dj_console.update_counters(value, self._duration, self._affinity_count)

    def _on_seek_commit(self, value: float) -> None:
        self.cb.on_seek(value)

    def _on_mus_vol_changed(self, value: float) -> None:
        self._volume = self._sync_vol_widgets(
            value, "MUS", self.bb_mus_slider, self.dj_console.vol_slider, self.bb_mus_lbl, self.dj_console.vol_label
        )
        self.cb.on_volume_change(self._volume)

    def _on_dj_vol_changed(self, value: float) -> None:
        self._dj_volume = self._sync_vol_widgets(
            value, "DJ", self.bb_dj_slider, self.dj_console.dj_vol_slider, self.bb_dj_lbl, self.dj_console.dj_vol_label
        )
        self.settings_view.sync_dj_volume(self._dj_volume)
        self.cb.on_dj_volume_change(self._dj_volume)

    def _set_dj_vol_from_cfg(self, value: float) -> None:
        self._on_dj_vol_changed(value)

    def _handle_speak_now(self) -> None:
        if not self._speak_busy:
            self.cb.on_speak_now()

    def _toggle_maximize(self) -> None:
        if self._mode == "mini":
            self._toggle_windowshade()
            return
        self._update_edge_cursor(Qt.Edge(0))
        if not self._maximized:
            self._saved_full_geom = self.geometry()
            self._maximized = True
            avail = self.screen().availableGeometry() if self.screen() else None
            self.setGeometry(avail) if avail is not None else self.showMaximized()
            self.btn_max.setText("❐")
        else:
            self._maximized = False
            if self._saved_full_geom is not None:
                self.setGeometry(self._saved_full_geom)
            self.btn_max.setText("□")

    def _sync_mode_labels(self) -> None:
        if self._mode == "mini":
            self.btn_mode_toggle.setText(tr("topbar.mode_full"))
            self.btn_mode_toggle.setToolTip(tr("topbar.mode_to_full_tooltip"))
            self.dj_console.btn_mini_full.setText(tr("topbar.mode_full"))
            self.btn_max.setText("▼" if self._windowshade else "▲")
            self.btn_max.setToolTip(tr("topbar.shade_tooltip"))
        else:
            self.btn_mode_toggle.setText(tr("topbar.mode_mini"))
            self.btn_mode_toggle.setToolTip(tr("topbar.mode_to_mini_tooltip"))
            self.dj_console.btn_mini_full.setText(tr("topbar.mode_mini"))
            self.btn_max.setText("❐" if self._maximized else "□")
            self.btn_max.setToolTip(tr("topbar.maximize_tooltip"))

    def _toggle_full_mini(self, *, notify: bool = True) -> None:
        if self._mode == "full":
            self._saved_full_geom = self.geometry()
            self._maximized = False
            self._mode = "mini"
            self._windowshade = False
            for w in (self.search_frame, self.btn_nav_back, self.sidebar, self.bottom_bar):
                w.setVisible(False)
            self.dj_console.set_mini_mode(True)
            self._show_center_view("ai_dj")
            self._sync_mode_labels()
            self._update_mini_geometry(recenter=True)
        else:
            self._mode = "full"
            self._windowshade = False
            self._mini_scale = 1
            self.dj_console.btn_zoom.setText("1x")
            self.dj_console.apply_scale(1.0)
            self.dj_console.set_mini_mode(False)
            self.shade_frame.setVisible(False)
            for w in (self.topbar, self.workspace, self.search_frame, self.btn_nav_back, self.sidebar, self.bottom_bar):
                w.setVisible(True)
            self._sync_mode_labels()
            self.setMinimumSize(MIN_FULL_WIDTH, MIN_FULL_HEIGHT)
            self.setMaximumSize(16777215, 16777215)
            if self._saved_full_geom is not None:
                self.setGeometry(self._saved_full_geom)
            else:
                self.resize(FULL_WIDTH, FULL_HEIGHT)
            self._show_center_view(self._active_nav if self._active_nav != "detail" else "home")

        self.root_frame.update()
        if notify and self.cb.on_window_mode_change is not None:
            self.cb.on_window_mode_change(self._mode)

    def _toggle_windowshade(self) -> None:
        if self._mode != "mini":
            return
        self._windowshade = not self._windowshade
        self._update_edge_cursor(Qt.Edge(0))
        self.topbar.setVisible(not self._windowshade)
        self.workspace.setVisible(not self._windowshade)
        self.shade_frame.setVisible(self._windowshade)
        self.btn_max.setText("▼" if self._windowshade else "▲")
        self._update_mini_geometry(recenter=False)
        if self._windowshade:
            self._update_shade_label()
        self.root_frame.update()

    def _cycle_mini_scale(self) -> None:
        order = (1, 2, 4)
        self._mini_scale = order[(order.index(self._mini_scale) + 1) % len(order)]
        self.dj_console.btn_zoom.setText(f"{self._mini_scale}x")
        if self._mode == "mini":
            self._update_mini_geometry(recenter=True)

    def _update_mini_geometry(self, *, recenter: bool = False) -> None:
        avail = self.screen().availableGeometry() if self.screen() else None
        sw = avail.width() if avail is not None else 1280
        sh = avail.height() if avail is not None else 720
        s = float(self._mini_scale)
        if self._windowshade:
            eff_w = min(s, (sw - 20) / MINI_WIDTH)
            w, h = max(420, int(round(MINI_WIDTH * eff_w))), WINDOWSHADE_HEIGHT
            self.dj_console.apply_scale(1.0)
            self.setMinimumSize(420, WINDOWSHADE_HEIGHT)
            self.setMaximumSize(16777215, WINDOWSHADE_HEIGHT)
        else:
            base_h = MINI_HEIGHT + (EQ_EXTRA_HEIGHT if self.dj_console.is_eq_visible() else 0)
            eff = min(s, (sw - 20) / MINI_WIDTH, (sh - 40) / max(1, base_h))
            w, h = int(round(MINI_WIDTH * eff)), int(round(base_h * eff))
            self.dj_console.apply_scale(eff)
            self.setMinimumSize(460, 480)
            self.setMaximumSize(16777215, 16777215)
        self.resize(w, h)
        if recenter and avail is not None:
            self.move(avail.x() + max(8, (sw - w) // 2), avail.y() + max(8, (sh - h) // 2))

    def _toggle_eq_in_dj(self) -> None:
        self.dj_console.set_eq_visible(not self.dj_console.is_eq_visible())
        if self._mode == "mini":
            self._update_mini_geometry(recenter=False)
        self._refresh_toggle_styles()

    def _sync_eq_peer(self, src_eq, dst_eq, *, gains=None, enabled=None) -> None:
        dst_eq.sync_state(
            src_eq.gains() if gains is None else gains,
            src_eq.is_enabled() if enabled is None else enabled,
        )

    def _on_eq_band_from_console(self, band: int, gain: float) -> None:
        self._sync_eq_peer(self.dj_console.eq_widget, self.settings_view.eq_widget)
        self.cb.on_eq_band_change(band, gain)

    def _on_eq_preset_from_console(self, gains: tuple[float, ...]) -> None:
        self._sync_eq_peer(self.dj_console.eq_widget, self.settings_view.eq_widget, gains=gains)
        self.cb.on_eq_preset(gains)

    def _on_eq_toggle_from_console(self, enabled: bool) -> None:
        self._sync_eq_peer(self.dj_console.eq_widget, self.settings_view.eq_widget, enabled=enabled)
        self.cb.on_eq_toggle(enabled)

    def _on_eq_band_from_settings(self, band: int, gain: float) -> None:
        self._sync_eq_peer(self.settings_view.eq_widget, self.dj_console.eq_widget)
        self.cb.on_eq_band_change(band, gain)

    def _on_eq_preset_from_settings(self, gains: tuple[float, ...]) -> None:
        self._sync_eq_peer(self.settings_view.eq_widget, self.dj_console.eq_widget, gains=gains)
        self.cb.on_eq_preset(gains)

    def _on_eq_toggle_from_settings(self, enabled: bool) -> None:
        self._sync_eq_peer(self.settings_view.eq_widget, self.dj_console.eq_widget, enabled=enabled)
        self.cb.on_eq_toggle(enabled)

    def _open_eq_window(self) -> None:
        self.open_settings("audio")

    def _open_cfg_window(self) -> None:
        self.open_settings("account")

    # ------------------------------------------------------------------
    # Menús dinámicos (Voz, Calidad, Salida WASAPI, Skins)
    # ------------------------------------------------------------------

    def _select_voice_live(self, voice_id: str) -> None:
        self.set_active_voice_label(voice_id)
        self.cb.on_voice_change(voice_id)

    def _rebuild_quality_menus(self) -> None:
        menu = self.dj_console.dj_quality_menu
        menu.clear()
        for qid, _short, _lbl in AUDIO_QUALITY_OPTIONS:
            _, loc_lbl = localize_quality_option(qid)
            act = menu.addAction(loc_lbl)
            act.triggered.connect(lambda _=False, q=qid: self._select_quality_live(q))

    def _select_quality_live(self, quality_id: str) -> None:
        self.set_active_quality_label(quality_id)
        self.cb.on_quality_change(quality_id, self._reload_on_quality)

    def get_audio_devices(self) -> list[tuple[str, str]]:
        if self.cb.on_list_audio_devices is not None:
            try:
                devs = self.cb.on_list_audio_devices()
                if devs:
                    return devs
            except Exception:
                pass
        return [("auto", tr("bar.wasapi_auto"))]

    def _rebuild_audio_output_menus(self) -> None:
        devices = self.get_audio_devices()
        for menu in (self.bb_out_menu, self.dj_console.dj_out_menu):
            menu.clear()
            act_excl = QAction(tr("bar.wasapi_exclusive_menu"), menu)
            act_excl.setCheckable(True)
            act_excl.setChecked(self._wasapi_exclusive)
            act_excl.toggled.connect(self._on_wasapi_exclusive_toggled)
            menu.addAction(act_excl)
            menu.addSeparator()
            for dev_id, desc in devices:
                mark = "✓ " if dev_id == self._active_audio_device else "   "
                act_d = menu.addAction(f"{mark}{_clip(desc, 44)}")
                act_d.triggered.connect(lambda _=False, d=dev_id: self._select_audio_device_live(d))
            menu.addSeparator()
            act_ref = menu.addAction(tr("bar.wasapi_refresh"))
            act_ref.triggered.connect(self._rebuild_audio_output_menus)

    def _select_audio_device_live(self, device_id: str) -> None:
        self.set_audio_output_state(device_id, self._wasapi_exclusive)
        if self.cb.on_audio_device_change is not None:
            self.cb.on_audio_device_change(device_id)

    def _on_wasapi_exclusive_toggled(self, enabled: bool) -> None:
        self.set_audio_output_state(self._active_audio_device, enabled)
        if self.cb.on_wasapi_exclusive_toggle is not None:
            self.cb.on_wasapi_exclusive_toggle(enabled)

    def _select_skin_live(self, skin_id: str) -> None:
        skin = self.skins.select_skin(skin_id)
        self.apply_skin(skin)
        if self.cb.on_skin_change is not None:
            self.cb.on_skin_change(skin.skin_id, self.skins.custom_bg_image)

    def _reload_skins_folder(self) -> None:
        self.skins.reload_skins()
        self.apply_skin(self.skins.active_skin)

    def _set_bg_opacity_live(self, opacity: Optional[float]) -> None:
        self.skins.set_bg_opacity(opacity)
        self._bg_renderer.clear()
        self.root_frame.update()
        if self.cb.on_bg_opacity_change is not None:
            self.cb.on_bg_opacity_change(opacity)

    def bg_content_rect(self) -> QRect:
        """Devuelve el rectángulo visible útil para pintar `bg_image` en FULL y MINI (vacío en Windowshade)."""
        if self._mode == "mini" and self._windowshade:
            return QRect()
        root_rect = self.root_frame.rect()
        if self.stack.width() > 0 and self.stack.height() > 0:
            tl = self.stack.mapTo(self.root_frame, QPoint(0, 0))
            return QRect(tl, self.stack.size()).intersected(root_rect)
        top_y = self.topbar.height() if self.topbar.isVisible() else 0
        left_x = self.sidebar.width() if (self._mode == "full" and self.sidebar.isVisible()) else 0
        bot_h = self.bottom_bar.height() if (self._mode == "full" and self.bottom_bar.isVisible()) else 0
        return QRect(left_x, top_y, max(0, root_rect.width() - left_x), max(0, root_rect.height() - top_y - bot_h)).intersected(root_rect)

    def bg_render_rect(self) -> Optional[QRect]:
        """Calcula el rectángulo final centrado (`KeepAspectRatio`) de `bg_image` dentro del área visible."""
        content = self.bg_content_rect()
        if not content.isValid() or content.width() <= 0 or content.height() <= 0:
            return None
        pix = self._bg_renderer.get_pixmap(self.skins, content.width(), content.height(), fast=False)
        if pix is None or pix.isNull():
            return None
        return compute_centered_bg_rect(content, pix.size())

    def set_language(self, lang: str, *, notify: bool = True) -> None:
        norm = i18n_set_language(lang)
        if notify and self.cb.on_language_change is not None:
            self.cb.on_language_change(norm)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        """Traduce en vivo toda la ventana principal, menús, modelos y vistas secundarias."""
        self.setWindowTitle(tr("app.title"))
        self.search_entry.setPlaceholderText(tr("topbar.search_placeholder"))
        self._sync_mode_labels()
        self.shade_btn_full.setText(tr("topbar.mode_full"))
        self._update_shade_label()

        for w, key in (
            (self.btn_nav_back, "topbar.back_tooltip"),
            (self.btn_tray, "topbar.minimize_tooltip"),
            (self.btn_close, "topbar.close_tooltip"),
            (self.shade_btn_play, "bar.play_pause_tooltip"),
            (self.shade_btn_next, "bar.next_tooltip"),
            (self.shade_btn_expand, "topbar.shade_tooltip"),
            (self.shade_btn_full, "topbar.mode_to_full_tooltip"),
            (self.shade_btn_close, "topbar.close_tooltip"),
            (self.bb_btn_like, "bar.like_tooltip"),
            (self.bb_btn_nope, "bar.dislike_tooltip"),
            (self.bb_btn_prev, "bar.prev_tooltip"),
            (self.bb_btn_play, "bar.play_pause_tooltip"),
            (self.bb_btn_stop, "bar.stop_tooltip"),
            (self.bb_btn_next, "bar.next_tooltip"),
            (self.bb_btn_auto, "bar.auto_dj_tooltip"),
            (self.bb_btn_speak, "bar.speak_tooltip"),
            (self.bb_out_btn, "bar.out_tooltip"),
        ):
            w.setToolTip(tr(key))

        if self.tray_icon is not None:
            self.tray_icon.setToolTip(f"{tr('app.title')} v{APP_VERSION}")
            for key, act in self._tray_actions.items():
                act.setText(tr(key))

        for nid, key in self._nav_label_keys.items():
            if nid in self.nav_buttons:
                self.nav_buttons[nid].setText(tr(key))
                self.nav_buttons[nid].update()
        self.sb_pl_hdr.setText(tr("sidebar.all_playlists"))
        self.sb_model.retranslate_ui()

        for cid, key in self._collection_tab_keys.items():
            if cid in self.collection_tab_buttons:
                self.collection_tab_buttons[cid].setText(tr(key))
        if self._collection_cards_state is None and not self._collection_tracks_title:
            self.col_title_lbl.setText(tr("collection.title"))
        self.col_cards_model.retranslate_ui()
        self.col_tracks_model.retranslate_ui()

        if not self._detail_title:
            self.det_title_lbl.setText(tr("detail.title_default"))
        elif self._detail_subtitle:
            self.det_sub_lbl.setText(tr("detail.tracks_count", subtitle=self._detail_subtitle, count=len(self._detail_tracks)))
        self.det_play_all_btn.setText(tr("detail.play_all"))
        self.det_tracks_model.retranslate_ui()

        if not self._has_custom_track:
            self.bb_artist.setText(tr("bar.idle_subtitle"))
        self.bb_out_btn.setText(tr("bar.wasapi_excl_short") if self._wasapi_exclusive else tr("bar.wasapi_short"))
        self.dj_console.dj_out_btn.setText(tr("bar.wasapi_excl_short") if self._wasapi_exclusive else tr("bar.out_short"))

        self._rebuild_quality_menus()
        short_q, badge = self._compute_quality_badge()
        self.dj_console.dj_quality_btn.setText(f"{short_q} ▾")
        if not self._is_playing:
            self.bb_quality.setText(badge)

        self.dj_console.retranslate_ui()
        self.settings_view.retranslate_ui()
        self._refresh_toggle_styles()

        if self._home_sections:
            self._render_home_view()
        if self._search_result_state is not None:
            self._render_search_view(*self._search_result_state)

    def _choose_custom_bg(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, tr("dialog.bg_title"), "", tr("dialog.bg_filter"))
        if p:
            skin = self.skins.set_custom_bg_image(p)
            self.apply_skin(skin)
            if self.cb.on_skin_change is not None:
                self.cb.on_skin_change(skin.skin_id, str(p))

    def _clear_custom_bg(self) -> None:
        skin = self.skins.set_custom_bg_image(None)
        self.apply_skin(skin)
        if self.cb.on_skin_change is not None:
            self.cb.on_skin_change(skin.skin_id, "")

    def apply_skin(self, skin: Skin) -> None:
        self._bg_renderer.clear()
        qss = build_stylesheet(skin)
        if qss != self._last_qss:
            self._last_qss = qss
            app = QApplication.instance()
            if app is not None:
                app.setStyleSheet(qss)

        self.search_icon_lbl.setPixmap(make_search_icon(skin.text_muted, size=14).pixmap(14, 14))
        out_color = skin.button_active_fg if self._wasapi_exclusive else skin.button_fg
        self.bb_out_btn.setIcon(make_speaker_icon(out_color, size=13, exclusive=self._wasapi_exclusive))

        for target in (
            self.logo_widget,
            *self.nav_buttons.values(),
            self.bb_seek_slider,
            self.bb_mus_slider,
            self.bb_dj_slider,
            self.sb_delegate,
            self.col_cards_delegate,
            self.col_tracks_model,
            self.det_tracks_model,
            self.dj_console,
            self.settings_view,
        ):
            target.set_skin(skin)

        _enable_styled_bg(
            self.shade_frame,
            self.shade_lcd,
            self.dj_console.marquee_label,
            self.dj_console.status_lcd,
            self.dj_console.script_box,
            self.dj_console.pl_counter_lbl,
            self.dj_console.lbl_ai_model,
            self.dj_console.lbl_lvl_xp,
            self.dj_console.lbl_lvl,
            self.dj_console.lbl_xp,
            self.dj_console.lbl_tag,
        )
        self._refresh_toggle_styles()
        self.root_frame.update()

    def dj_volume(self) -> float:
        return self._dj_volume

    def active_quality(self) -> str:
        return self._active_quality

    def reload_on_quality(self) -> bool:
        return self._reload_on_quality

    def set_reload_on_quality(self, enabled: bool) -> None:
        self._reload_on_quality = bool(enabled)
        if self.cb.on_reload_quality_toggle is not None:
            self.cb.on_reload_quality_toggle(self._reload_on_quality)

    def active_audio_device(self) -> str:
        return self._active_audio_device

    def wasapi_exclusive(self) -> bool:
        return self._wasapi_exclusive

    # ------------------------------------------------------------------
    # Cierre limpio
    # ------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closed:
            event.accept()
            return
        if not self._force_quit and self._close_to_tray and self.tray_icon is not None:
            if not self.tray_icon.isVisible():
                self.tray_icon.show()
            event.ignore()
            self.hide_to_tray()
            return
        self._closed = True
        self._resize_debounce_timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        try:
            self.dj_console.set_window_visible(False)
            self.settings_view.close_resources()
            if self.tray_icon is not None:
                try:
                    self.tray_icon.hide()
                    self.tray_icon.deleteLater()
                except Exception:
                    pass
                self.tray_icon = None
        finally:
            self.covers.close()
            try:
                self.cb.on_close()
            except Exception:
                pass
        event.accept()
