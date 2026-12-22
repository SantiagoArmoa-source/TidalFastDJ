"""Vistas de navegación (Inicio, Explorar/Búsqueda, Colección, Detalle y Mensajes) para PySide6."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QModelIndex, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListView,
    QMenu,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from i18n import localize_home_title, tr
from skin_manager import Skin
from tidal_engine import SearchCatalogResult, TrackMetadata
from ui.callbacks import _clip
from ui_qt.models import CardItemDelegate, CardListModel, TrackTableModel
from ui_qt.widgets_qt import make_button, set_widget_active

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


_ARTIST_SEP: str = ", "


def normalize_track_artists(
    artist_text: str,
    artists: Any = None,
    fallback_artist_id: Optional[int] = None,
) -> tuple[tuple[Optional[int], str], ...]:
    """Normaliza pares `(artist_id, name)` desde tuplas estructuradas o texto plano `'A, B'`."""
    if artists:
        parsed: list[tuple[Optional[int], str]] = []
        for entry in artists:
            if not isinstance(entry, (tuple, list)) or len(entry) < 2:
                continue
            raw_id, raw_name = entry[0], entry[1]
            name = str(raw_name or "").strip()
            if not name:
                continue
            aid: Optional[int] = None
            if raw_id:
                try:
                    aid = int(raw_id)
                except (TypeError, ValueError):
                    aid = None
            parsed.append((aid, name))
        if parsed:
            return tuple(parsed)

    clean = str(artist_text or "").strip()
    if not clean:
        return ()
    parts = [p.strip() for p in clean.split(_ARTIST_SEP) if p.strip()]
    if len(parts) > 1:
        return tuple((None, p) for p in parts)
    aid_fb: Optional[int] = None
    if fallback_artist_id:
        try:
            aid_fb = int(fallback_artist_id)
        except (TypeError, ValueError):
            aid_fb = None
    return ((aid_fb, parts[0]),) if parts else ()


def compute_artist_segments(
    artists: tuple[tuple[Optional[int], str], ...],
    rect: QRect,
    font: QFont,
) -> list[tuple[Optional[int], str, QRect, str, Optional[QRect]]]:
    """Calcula `(artist_id, full_name, seg_rect, drawn_text, sep_rect_before)` dentro de `rect`.

    Nunca devuelve un separador `", "` colgando al final si el siguiente artista no entra.
    """
    if not artists or not rect.isValid() or rect.width() <= 0 or rect.height() <= 0:
        return []
    fm = QFontMetrics(font)
    sep_w = fm.horizontalAdvance(_ARTIST_SEP)
    x = rect.x()
    max_x = rect.x() + rect.width()
    result: list[tuple[Optional[int], str, QRect, str, Optional[QRect]]] = []

    for idx, (aid, full_name) in enumerate(artists):
        name = (full_name or "").strip()
        if not name:
            continue
        sep_rect: Optional[QRect] = None
        seg_x = x
        if result:
            # Solo reservamos el separador si queda espacio real para mostrar algo del siguiente artista
            rem_after_sep = max_x - (x + sep_w)
            if rem_after_sep <= fm.horizontalAdvance("…") + 2:
                break
            sep_rect = QRect(x, rect.y(), sep_w, rect.height())
            seg_x = x + sep_w

        avail_w = max_x - seg_x
        if avail_w <= 0:
            break
        drawn = fm.elidedText(name, Qt.TextElideMode.ElideRight, avail_w)
        if not drawn or (result and drawn == "…"):
            break
        text_w = min(avail_w, fm.horizontalAdvance(drawn))
        seg_rect = QRect(seg_x, rect.y(), max(1, text_w), rect.height())
        result.append((aid, name, seg_rect, drawn, sep_rect))
        x = seg_x + text_w
        if drawn != name or x >= max_x:
            break
    return result


class ClickableArtistLabel(QLabel):
    """Etiqueta de artista clickeable en la barra Now Playing con segmentos por colaborador."""

    clicked = Signal()
    artist_clicked = Signal(int, str)

    def __init__(self, text: str = "", parent: Optional[QWidget] = None, skin: Optional[Skin] = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("ClickableArtistLabel")
        self.setMouseTracking(True)
        self._skin: Optional[Skin] = skin
        self._clickable: bool = False
        self._artists: tuple[tuple[Optional[int], str], ...] = ()
        self._hovered_seg: int = -1
        self._pressed_seg: int = -1
        self.setProperty("clickable", "false")

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self.update()

    def is_clickable(self) -> bool:
        return self._clickable

    def hovered_segment_index(self) -> int:
        return self._hovered_seg

    def set_artists(
        self,
        artist_text: str,
        artists: Any = None,
        fallback_artist_id: Optional[int] = None,
    ) -> None:
        self._artists = normalize_track_artists(artist_text, artists, fallback_artist_id=fallback_artist_id)
        self._hovered_seg = -1
        self._pressed_seg = -1
        self.update()

    def set_clickable(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._clickable == flag:
            return
        self._clickable = flag
        self._hovered_seg = -1
        self._pressed_seg = -1
        self.setProperty("clickable", "true" if flag else "false")
        if not flag:
            self.unsetCursor()
            self.setToolTip("")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def _segments(self) -> list[tuple[Optional[int], str, QRect, str, Optional[QRect]]]:
        if not self._clickable:
            return []
        artists = self._artists or normalize_track_artists(self.text())
        return compute_artist_segments(artists, self.contentsRect(), self.font())

    def _segment_index_at(self, pos: QPoint) -> int:
        for i, (_aid, _name, seg_rect, _drawn, _sep) in enumerate(self._segments()):
            if seg_rect.contains(pos):
                return i
        return -1

    def paintEvent(self, event) -> None:
        if not self._clickable:
            super().paintEvent(event)
            return
        segs = self._segments()
        if not segs:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        try:
            base_color = self.palette().color(QPalette.ColorRole.WindowText)
            if self._skin is not None:
                base_color = QColor(self._skin.text_muted)
                accent_color = QColor(self._skin.accent_color)
            else:
                accent_color = self.palette().color(QPalette.ColorRole.Link)
            base_font = self.font()
            hover_font = QFont(base_font)
            hover_font.setUnderline(True)
            align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

            for i, (_aid, _name, seg_rect, drawn, sep_rect) in enumerate(segs):
                if sep_rect is not None:
                    painter.setFont(base_font)
                    painter.setPen(base_color)
                    painter.drawText(sep_rect, align, _ARTIST_SEP)
                if i == self._hovered_seg:
                    painter.setFont(hover_font)
                    painter.setPen(accent_color)
                else:
                    painter.setFont(base_font)
                    painter.setPen(base_color)
                painter.drawText(seg_rect, align, drawn)
        finally:
            painter.end()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._clickable:
            super().mouseMoveEvent(event)
            return
        pos = event.position().toPoint()
        seg_idx = self._segment_index_at(pos)
        if seg_idx != self._hovered_seg:
            self._hovered_seg = seg_idx
            self.update()
        if seg_idx >= 0:
            segs = self._segments()
            if 0 <= seg_idx < len(segs):
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.setToolTip(tr("table.artist_tooltip", artist=segs[seg_idx][1]))
        else:
            self.unsetCursor()
            self.setToolTip("")
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hovered_seg != -1:
            self._hovered_seg = -1
            self.update()
        self.unsetCursor()
        self.setToolTip("")
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._pressed_seg = -1
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self._pressed_seg = self._segment_index_at(event.position().toPoint())
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        pressed_seg = self._pressed_seg
        self._pressed_seg = -1
        if self._clickable and event.button() == Qt.MouseButton.LeftButton and pressed_seg >= 0:
            pos = event.position().toPoint()
            seg_idx = self._segment_index_at(pos)
            if seg_idx == pressed_seg:
                segs = self._segments()
                if 0 <= seg_idx < len(segs):
                    aid, name = segs[seg_idx][0], segs[seg_idx][1]
                    self.artist_clicked.emit(int(aid) if aid else 0, name)
                    self.clicked.emit()
                    event.accept()
                    return
        super().mouseReleaseEvent(event)


class TrackArtistDelegate(QStyledItemDelegate):
    """Delegado que dibuja y subraya únicamente el segmento de artista bajo el cursor."""

    PAD_X: int = 6

    def __init__(self, skin: Skin, table_view: "TrackTableView", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._skin = skin
        self._table = table_view

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if not index.isValid() or index.column() != TrackTableView.ARTIST_COL:
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        raw_artists = index.data(TrackTableModel.ArtistsRole)
        artists = normalize_track_artists(text, raw_artists)
        text_area = opt.rect.adjusted(self.PAD_X, 0, -self.PAD_X, 0)
        segs = compute_artist_segments(artists, text_area, opt.font)
        if not segs:
            return

        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        base_color = QColor(self._skin.button_active_fg if selected else self._skin.text_muted)
        hover_color = QColor(self._skin.button_active_fg if selected else self._skin.accent_color)
        base_font = QFont(opt.font)
        hover_font = QFont(opt.font)
        hover_font.setUnderline(True)
        hovered_row = self._table.hovered_artist_row()
        hovered_seg = self._table.hovered_artist_segment()
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        painter.save()
        try:
            painter.setClipRect(text_area)
            for i, (_aid, _name, seg_rect, drawn, sep_rect) in enumerate(segs):
                if sep_rect is not None:
                    painter.setFont(base_font)
                    painter.setPen(base_color)
                    painter.drawText(sep_rect, align, _ARTIST_SEP)
                is_hov = (index.row() == hovered_row and i == hovered_seg)
                painter.setFont(hover_font if is_hov else base_font)
                painter.setPen(hover_color if is_hov else base_color)
                painter.drawText(seg_rect, align, drawn)
        finally:
            painter.restore()


class TrackTableView(QTableView):
    """Tabla de pistas con segmentos de `Artista` clickeables sin disparar reproducción."""

    ARTIST_COL: int = 2
    artist_clicked = Signal(int, str)

    def __init__(self, skin: Optional[Skin] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._hovered_artist_row: int = -1
        self._hovered_artist_seg: int = -1
        self._pressed_artist_row: int = -1
        self._pressed_artist_seg: int = -1
        self._artist_click_handled: bool = False
        self._artist_delegate: Optional[TrackArtistDelegate] = None
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        if skin is not None:
            self._artist_delegate = TrackArtistDelegate(skin, self, self)
            self.setItemDelegateForColumn(self.ARTIST_COL, self._artist_delegate)

    def set_skin(self, skin: Skin) -> None:
        if self._artist_delegate is None:
            self._artist_delegate = TrackArtistDelegate(skin, self, self)
            self.setItemDelegateForColumn(self.ARTIST_COL, self._artist_delegate)
        else:
            self._artist_delegate.set_skin(skin)
        self.viewport().update()

    def hovered_artist_row(self) -> int:
        return self._hovered_artist_row

    def hovered_artist_segment(self) -> int:
        return self._hovered_artist_seg

    def was_artist_click(self) -> bool:
        return self._artist_click_handled

    def _artist_segments_for_index(self, index: QModelIndex) -> list[tuple[Optional[int], str, QRect, str, Optional[QRect]]]:
        cell_rect = self.visualRect(index)
        if not cell_rect.isValid():
            return []
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        raw_artists = index.data(TrackTableModel.ArtistsRole)
        model = self.model()
        fallback_aid = None
        if isinstance(model, TrackTableModel):
            track = model.track_at(index.row())
            fallback_aid = getattr(track, "artist_id", None) if track is not None else None
        artists = normalize_track_artists(text, raw_artists, fallback_artist_id=fallback_aid)
        font_val = index.data(Qt.ItemDataRole.FontRole)
        font = font_val if isinstance(font_val, QFont) else self.font()
        pad_x = TrackArtistDelegate.PAD_X
        text_area = cell_rect.adjusted(pad_x, 0, -pad_x, 0)
        return compute_artist_segments(artists, text_area, font)

    def _artist_segment_at(self, pos: QPoint) -> tuple[QModelIndex, int, Optional[int], str]:
        idx = self.indexAt(pos)
        if not idx.isValid() or idx.column() != self.ARTIST_COL:
            return QModelIndex(), -1, None, ""
        for i, (aid, name, seg_rect, _drawn, _sep) in enumerate(self._artist_segments_for_index(idx)):
            if seg_rect.contains(pos):
                return idx, i, aid, name
        return idx, -1, None, ""

    def _artist_text_rect(self, index: QModelIndex) -> QRect:
        """Compatibilidad: devuelve el rectángulo del primer segmento de artista."""
        segs = self._artist_segments_for_index(index)
        return segs[0][2] if segs else QRect()

    def is_artist_link_at(self, pos: QPoint) -> bool:
        _idx, seg_idx, _aid, _name = self._artist_segment_at(pos)
        return seg_idx >= 0

    def _set_hovered_artist(self, row: int, seg: int) -> None:
        if row == self._hovered_artist_row and seg == self._hovered_artist_seg:
            return
        old_row = self._hovered_artist_row
        self._hovered_artist_row = row
        self._hovered_artist_seg = seg
        model = self.model()
        if model is not None:
            if old_row >= 0:
                old_idx = model.index(old_row, self.ARTIST_COL)
                if old_idx.isValid():
                    self.viewport().update(self.visualRect(old_idx))
            if row >= 0 and row != old_row:
                new_idx = model.index(row, self.ARTIST_COL)
                if new_idx.isValid():
                    self.viewport().update(self.visualRect(new_idx))
            elif row >= 0:
                same_idx = model.index(row, self.ARTIST_COL)
                if same_idx.isValid():
                    self.viewport().update(self.visualRect(same_idx))

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        idx, seg_idx, _aid, artist_name = self._artist_segment_at(pos)
        if seg_idx >= 0 and idx.isValid():
            self._set_hovered_artist(idx.row(), seg_idx)
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            if artist_name:
                self.viewport().setToolTip(tr("table.artist_tooltip", artist=artist_name))
        else:
            self._set_hovered_artist(-1, -1)
            self.viewport().unsetCursor()
            self.viewport().setToolTip("")
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._set_hovered_artist(-1, -1)
        self.viewport().unsetCursor()
        self.viewport().setToolTip("")
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._artist_click_handled = False
        self._pressed_artist_row = -1
        self._pressed_artist_seg = -1
        if event.button() == Qt.MouseButton.LeftButton:
            idx, seg_idx, _aid, _name = self._artist_segment_at(event.position().toPoint())
            if seg_idx >= 0 and idx.isValid():
                self._pressed_artist_row = idx.row()
                self._pressed_artist_seg = seg_idx
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        pressed_row = self._pressed_artist_row
        pressed_seg = self._pressed_artist_seg
        self._pressed_artist_row = -1
        self._pressed_artist_seg = -1
        if event.button() == Qt.MouseButton.LeftButton and pressed_row >= 0 and pressed_seg >= 0:
            idx, seg_idx, aid, artist_name = self._artist_segment_at(event.position().toPoint())
            if idx.isValid() and idx.row() == pressed_row and seg_idx == pressed_seg:
                self._artist_click_handled = True
                try:
                    super().mouseReleaseEvent(event)
                finally:
                    self._artist_click_handled = False
                self.artist_clicked.emit(int(aid) if aid else 0, artist_name)
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.is_artist_link_at(event.position().toPoint()):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


def make_track_table(model: TrackTableModel, skin: Optional[Skin] = None) -> TrackTableView:
    eff_skin = skin if skin is not None else getattr(model, "_skin", None)
    tv = TrackTableView(skin=eff_skin)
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
    tv = make_track_table(t_model, skin=win.skins.active_skin)
    tv.setFixedHeight(min(max_h, max(120, len(sliced) * 32 + 30)))
    tv.clicked.connect(lambda idx, m=t_model, st=source_title, t=tv: None if t.was_artist_click() else win._play_from_table(m, idx, st))
    tv.artist_clicked.connect(win._navigate_to_artist)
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
    win.col_tracks_view = make_track_table(win.col_tracks_model, skin=skin)
    win.col_tracks_view.clicked.connect(
        lambda idx: None if win.col_tracks_view.was_artist_click() else win._play_from_table(win.col_tracks_model, idx, tr("collection.favorites_sub"))
    )
    win.col_tracks_view.artist_clicked.connect(win._navigate_to_artist)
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
    win.det_tab_top_tracks_btn = make_button(tr("detail.tab_top_tracks"), slot=lambda: win._switch_detail_tab("tracks"))
    win.det_tab_albums_btn = make_button(tr("detail.tab_albums"), slot=lambda: win._switch_detail_tab("albums"))
    win.det_tab_singles_btn = make_button(tr("detail.tab_singles"), slot=lambda: win._switch_detail_tab("singles"))
    set_widget_active(win.det_tab_top_tracks_btn, True)
    set_widget_active(win.det_tab_albums_btn, False)
    set_widget_active(win.det_tab_singles_btn, False)
    win.det_tab_top_tracks_btn.setVisible(False)
    win.det_tab_albums_btn.setVisible(False)
    win.det_tab_singles_btn.setVisible(False)

    det_actions = QHBoxLayout()
    det_actions.setSpacing(6)
    det_actions.addWidget(win.det_play_all_btn)
    det_actions.addWidget(win.det_tab_top_tracks_btn)
    det_actions.addWidget(win.det_tab_albums_btn)
    det_actions.addWidget(win.det_tab_singles_btn)
    det_actions.addStretch(1)

    det_meta.addWidget(win.det_title_lbl)
    det_meta.addWidget(win.det_sub_lbl)
    det_meta.addLayout(det_actions)
    det_meta.addStretch(1)
    dh_lay.addLayout(det_meta, 1)
    det_lay.addWidget(win.det_hdr)

    win.det_content_stack = QStackedWidget()
    win.det_tracks_model = TrackTableModel(skin, win)
    win.det_tracks_view = make_track_table(win.det_tracks_model, skin=skin)
    win.det_tracks_view.clicked.connect(
        lambda idx: None if win.det_tracks_view.was_artist_click() else win._play_from_table(win.det_tracks_model, idx, win._detail_title)
    )
    win.det_tracks_view.artist_clicked.connect(win._navigate_to_artist)
    attach_track_context_menu(win, win.det_tracks_view, win.det_tracks_model)
    win.det_content_stack.addWidget(win.det_tracks_view)

    def _build_release_grid_page(empty_key: str, click_slot) -> tuple[QWidget, CardListModel, CardItemDelegate, QListView, QLabel]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        model = CardListModel(win.covers, parent=win)
        delegate = CardItemDelegate(skin, win)
        view = QListView()
        view.setViewMode(QListView.ViewMode.IconMode)
        view.setResizeMode(QListView.ResizeMode.Adjust)
        view.setMovement(QListView.Movement.Static)
        view.setWrapping(True)
        view.setUniformItemSizes(True)
        view.setSpacing(8)
        view.setMouseTracking(True)
        view.setModel(model)
        view.setItemDelegate(delegate)
        view.clicked.connect(click_slot)
        lay.addWidget(view, 1)
        empty_lbl = QLabel(tr(empty_key))
        empty_lbl.setObjectName("EmptyStateLabel")
        empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lbl.setVisible(False)
        lay.addWidget(empty_lbl, 0, Qt.AlignmentFlag.AlignCenter)
        return page, model, delegate, view, empty_lbl

    (
        win.det_albums_page,
        win.det_albums_model,
        win.det_albums_delegate,
        win.det_albums_view,
        win.det_albums_empty_lbl,
    ) = _build_release_grid_page("detail.no_albums", win._on_detail_album_clicked)
    win.det_content_stack.addWidget(win.det_albums_page)

    (
        win.det_singles_page,
        win.det_singles_model,
        win.det_singles_delegate,
        win.det_singles_view,
        win.det_singles_empty_lbl,
    ) = _build_release_grid_page("detail.no_singles", win._on_detail_single_clicked)
    win.det_content_stack.addWidget(win.det_singles_page)

    det_lay.addWidget(win.det_content_stack, 1)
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
