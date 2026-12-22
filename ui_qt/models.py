"""Modelos y delegados virtualizados (`QAbstractListModel` / `QAbstractTableModel`) para PySide6."""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import QAbstractListModel, QAbstractTableModel, QModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from i18n import tr
from skin_manager import Skin
from tidal_engine import AlbumSummary, MixSummary, PlaylistSummary, TrackMetadata
from ui_qt.cover_cache_qt import QtCoverArtCache


class CardRoles:
    TitleRole = Qt.ItemDataRole.UserRole + 1
    SubtitleRole = Qt.ItemDataRole.UserRole + 2
    CoverUrlRole = Qt.ItemDataRole.UserRole + 3
    KindRole = Qt.ItemDataRole.UserRole + 4
    PayloadRole = Qt.ItemDataRole.UserRole + 5


def _extract_card_fields(kind: str, item: Any) -> tuple[str, str, Optional[str]]:
    if kind == "albums" and isinstance(item, AlbumSummary):
        return item.title, item.artist, item.cover_url
    if kind == "mixes" and isinstance(item, MixSummary):
        return item.title, item.subtitle or tr("card.mix_fallback"), item.cover_url
    if kind == "playlists" and isinstance(item, PlaylistSummary):
        sub = tr("card.tracks_count", count=item.num_tracks) if item.num_tracks else tr("sidebar.playlist_fallback")
        return item.title, sub, item.cover_url
    return str(getattr(item, "title", "")), str(getattr(item, "subtitle", "")), getattr(item, "cover_url", None)


def _draw_thumbnail(
    painter: QPainter,
    rect: QRect,
    skin: Skin,
    pix: object,
    fallback_char: str,
    fallback_color: str,
    font_size: int,
) -> None:
    if isinstance(pix, QPixmap) and not pix.isNull():
        painter.drawPixmap(rect, pix)
    else:
        painter.fillRect(rect, QColor(skin.lcd_bg))
        painter.setPen(QColor(fallback_color))
        painter.setFont(QFont(skin.font_lcd or "Consolas", font_size, QFont.Weight.Bold))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, fallback_char)


def _draw_elided_line(painter: QPainter, x: int, y: int, width: int, text: str, font: QFont, color: str) -> int:
    painter.setFont(font)
    painter.setPen(QColor(color))
    fm = QFontMetrics(font)
    h = fm.height()
    painter.drawText(
        QRect(x, y, width, h),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        fm.elidedText(text, Qt.TextElideMode.ElideRight, width),
    )
    return h


class _CoveredListModel(QAbstractListModel):
    """Base común para modelos de lista con portadas asíncronas indexadas por URL."""

    def __init__(self, covers: Optional[QtCoverArtCache], cover_size: int, parent: Optional[Any] = None) -> None:
        super().__init__(parent)
        self._covers = covers
        self._cover_size = cover_size
        self._items: list[Any] = []
        self._url_rows: dict[str, list[int]] = {}
        if self._covers is not None:
            self._covers.cover_ready.connect(self._on_cover_ready)

    def _reset_items(self, items: list[Any], url_fn: Callable[[Any], Optional[str]]) -> None:
        self.beginResetModel()
        try:
            self._items = list(items)
            self._url_rows.clear()
            for idx, item in enumerate(self._items):
                url = url_fn(item)
                if url:
                    self._url_rows.setdefault(url, []).append(idx)
        finally:
            self.endResetModel()

    def retranslate_ui(self) -> None:
        if self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0), [CardRoles.SubtitleRole])

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def _on_cover_ready(self, url: str, size: int, _pix: object) -> None:
        if size != self._cover_size:
            return
        for row in self._url_rows.get(url, ()):
            if 0 <= row < len(self._items):
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])


class CardListModel(_CoveredListModel):
    """Modelo virtualizado para tarjetas de álbumes, mixes y playlists."""

    def __init__(self, covers: Optional[QtCoverArtCache] = None, *, cover_size: int = 128, parent: Optional[Any] = None) -> None:
        super().__init__(covers, cover_size, parent)
        self._kind: str = "albums"

    def set_items(self, kind: str, items: list[Any]) -> None:
        self._kind = kind
        self._reset_items(items, lambda it: _extract_card_fields(kind, it)[2])

    def kind(self) -> str:
        return self._kind

    def item_at(self, row: int) -> Any:
        return self._items[row] if 0 <= row < len(self._items) else None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        title, sub, url = _extract_card_fields(self._kind, item)
        if role in (Qt.ItemDataRole.DisplayRole, CardRoles.TitleRole):
            return title
        if role == CardRoles.SubtitleRole:
            return sub
        if role == CardRoles.CoverUrlRole:
            return url
        if role == CardRoles.KindRole:
            return self._kind
        if role == CardRoles.PayloadRole:
            return item
        if role == Qt.ItemDataRole.DecorationRole and self._covers is not None and url:
            return self._covers.request(url, self._cover_size)
        return None


class CardItemDelegate(QStyledItemDelegate):
    """Delegado de alto rendimiento para tarjetas con portada, título y subtítulo."""

    def __init__(self, skin: Skin, parent: Optional[Any] = None) -> None:
        super().__init__(parent)
        self._skin = skin
        self._card_size = QSize(144, 194)

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return self._card_size

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            skin = self._skin
            rect = option.rect.adjusted(4, 4, -4, -4)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            selected = bool(option.state & QStyle.StateFlag.State_Selected)

            painter.fillRect(rect, QColor(skin.button_bg if hovered else skin.panel_bg))
            painter.setPen(QPen(QColor(skin.accent_color if (hovered or selected) else skin.bevel_dark), 1))
            painter.drawRect(rect.adjusted(0, 0, -1, -1))

            cov_size = rect.width() - 12
            cov_rect = QRect(rect.x() + 6, rect.y() + 6, cov_size, cov_size)
            _draw_thumbnail(painter, cov_rect, skin, index.data(Qt.ItemDataRole.DecorationRole), "♪", skin.lcd_dim, 20)

            tx, tw = rect.x() + 6, rect.width() - 12
            ty = cov_rect.bottom() + 6
            th = _draw_elided_line(
                painter, tx, ty, tw, str(index.data(CardRoles.TitleRole) or ""), QFont(skin.font_ui or "Segoe UI", 10, QFont.Weight.Bold), skin.text_fg
            )
            _draw_elided_line(
                painter, tx, ty + th + 2, tw, str(index.data(CardRoles.SubtitleRole) or ""), QFont(skin.font_ui or "Segoe UI", 9), skin.text_muted
            )
        finally:
            painter.restore()


class SidebarPlaylistModel(_CoveredListModel):
    """Modelo virtualizado de playlists del usuario para la barra lateral izquierda."""

    def __init__(self, covers: Optional[QtCoverArtCache] = None, parent: Optional[Any] = None) -> None:
        super().__init__(covers, 28, parent)

    def set_playlists(self, playlists: list[PlaylistSummary]) -> None:
        self._reset_items(playlists, lambda pl: pl.cover_url)

    def playlist_at(self, row: int) -> Optional[PlaylistSummary]:
        return self._items[row] if 0 <= row < len(self._items) else None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        pl: PlaylistSummary = self._items[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, CardRoles.TitleRole):
            return pl.title
        if role == CardRoles.SubtitleRole:
            return tr("sidebar.playlist_items", count=pl.num_tracks) if pl.num_tracks else tr("sidebar.playlist_fallback")
        if role == CardRoles.PayloadRole:
            return pl
        if role == Qt.ItemDataRole.DecorationRole and self._covers is not None and pl.cover_url:
            return self._covers.request(pl.cover_url, self._cover_size)
        return None


class SidebarPlaylistDelegate(QStyledItemDelegate):
    """Dibuja cada fila de playlist en la sidebar con mini-carátula 28×28."""

    def __init__(self, skin: Skin, parent: Optional[Any] = None) -> None:
        super().__init__(parent)
        self._skin = skin

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return QSize(180, 44)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        try:
            skin = self._skin
            rect = option.rect.adjusted(4, 2, -4, -2)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            selected = bool(option.state & QStyle.StateFlag.State_Selected)
            if selected:
                painter.fillRect(rect, QColor(skin.button_active_bg))
            elif hovered:
                painter.fillRect(rect, QColor(skin.button_bg))

            thumb_rect = QRect(rect.x() + 4, rect.y() + (rect.height() - 28) // 2, 28, 28)
            _draw_thumbnail(painter, thumb_rect, skin, index.data(Qt.ItemDataRole.DecorationRole), "♫", skin.accent_color, 11)

            tx = thumb_rect.right() + 8
            tw = max(40, rect.right() - tx - 4)
            th = _draw_elided_line(
                painter,
                tx,
                rect.y() + 3,
                tw,
                str(index.data(CardRoles.TitleRole) or ""),
                QFont(skin.font_ui or "Segoe UI", 10, QFont.Weight.Bold),
                skin.button_active_fg if selected else skin.text_fg,
            )
            _draw_elided_line(
                painter,
                tx,
                rect.y() + 3 + th,
                tw,
                str(index.data(CardRoles.SubtitleRole) or ""),
                QFont(skin.font_ui or "Segoe UI", 9),
                skin.text_muted,
            )
        finally:
            painter.restore()


class TrackTableModel(QAbstractTableModel):
    """Modelo de tabla virtualizada para listas de pistas (Detalle, Favoritos, Recomendados)."""

    HEADER_KEYS: tuple[str, ...] = (
        "table.col_index",
        "table.col_title",
        "table.col_artist",
        "table.col_quality",
        "table.col_duration",
    )
    ArtistsRole: int = Qt.ItemDataRole.UserRole + 10

    def __init__(self, skin: Skin, parent: Optional[Any] = None) -> None:
        super().__init__(parent)
        self._skin = skin
        self._tracks: list[TrackMetadata] = []

    def retranslate_ui(self) -> None:
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(self.HEADER_KEYS) - 1)

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        if self._tracks:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._tracks) - 1, self.columnCount() - 1),
                [Qt.ItemDataRole.ForegroundRole, Qt.ItemDataRole.FontRole],
            )

    def set_tracks(self, tracks: list[TrackMetadata]) -> None:
        self.beginResetModel()
        try:
            self._tracks = list(tracks)
        finally:
            self.endResetModel()

    def tracks(self) -> list[TrackMetadata]:
        return list(self._tracks)

    def track_at(self, row: int) -> Optional[TrackMetadata]:
        return self._tracks[row] if 0 <= row < len(self._tracks) else None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._tracks)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADER_KEYS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole and 0 <= section < len(self.HEADER_KEYS):
            return tr(self.HEADER_KEYS[section])
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._tracks)):
            return None
        row, col = index.row(), index.column()
        track = self._tracks[row]
        qual_raw = str(getattr(track, "audio_quality", "") or "").upper()
        is_hr = "HI_RES" in qual_raw

        if role == Qt.ItemDataRole.DisplayRole:
            return (f"{row + 1:02d}", track.title, track.artist, "HR" if is_hr else "CD", track.duration_formatted)[col] if col < 5 else None
        if role == self.ArtistsRole and col == 2:
            raw_artists = getattr(track, "artists", None) or ()
            if raw_artists:
                return tuple(raw_artists)
            parts = [p.strip() for p in str(track.artist or "").split(", ") if p.strip()]
            if len(parts) > 1:
                return tuple((None, p) for p in parts)
            if parts:
                aid = getattr(track, "artist_id", None)
                return ((int(aid) if aid else None, parts[0]),)
            return ()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (0, 4):
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if col == 3:
                return int(Qt.AlignmentFlag.AlignCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 1:
                return QColor(self._skin.text_fg)
            if col == 3 and is_hr:
                return QColor(self._skin.accent_color)
            return QColor(self._skin.text_muted)
        if role == Qt.ItemDataRole.FontRole:
            if col == 1:
                return QFont(self._skin.font_ui or "Segoe UI", 11, QFont.Weight.Bold)
            if col in (0, 3, 4):
                return QFont(self._skin.font_lcd or "Consolas", 10, QFont.Weight.Bold if col == 3 else QFont.Weight.Normal)
            return QFont(self._skin.font_ui or "Segoe UI", 10)
        return None


class BlockPlaylistModel(QAbstractListModel):
    """Modelo virtualizado para la cola del bloque actual en Deck 3."""

    def __init__(self, skin: Skin, parent: Optional[Any] = None) -> None:
        super().__init__(parent)
        self._skin = skin
        self._placeholder = True
        self._rows: list[str] = [tr("dj.playlist_placeholder")]
        self._active_index: int = -1

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        if self._rows:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._rows) - 1, 0),
                [Qt.ItemDataRole.ForegroundRole, Qt.ItemDataRole.BackgroundRole, Qt.ItemDataRole.FontRole],
            )

    def retranslate_ui(self) -> None:
        if self._placeholder:
            self._rows = [tr("dj.playlist_placeholder")]
            self.dataChanged.emit(self.index(0, 0), self.index(0, 0), [Qt.ItemDataRole.DisplayRole])

    def set_block_rows(self, rows: list[str], active_index: int) -> None:
        self.beginResetModel()
        try:
            if not rows:
                self._placeholder = True
                self._rows = [tr("dj.playlist_placeholder")]
                self._active_index = -1
            else:
                self._placeholder = False
                self._rows = [f"{'▶ ' if i == active_index else '  '}{i + 1}. {text}" for i, text in enumerate(rows)]
                self._active_index = active_index
        finally:
            self.endResetModel()

    def is_placeholder(self) -> bool:
        return self._placeholder

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = index.row()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._rows[row]
        if role == Qt.ItemDataRole.ForegroundRole:
            return QColor(self._skin.button_active_fg if row == self._active_index else self._skin.lcd_fg)
        if role == Qt.ItemDataRole.BackgroundRole:
            return QColor(self._skin.button_active_bg) if row == self._active_index else None
        if role == Qt.ItemDataRole.FontRole:
            return QFont(self._skin.font_lcd or "Consolas", 10, QFont.Weight.Bold if row == self._active_index else QFont.Weight.Normal)
        return None
