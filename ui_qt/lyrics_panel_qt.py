"""Panel acoplable y oculto por defecto para letras sincronizadas (LRC)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from lyrics_service import LyricLine, LyricsResult, active_lyric_index
from skin_manager import Skin


class LyricsPanelWidget(QFrame):
    """Panel lateral ligero de letras LRC sin timers propios ni overhead cuando está oculto."""

    def __init__(self, skin: Skin, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("DeckPanel")
        self.setMinimumWidth(260)
        self.setMaximumWidth(380)
        self._skin = skin
        self._lines: tuple[LyricLine, ...] = ()
        self._active_index: int = -1
        self._status_key: str = "lyrics.idle"

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        hdr_row = QHBoxLayout()
        self.lbl_title = QLabel(tr("lyrics.title"))
        self.lbl_title.setObjectName("DeckHeader")
        hdr_row.addWidget(self.lbl_title)
        hdr_row.addStretch(1)
        lay.addLayout(hdr_row)

        self.lbl_track = QLabel("")
        self.lbl_track.setObjectName("MutedLabel")
        self.lbl_track.setWordWrap(True)
        lay.addWidget(self.lbl_track)

        self.lbl_status = QLabel(tr("lyrics.idle"))
        self.lbl_status.setObjectName("MutedLabel")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("LcdListView")
        self.list_widget.setWordWrap(True)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setVisible(False)
        lay.addWidget(self.list_widget, 1)

        self.plain_view = QPlainTextEdit()
        self.plain_view.setReadOnly(True)
        self.plain_view.setVisible(False)
        lay.addWidget(self.plain_view, 1)

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        for row in range(self.list_widget.count()):
            self._style_row(row, active=(row == self._active_index))

    def retranslate_ui(self) -> None:
        self.lbl_title.setText(tr("lyrics.title"))
        self.lbl_status.setText(tr(self._status_key))

    def set_track_header(self, artist: str, title: str) -> None:
        clean_a = (artist or "").strip()
        clean_t = (title or "").strip()
        self.lbl_track.setText(f"{clean_a} — {clean_t}" if clean_a and clean_t else (clean_t or clean_a))

    def show_status(self, key: str) -> None:
        self._status_key = key
        self._lines = ()
        self._active_index = -1
        self.list_widget.clear()
        self.list_widget.setVisible(False)
        self.plain_view.clear()
        self.plain_view.setVisible(False)
        self.lbl_status.setText(tr(key))
        self.lbl_status.setVisible(True)

    def apply_result(self, result: LyricsResult) -> None:
        if result.status == "found" and result.lines:
            self._lines = result.lines
            self._active_index = -1
            self._status_key = "lyrics.title"
            self.lbl_status.setVisible(False)
            self.plain_view.setVisible(False)
            self.list_widget.clear()
            for line in result.lines:
                item = QListWidgetItem(line.text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.list_widget.addItem(item)
                self._style_row(self.list_widget.count() - 1, active=False)
            self.list_widget.setVisible(True)
        elif result.status == "plain" and result.plain_text.strip():
            self._lines = ()
            self._active_index = -1
            self._status_key = "lyrics.plain_hint"
            self.lbl_status.setText(tr("lyrics.plain_hint"))
            self.lbl_status.setVisible(True)
            self.list_widget.clear()
            self.list_widget.setVisible(False)
            self.plain_view.setPlainText(result.plain_text.strip())
            self.plain_view.setVisible(True)
        elif result.status == "offline":
            self.show_status("lyrics.offline")
        else:
            self.show_status("lyrics.not_found")

    def update_position(self, position_sec: float) -> int:
        """Resalta la línea LRC activa según `position_sec` y devuelve su índice."""
        if not self._lines:
            return -1
        idx = active_lyric_index(self._lines, position_sec)
        if idx != self._active_index:
            prev = self._active_index
            self._active_index = idx
            if 0 <= prev < self.list_widget.count():
                self._style_row(prev, active=False)
            if 0 <= idx < self.list_widget.count():
                self._highlight_row(idx, scroll=True)
        return idx

    def _style_row(self, row: int, *, active: bool) -> None:
        item = self.list_widget.item(row)
        if item is None:
            return
        font = QFont(item.font())
        font.setBold(active)
        item.setFont(font)
        color = QColor(self._skin.accent_color if active else self._skin.text_muted)
        item.setForeground(color)

    def _highlight_row(self, row: int, *, scroll: bool) -> None:
        self._style_row(row, active=True)
        item = self.list_widget.item(row)
        if item is not None and scroll:
            self.list_widget.setCurrentRow(row)
            self.list_widget.scrollToItem(item)
