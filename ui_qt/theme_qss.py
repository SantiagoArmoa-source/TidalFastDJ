"""Generación de QSS global y fondos cacheados en QPixmap desde `skins/*.json`."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QImage, QPixmap

from skin_manager import Skin, SkinManager, _hex_to_rgb

logger = logging.getLogger(__name__)


def _resolve_bg_path(skin_manager: SkinManager, skin: Skin) -> Optional[Path]:
    """Delegado a `SkinManager` para aplicar la política anti path-traversal en un solo lugar."""
    return skin_manager.resolve_bg_image_path(skin)


def compute_centered_bg_rect(content_rect: QRect, pix_size: QSize) -> QRect:
    """Calcula el rectángulo centrado (horizontal y vertical) dentro de `content_rect`."""
    pw = max(0, int(pix_size.width()))
    ph = max(0, int(pix_size.height()))
    x = content_rect.x() + (content_rect.width() - pw) // 2
    y = content_rect.y() + (content_rect.height() - ph) // 2
    return QRect(x, y, pw, ph)


class QtBackgroundRenderer:
    """Renderiza y cachea la imagen de fondo del skin usando Pillow + QPixmap."""

    _MAX_SOURCE_DIM: int = 1920

    def __init__(self) -> None:
        self._source_key: Optional[tuple[str, str, float, str]] = None
        self._source_pixmap: Optional[QPixmap] = None
        self._cache_key: Optional[tuple[str, int, int, str, float, bool]] = None
        self._pixmap: Optional[QPixmap] = None

    def clear(self) -> None:
        self._source_key = None
        self._source_pixmap = None
        self._cache_key = None
        self._pixmap = None

    def _ensure_source_pixmap(self, skin: Skin, bg_path: Path) -> Optional[QPixmap]:
        src_key = (skin.skin_id, str(bg_path), float(skin.bg_image_opacity), skin.window_bg)
        if src_key == self._source_key and self._source_pixmap is not None:
            return self._source_pixmap

        try:
            from PIL import Image

            with Image.open(bg_path) as raw:
                src = raw.convert("RGB")
                src_w, src_h = src.size
                if max(src_w, src_h) > self._MAX_SOURCE_DIM:
                    ratio = self._MAX_SOURCE_DIM / float(max(src_w, src_h))
                    src = src.resize(
                        (max(1, int(src_w * ratio)), max(1, int(src_h * ratio))),
                        Image.Resampling.BILINEAR,
                    )
                base = Image.new("RGB", src.size, _hex_to_rgb(skin.window_bg))
                blended = Image.blend(base, src, max(0.0, min(1.0, float(skin.bg_image_opacity))))
                w, h = blended.size
                data = blended.tobytes("raw", "RGB")
                qimg = QImage(data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
                pix = QPixmap.fromImage(qimg)
            self._source_key = src_key
            self._source_pixmap = pix
            return pix
        except Exception as exc:
            logger.warning("No se pudo cargar imagen de fondo Qt (%s): %s", bg_path, exc)
            self._source_key = None
            self._source_pixmap = None
            return None

    def get_pixmap(
        self,
        skin_manager: SkinManager,
        width: int,
        height: int,
        *,
        fast: bool = False,
    ) -> Optional[QPixmap]:
        skin = skin_manager.active_skin
        bg_path = _resolve_bg_path(skin_manager, skin)
        if bg_path is None:
            self.clear()
            return None

        w, h = int(width), int(height)
        if w <= 0 or h <= 0:
            return None
        key = (skin.skin_id, w, h, str(bg_path), float(skin.bg_image_opacity), bool(fast))
        if key == self._cache_key and self._pixmap is not None:
            return self._pixmap

        src_pix = self._ensure_source_pixmap(skin, bg_path)
        if src_pix is None or src_pix.isNull():
            self._cache_key = None
            self._pixmap = None
            return None

        mode = Qt.TransformationMode.FastTransformation if fast else Qt.TransformationMode.SmoothTransformation
        scaled = src_pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, mode)
        self._cache_key = key
        self._pixmap = scaled
        return scaled


def _opaque_hex(color: str, fallback: str = "#000000") -> str:
    """Normaliza un color a `#RRGGBB` 100% opaco (sin canal alpha ni rgba)."""
    raw = str(color or "").strip()
    if raw.startswith("#"):
        hex_part = raw[1:]
        if all(c in "0123456789abcdefABCDEF" for c in hex_part):
            if len(hex_part) == 6:
                return f"#{hex_part}"
            if len(hex_part) == 8:
                return f"#{hex_part[2:]}"
            if len(hex_part) == 3:
                return "#" + "".join(c * 2 for c in hex_part)
    return fallback


def _hex_with_alpha(color: str, alpha: float, fallback: str = "#121212") -> str:
    """Convierte un color hex de skin a `#AARRGGBB` (QSS nativo con canal alpha)."""
    r, g, b = _hex_to_rgb(_opaque_hex(color, fallback))
    a = int(round(max(0.0, min(1.0, float(alpha))) * 255))
    return f"#{a:02X}{r:02X}{g:02X}{b:02X}"


def _qss_rules(rules: list[tuple[str, str]]) -> str:
    blocks = []
    for sel, body in rules:
        decls = ";\n    ".join(p.strip() for p in body.split(";") if p.strip())
        blocks.append(f"{sel} {{\n    {decls};\n}}")
    return "\n\n".join(blocks)


def build_stylesheet(skin: Skin) -> str:
    """Construye la hoja de estilos QSS completa a partir de un `Skin`."""
    bw = max(1, min(2, int(skin.border_width)))
    ui_font = skin.font_ui or "Segoe UI"
    lcd_font = skin.font_lcd or "Consolas"
    solid_window_bg = _opaque_hex(skin.window_bg, "#121212")
    solid_lcd_bg = _opaque_hex(skin.lcd_bg, "#000000")
    row_bg_rgba = _hex_with_alpha(skin.window_bg, 0.78, "#121212")
    row_alt_rgba = _hex_with_alpha(skin.panel_bg, 0.86, "#181818")
    row_hover_rgba = _hex_with_alpha(skin.button_bg, 0.90, "#242424")
    scrim_panel_rgba = _hex_with_alpha(skin.panel_bg, 0.84, "#181818")

    b_dark = f"1px solid {skin.bevel_dark}"
    b_light = f"1px solid {skin.bevel_light}"
    active_bg = f"background-color: {skin.button_active_bg}; color: {skin.button_active_fg};"
    sel_bg = f"selection-background-color: {skin.button_active_bg}; selection-color: {skin.button_active_fg};"
    lcd_box = (
        f'background-color: {solid_lcd_bg}; font-family: "{lcd_font}"; '
        f"font-size: 9pt; font-weight: bold; border: {b_dark};"
    )
    danger_fill = f"background-color: {skin.danger_color}; color: #FFFFFF; border-color: {skin.danger_color};"

    rules: list[tuple[str, str]] = [
        ("QWidget", f'color: {skin.text_fg}; font-family: "{ui_font}"; font-size: 10pt;'),
        ("QMainWindow, QDialog", f"background-color: {skin.window_bg};"),
        ("#RootFrame", f"background-color: {skin.window_bg}; border: {bw}px solid {skin.bevel_light};"),
        ("#TopBar", f"background-color: {skin.titlebar_bg}; border-bottom: {b_dark};"),
        ("#BrandLabel", f'color: {skin.titlebar_fg}; font-family: "{lcd_font}"; font-size: 12pt; font-weight: bold; background: transparent;'),
        ("#SideBar", f"background-color: {skin.panel_bg}; border-right: {b_dark};"),
        ("#BottomBar", f"background-color: {skin.panel_bg}; border-top: {b_light};"),
        ("#DeckPanel, #EqFrame, #SettingsCard", f"background-color: {skin.panel_bg}; border: {bw}px solid {skin.bevel_light};"),
        ("#DetailHeader", f"background-color: {skin.panel_bg}; border: {b_dark};"),
        ("#VolBlock", "background-color: transparent; border: none;"),
        ("#ShadeFrame", f"background-color: {solid_window_bg}; border: {b_dark};"),
        ("#ShadeGrip", f'color: {skin.text_muted}; background: transparent; font-family: "{lcd_font}"; font-size: 9pt; font-weight: bold; padding: 0px;'),
        ("#ShadeLcd", f"{lcd_box} color: {skin.lcd_fg}; padding: 0px 6px;"),
        ("#LcdLabel", f"{lcd_box} color: {skin.lcd_fg}; padding: 2px 6px;"),
        ("#LcdScriptBox", f'background-color: {solid_lcd_bg}; color: {skin.text_fg}; font-family: "{lcd_font}"; font-size: 10pt; border: {b_dark}; padding: 5px 7px;'),
        ("#LcdBadgeAccent", f"{lcd_box} color: {skin.lcd_accent}; padding: 2px 5px;"),
        ("#LcdBadgeText", f"{lcd_box} color: {skin.text_fg}; padding: 2px 5px;"),
        ("#LcdBadgeTag", f"{lcd_box} color: {skin.accent_color}; padding: 2px 5px;"),
        ("#DeckHeader", f'color: {skin.text_muted}; font-family: "{lcd_font}"; font-size: 9pt; font-weight: bold; background: transparent;'),
        ("#MutedLabel", f"color: {skin.text_muted}; background: transparent; font-size: 9pt;"),
        ("#ClickableArtistLabel", f"color: {skin.text_muted}; background: transparent; font-size: 9pt;"),
        ('#ClickableArtistLabel[clickable="true"]:hover', f"color: {skin.accent_color}; text-decoration: underline;"),
        ("#EmptyStateLabel", f"color: {skin.text_muted}; background-color: {scrim_panel_rgba}; border: {b_dark}; padding: 12px 16px; font-size: 10pt;"),
        ("#AccentLabel", f"color: {skin.accent_color}; background: transparent; font-weight: bold;"),
        ("#SectionTitle", f"color: {skin.text_fg}; font-size: 13pt; font-weight: bold; background: transparent;"),
        ("#PageTitle", f"color: {skin.text_fg}; font-size: 15pt; font-weight: bold; background: transparent;"),
        ("#CoverFallback", f'background-color: {skin.lcd_bg}; color: {skin.lcd_dim}; font-family: "{lcd_font}"; font-size: 18pt; font-weight: bold; border: {b_dark};'),
        ("#SearchFrame, #MoodFrame", f"background-color: {skin.input_bg}; border: {b_dark};"),
        ("QLineEdit", f"background-color: {skin.input_bg}; color: {skin.input_fg}; {sel_bg} border: none; padding: 3px 4px; font-size: 10pt;"),
        ("QPushButton, QToolButton", f"background-color: {skin.button_bg}; color: {skin.button_fg}; border: {b_light}; padding: 4px 8px; font-size: 9pt; font-weight: bold;"),
        ("QPushButton#ShadeButton, QPushButton#ShadeAccentButton, QPushButton#ShadeCloseButton", f'background-color: {skin.button_bg}; color: {skin.button_fg}; border: {b_light}; padding: 0px; font-family: "{lcd_font}"; font-size: 8pt; font-weight: bold;'),
        ("QPushButton#ShadeAccentButton, QPushButton#AccentButton", f"color: {skin.accent_color};"),
        ("QPushButton#DangerButton", f"color: {skin.danger_color};"),
        ("QPushButton:hover, QToolButton:hover, QPushButton#ShadeButton:hover, QPushButton#ShadeAccentButton:hover", f"border-color: {skin.accent_color};"),
        ("QPushButton:pressed, QToolButton:pressed, QPushButton#AccentButton[active=\"true\"]", active_bg),
        ("QPushButton[active=\"true\"], QToolButton[active=\"true\"], QPushButton#ShadeButton[active=\"true\"], QPushButton#ShadeButton:pressed, QPushButton#ShadeAccentButton:pressed", f"{active_bg} border-color: {skin.accent_color};"),
        ("QPushButton#NavButton", f"background-color: {skin.panel_bg}; color: {skin.text_fg}; border: none; text-align: left; padding: 8px 12px; font-size: 11pt; font-weight: normal;"),
        ("QPushButton#NavButton:hover", f"background-color: {skin.button_bg};"),
        ("QPushButton#NavButton[active=\"true\"]", f"{active_bg} font-weight: bold;"),
        ("QPushButton#CloseButton:hover, QPushButton#ShadeCloseButton:hover", danger_fill),
        ("QPushButton#DangerButton[active=\"true\"]", f"background-color: {skin.danger_color}; color: #FFFFFF;"),
        ("QListView, QListWidget", f"background-color: transparent; border: none; outline: 0; {sel_bg}"),
        ("QListWidget", f"background-color: {skin.lcd_bg}; color: {skin.text_fg}; border: {b_dark};"),
        ("QListView#LcdListView", f'background-color: {skin.lcd_bg}; color: {skin.lcd_fg}; font-family: "{lcd_font}"; font-size: 10pt; border: {b_dark};'),
        ("QTableView", f"background-color: {row_bg_rgba}; alternate-background-color: {row_alt_rgba}; gridline-color: {skin.bevel_dark}; border: none; outline: 0; {sel_bg}"),
        ("QTableView::item", "padding: 2px 4px;"),
        ("QTableView::item:hover", f"background-color: {row_hover_rgba};"),
        ("QTableView::item:selected, QTableView::item:selected:active", f"background-color: {skin.button_active_bg}; color: {skin.button_active_fg};"),
        ("QHeaderView::section", f'background-color: {skin.panel_bg}; color: {skin.text_muted}; border: none; border-bottom: {b_dark}; padding: 4px 6px; font-family: "{lcd_font}"; font-size: 9pt; font-weight: bold;'),
        ("QScrollArea", "background-color: transparent; border: none;"),
        ("QScrollBar:vertical", f"background: {skin.panel_bg}; width: 10px; margin: 0px;"),
        ("QScrollBar::handle:vertical", f"background: {skin.button_bg}; min-height: 24px; border: {b_dark};"),
        ("QScrollBar::handle:vertical:hover", f"background: {skin.accent_color};"),
        ("QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical, QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical", "background: none; height: 0px;"),
        ("QMenu", f"background-color: {skin.panel_bg}; color: {skin.text_fg}; border: {b_light};"),
        ("QMenu::item:selected", active_bg),
        ("QComboBox", f"background-color: {skin.button_bg}; color: {skin.button_fg}; border: {b_light}; padding: 3px 8px;"),
        ("QComboBox QAbstractItemView", f"background-color: {skin.panel_bg}; color: {skin.text_fg}; {sel_bg}"),
        ("QGroupBox", f'background-color: {skin.panel_bg}; color: {skin.accent_color}; border: {b_light}; margin-top: 10px; padding: 10px 8px 8px 8px; font-family: "{lcd_font}"; font-size: 10pt; font-weight: bold;'),
        ("QGroupBox::title", "subcontrol-origin: margin; subcontrol-position: top left; left: 10px; padding: 0 4px;"),
        ("QCheckBox", f"color: {skin.text_fg}; spacing: 6px; background: transparent;"),
        ("QSlider::groove:horizontal", f"background: {skin.slider_trough}; height: 6px; border: {b_dark};"),
        ("QSlider::handle:horizontal", f"background: {skin.slider_knob}; width: 14px; margin: -5px 0; border: {b_dark};"),
        ("QSlider::sub-page:horizontal", f"background: {skin.slider_fill};"),
        ("QToolTip", f"background-color: {skin.lcd_bg}; color: {skin.lcd_fg}; border: 1px solid {skin.accent_color};"),
    ]
    return _qss_rules(rules)
