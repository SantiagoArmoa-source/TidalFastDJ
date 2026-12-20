"""Vistas de navegación (Inicio, Explorar/Búsqueda, Colección, Detalle y Mensajes) para PySide6."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListView,
    QMenu,
    QScrollArea,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from i18n import localize_home_title, tr
from skin_manager import Skin
from tidal_engine import SearchCatalogResult, TrackMetadata
from ui.callbacks import _clip
from ui_qt.models import CardItemDelegate, CardListModel, TrackTableModel
from ui_qt.widgets_qt import make_button

if TYPE_CHECKING:
    from ui_qt.main_window import TidalFastQtWindow


def scale_cover(pix: QPixmap, size: int) -> QPixmap:
    return pix.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )


def make_scroll_page() -> tuple[QScrollArea, QWidget, QVBoxLayout]:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    container = QWidget()
    lay = QVBoxLayout(container)
    lay.setContentsMargins(20, 14, 20, 20)
    lay.setSpacing(12)
    scroll.setWidget(container)
    return scroll, container, lay


def clear_layout(layout: QVBoxLayout) -> None:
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


class AdaptiveCardListView(QListView):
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


def make_track_table(model: TrackTableModel) -> QTableView:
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


def make_cards_listview(
    win: "TidalFastQtWindow",
    kind: str,
    items: list[Any],
    *,
    max_rows: Optional[int] = 1,
) -> AdaptiveCardListView:
    model = CardListModel(win.covers, cover_size=128, parent=win)
    model.set_items(kind, items)
    lv = AdaptiveCardListView(win)
    lv.setModel(model)
    lv.setItemDelegate(CardItemDelegate(win.skins.active_skin, win))
    lv.set_max_rows(max_rows)
    lv.clicked.connect(lambda idx, m=model: win._on_card_clicked(m, idx))
    return lv


def attach_track_context_menu(win: "TidalFastQtWindow", tv: QTableView, model: TrackTableModel) -> None:
    """Agrega menú contextual 'Reproducir a continuación' / 'Añadir a la cola' a una tabla de pistas."""
    tv.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def _on_menu(pos: QPoint) -> None:
        idx = tv.indexAt(pos)
        if not idx.isValid():
            return
        track = model.track_at(idx.row())
        if track is None:
            return
        menu = QMenu(tv)
        act_next = menu.addAction(tr("queue.play_next"))
        act_end = menu.addAction(tr("queue.add_to_queue"))
        chosen = menu.exec(tv.viewport().mapToGlobal(pos))
        if chosen is act_next and win.cb.on_queue_next is not None:
            win.cb.on_queue_next(track)
        elif chosen is act_end and win.cb.on_queue_end is not None:
            win.cb.on_queue_end(track)

    tv.customContextMenuRequested.connect(_on_menu)


def add_track_section(
    win: "TidalFastQtWindow",
    layout: QVBoxLayout,
    container: QWidget,
    tracks: list[TrackMetadata],
    source_title: str,
    *,
    limit: int,
    max_h: int,
) -> None:
    sliced = tracks[:limit]
    t_model = TrackTableModel(win.skins.active_skin, container)
    t_model.set_tracks(sliced)
    tv = make_track_table(t_model)
    tv.setFixedHeight(min(max_h, max(120, len(sliced) * 32 + 30)))
    tv.clicked.connect(lambda idx, m=t_model, st=source_title: win._play_from_table(m, idx, st))
    attach_track_context_menu(win, tv, t_model)
    layout.addWidget(tv)


def build_home_and_explore_pages(win: "TidalFastQtWindow") -> None:
    """Construye las páginas desplazables de Inicio (0) y Explorar/Búsqueda (1)."""
    win.home_scroll, win.home_container, win.home_layout = make_scroll_page()
    win.stack.addWidget(win.home_scroll)
    win.explore_scroll, win.explore_container, win.explore_layout = make_scroll_page()
    win.stack.addWidget(win.explore_scroll)


def build_collection_page(
    win: "TidalFastQtWindow",
    skin: Skin,
    collection_tabs: tuple[tuple[str, str], ...],
) -> None:
    """Construye la página de Colección (3) con pestañas, grillas y tabla de favoritos."""
    win.collection_page = QWidget()
    col_lay = QVBoxLayout(win.collection_page)
    col_lay.setContentsMargins(20, 14, 20, 14)
    col_lay.setSpacing(10)

    col_tabs = QHBoxLayout()
    col_tabs.setSpacing(6)
    win.collection_tab_buttons = {}
    win._collection_tab_keys = dict(collection_tabs)
    for cid, key in collection_tabs:
        tb_btn = make_button(tr(key), slot=lambda _=False, x=cid: win._switch_collection_tab(x))
        col_tabs.addWidget(tb_btn)
        win.collection_tab_buttons[cid] = tb_btn
    col_tabs.addStretch(1)
    col_lay.addLayout(col_tabs)

    win.col_title_lbl = QLabel(tr("collection.title"))
    win.col_title_lbl.setObjectName("SectionTitle")
    col_lay.addWidget(win.col_title_lbl)

    win.col_inner_stack = QStackedWidget()
    win.col_cards_model = CardListModel(win.covers, parent=win)
    win.col_cards_delegate = CardItemDelegate(skin, win)
    win.col_cards_view = QListView()
    win.col_cards_view.setViewMode(QListView.ViewMode.IconMode)
    win.col_cards_view.setResizeMode(QListView.ResizeMode.Adjust)
    win.col_cards_view.setMovement(QListView.Movement.Static)
    win.col_cards_view.setWrapping(True)
    win.col_cards_view.setUniformItemSizes(True)
    win.col_cards_view.setSpacing(8)
    win.col_cards_view.setMouseTracking(True)
    win.col_cards_view.setModel(win.col_cards_model)
    win.col_cards_view.setItemDelegate(win.col_cards_delegate)
    win.col_cards_view.clicked.connect(win._on_collection_card_clicked)
    win.col_inner_stack.addWidget(win.col_cards_view)

    win.col_tracks_model = TrackTableModel(skin, win)
    win.col_tracks_view = make_track_table(win.col_tracks_model)
    win.col_tracks_view.clicked.connect(
        lambda idx: win._play_from_table(win.col_tracks_model, idx, tr("collection.favorites_sub"))
    )
    attach_track_context_menu(win, win.col_tracks_view, win.col_tracks_model)
    win.col_inner_stack.addWidget(win.col_tracks_view)
    col_lay.addWidget(win.col_inner_stack, 1)
    win.stack.addWidget(win.collection_page)


def build_detail_page(win: "TidalFastQtWindow", skin: Skin) -> None:
    """Construye la página de Detalle (4) para álbumes, playlists, mixes y artistas."""
    win.detail_page = QWidget()
    det_lay = QVBoxLayout(win.detail_page)
    det_lay.setContentsMargins(20, 14, 20, 14)
    det_lay.setSpacing(10)

    win.det_hdr = QFrame()
    win.det_hdr.setObjectName("DetailHeader")
    dh_lay = QHBoxLayout(win.det_hdr)
    dh_lay.setContentsMargins(12, 12, 12, 12)
    dh_lay.setSpacing(12)
    win.det_cover = QLabel("♪")
    win.det_cover.setObjectName("CoverFallback")
    win.det_cover.setFixedSize(96, 96)
    win.det_cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
    dh_lay.addWidget(win.det_cover)

    det_meta = QVBoxLayout()
    det_meta.setSpacing(4)
    win.det_title_lbl = QLabel(tr("detail.title_default"))
    win.det_title_lbl.setObjectName("PageTitle")
    win.det_title_lbl.setWordWrap(True)
    win.det_sub_lbl = QLabel("")
    win.det_sub_lbl.setObjectName("MutedLabel")
    win.det_play_all_btn = make_button(tr("detail.play_all"), slot=win._play_all_detail)
    win.det_play_all_btn.setProperty("active", "true")
    det_meta.addWidget(win.det_title_lbl)
    det_meta.addWidget(win.det_sub_lbl)
    det_meta.addWidget(win.det_play_all_btn, 0, Qt.AlignmentFlag.AlignLeft)
    det_meta.addStretch(1)
    dh_lay.addLayout(det_meta, 1)
    det_lay.addWidget(win.det_hdr)

    win.det_tracks_model = TrackTableModel(skin, win)
    win.det_tracks_view = make_track_table(win.det_tracks_model)
    win.det_tracks_view.clicked.connect(
        lambda idx: win._play_from_table(win.det_tracks_model, idx, win._detail_title)
    )
    attach_track_context_menu(win, win.det_tracks_view, win.det_tracks_model)
    det_lay.addWidget(win.det_tracks_view, 1)
    win.stack.addWidget(win.detail_page)


def build_message_page(win: "TidalFastQtWindow") -> None:
    """Construye la página de mensajes de estado/carga/OAuth (5)."""
    win.msg_page = QWidget()
    msg_lay = QVBoxLayout(win.msg_page)
    win.msg_label = QLabel(tr("settings.stats_connecting"))
    win.msg_label.setObjectName("MutedLabel")
    win.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    win.msg_label.setWordWrap(True)
    msg_lay.addWidget(win.msg_label, 1)
    win.stack.addWidget(win.msg_page)


def render_home_view(win: "TidalFastQtWindow") -> None:
    clear_layout(win.home_layout)
    top_row = QHBoxLayout()
    lbl_top = QLabel(tr("home.title"))
    lbl_top.setObjectName("PageTitle")
    btn_refresh = make_button(tr("home.refresh"))
    btn_refresh.clicked.connect(lambda _=False, b=btn_refresh: win._on_refresh_home_clicked(b))
    btn_dj = make_button(
        tr("home.open_ai_dj"),
        obj_name="AccentButton",
        slot=lambda: win._on_nav_click("ai_dj"),
    )
    top_row.addWidget(lbl_top)
    top_row.addStretch(1)
    top_row.addWidget(btn_refresh)
    top_row.addWidget(btn_dj)
    win.home_layout.addLayout(top_row)

    if not win._home_sections:
        empty = QLabel(tr("home.empty"))
        empty.setObjectName("MutedLabel")
        win.home_layout.addWidget(empty)
        win.home_layout.addStretch(1)
        return

    for section in win._home_sections:
        sec_title = localize_home_title(section.title)
        hdr = QLabel(sec_title)
        hdr.setObjectName("SectionTitle")
        win.home_layout.addWidget(hdr)
        if section.kind == "tracks":
            add_track_section(win, win.home_layout, win.home_container, section.items, sec_title, limit=12, max_h=320)
        else:
            win.home_layout.addWidget(make_cards_listview(win, section.kind, section.items, max_rows=2))
    win.home_layout.addStretch(1)


def render_search_view(win: "TidalFastQtWindow", query: str, result: SearchCatalogResult) -> None:
    clear_layout(win.explore_layout)
    hdr = QLabel(tr("explore.results_for", query=query))
    hdr.setObjectName("PageTitle")
    win.explore_layout.addWidget(hdr)

    def _add_hdr(key: str) -> None:
        lbl = QLabel(tr(key))
        lbl.setObjectName("AccentLabel")
        win.explore_layout.addWidget(lbl)

    if result.tracks:
        _add_hdr("explore.tracks")
        add_track_section(
            win,
            win.explore_layout,
            win.explore_container,
            result.tracks,
            tr("explore.search_source", query=query),
            limit=15,
            max_h=340,
        )
    if result.albums:
        _add_hdr("explore.albums")
        win.explore_layout.addWidget(make_cards_listview(win, "albums", result.albums, max_rows=2))
    if result.playlists:
        _add_hdr("explore.playlists")
        win.explore_layout.addWidget(make_cards_listview(win, "playlists", result.playlists, max_rows=2))
    if result.artists:
        _add_hdr("explore.artists")
        ar_row = QHBoxLayout()
        ar_row.setSpacing(6)
        for ar in result.artists[:8]:
            ar_row.addWidget(make_button(f"👤 {_clip(ar.name, 18)}", slot=lambda _=False, x=ar: win._open_artist(x)))
        ar_row.addStretch(1)
        win.explore_layout.addLayout(ar_row)
    win.explore_layout.addStretch(1)
