"""Utilidades compartidas de layout y sincronización para los sub-apartados de Configuración."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator, Optional

from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from ui_qt.settings_view_qt import SettingsViewWidget


@contextmanager
def blocked_signals(widget: Any) -> Iterator[None]:
    prev = widget.blockSignals(True)
    try:
        yield
    finally:
        widget.blockSignals(prev)


def wrap_scroll(content: QWidget) -> QScrollArea:
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setWidget(content)
    return sa


def make_grid(parent: QWidget, *, h_space: int = 8, v_space: int = 6) -> QGridLayout:
    grid = QGridLayout(parent)
    grid.setColumnStretch(1, 1)
    grid.setHorizontalSpacing(h_space)
    grid.setVerticalSpacing(v_space)
    return grid


def muted_label(text: str = "", *, wrap: bool = False) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("MutedLabel")
    if wrap:
        lbl.setWordWrap(True)
    return lbl


def btn_row(*widgets: QWidget, stretch_end: bool = True, spacing: int = 6) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(spacing)
    for w in widgets:
        row.addWidget(w)
    if stretch_end:
        row.addStretch(1)
    return row


def select_combo(combo: QComboBox, data: Any, *, fallback_index: Optional[int] = None) -> None:
    with blocked_signals(combo):
        idx = combo.findData(data)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        elif fallback_index is not None and combo.count() > fallback_index >= 0:
            combo.setCurrentIndex(fallback_index)


def sync_slider(slider: QSlider, label: QLabel, value: int, fmt: str = "{val}%") -> None:
    with blocked_signals(slider):
        slider.setValue(value)
    label.setText(fmt.format(val=value))


def new_section_page() -> tuple[QWidget, QVBoxLayout]:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 12)
    lay.setSpacing(10)
    return page, lay


def register_section(view: "SettingsViewWidget", key: str, page: QWidget, lay: QVBoxLayout) -> None:
    lay.addStretch(1)
    view._section_index[key] = view.sub_stack.addWidget(wrap_scroll(page))
