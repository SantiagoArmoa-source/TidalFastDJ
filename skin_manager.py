"""Gestor de Skins Clásicos en JSON para TidalFast DJ.

Soporta:
- Descubrimiento automático de temas `.json` en la carpeta `skins/`.
- Recarga en caliente sin reiniciar la música.
- Imágenes de fondo personalizadas (`bg_image`) escaladas y mezcladas con Pillow
  manteniendo un consumo mínimo de memoria (< 1 MB).
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional

from config import BASE_DIR, BUNDLE_DIR

logger = logging.getLogger(__name__)

SKINS_DIR: Path = BASE_DIR / "skins"
DEFAULT_SKIN_ID: str = "winamp_classic"
PREFERRED_SKIN_ORDER: tuple[str, ...] = ("winamp_classic", "spotifast_dark", "cyber_amber", "black_magenta")
ALLOWED_BG_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})


def _is_within(path: Path, roots: tuple[Path, ...]) -> bool:
    """True si `path` (ya resuelto) está dentro de alguna de las raíces permitidas."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


@dataclass(frozen=True, slots=True)
class Skin:
    """Definición inmutable de un tema visual clásico."""

    skin_id: str
    name: str
    author: str = "Custom"
    description: str = ""

    window_bg: str = "#23262C"
    panel_bg: str = "#2E333B"
    titlebar_bg: str = "#1B2230"
    titlebar_fg: str = "#E6EDF3"

    lcd_bg: str = "#040804"
    lcd_fg: str = "#00FF00"
    lcd_accent: str = "#7CFF6B"
    lcd_dim: str = "#1E6E24"

    text_fg: str = "#D8DEE9"
    text_muted: str = "#9AA4B2"

    button_bg: str = "#3A404B"
    button_fg: str = "#E6EDF3"
    button_active_bg: str = "#1E5C28"
    button_active_fg: str = "#00FF00"

    accent_color: str = "#00FF00"
    danger_color: str = "#FF4D4D"
    bevel_light: str = "#626B7A"
    bevel_dark: str = "#101216"

    progress_bg: str = "#101318"
    progress_fill: str = "#00E640"
    progress_knob: str = "#C8D1DC"

    slider_trough: str = "#0D1014"
    slider_knob: str = "#BCC5D1"
    slider_fill: str = "#00E640"

    spectrum_low: str = "#00E640"
    spectrum_mid: str = "#FFD500"
    spectrum_high: str = "#FF2A2A"
    spectrum_peak: str = "#E8FFE8"

    input_bg: str = "#0B0F0C"
    input_fg: str = "#00FF00"
    input_cursor: str = "#00FF00"

    font_lcd: str = "Consolas"
    font_ui: str = "Segoe UI"
    border_relief: str = "raised"
    border_width: int = 2

    bg_image: str = ""
    bg_image_opacity: float = 0.30

    @classmethod
    def from_dict(cls, skin_id: str, data: dict[str, Any]) -> "Skin":
        defaults = cls(skin_id=skin_id, name=skin_id.replace("_", " ").title())
        valid_fields = cls.__slots__
        kwargs: dict[str, Any] = {"skin_id": skin_id}

        for field_name in valid_fields:
            if field_name == "skin_id":
                continue
            if field_name in data and data[field_name] is not None:
                kwargs[field_name] = data[field_name]
            else:
                kwargs[field_name] = getattr(defaults, field_name)

        kwargs["border_width"] = max(0, min(4, int(kwargs["border_width"])))
        kwargs["bg_image_opacity"] = max(0.05, min(1.0, float(kwargs["bg_image_opacity"])))
        if kwargs["border_relief"] not in ("flat", "raised", "sunken", "groove", "ridge", "solid"):
            kwargs["border_relief"] = "raised"

        return cls(**kwargs)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    cleaned = color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return (35, 38, 44)
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return (35, 38, 44)


class SkinManager:
    """Carga, gestiona y renderiza fondos de skins clásicos desde `skins/*.json`."""

    def __init__(self, skins_dir: Optional[Path] = None) -> None:
        self.skins_dir: Path = Path(skins_dir) if skins_dir else SKINS_DIR
        self._lock = threading.RLock()
        self._skins: dict[str, Skin] = {}
        self._active_skin_id: str = DEFAULT_SKIN_ID
        self._custom_bg_override: Optional[Path] = None
        self._bg_opacity_override: Optional[float] = None

        self.reload_skins()

    def reload_skins(self) -> list[Skin]:
        """Escanea `skins/*.json` (junto al exe o en el bundle) y carga todos los temas válidos."""
        loaded: dict[str, Skin] = {}
        self.skins_dir.mkdir(parents=True, exist_ok=True)

        search_dirs: list[Path] = []
        bundle_skins = BUNDLE_DIR / "skins"
        if bundle_skins != self.skins_dir and bundle_skins.is_dir():
            search_dirs.append(bundle_skins)
        search_dirs.append(self.skins_dir)

        for directory in search_dirs:
            for json_path in sorted(directory.glob("*.json")):
                skin_id = json_path.stem
                try:
                    raw = json.loads(json_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        loaded[skin_id] = Skin.from_dict(skin_id, raw)
                except Exception as exc:
                    logger.warning("Skin inválido ignorado (%s): %s", json_path.name, exc)

        if not loaded:
            fallback = Skin(skin_id=DEFAULT_SKIN_ID, name="Winamp Classic")
            loaded[fallback.skin_id] = fallback

        with self._lock:
            self._skins = loaded
            if self._active_skin_id not in self._skins:
                self._active_skin_id = (
                    DEFAULT_SKIN_ID if DEFAULT_SKIN_ID in self._skins else next(iter(self._skins))
                )
            return self.list_skins()

    def list_skins(self) -> list[Skin]:
        """Devuelve la lista ordenada de skins disponibles (Winamp Classic primero si existe)."""
        with self._lock:
            ordered: list[Skin] = []
            for preferred in PREFERRED_SKIN_ORDER:
                if preferred in self._skins:
                    ordered.append(self._skins[preferred])
            for skin_id, skin in self._skins.items():
                if skin_id not in PREFERRED_SKIN_ORDER:
                    ordered.append(skin)
            return ordered

    @property
    def active_skin(self) -> Skin:
        with self._lock:
            base = self._skins[self._active_skin_id]
            changes: dict[str, Any] = {}
            if self._custom_bg_override is not None:
                changes["bg_image"] = str(self._custom_bg_override)
            if self._bg_opacity_override is not None:
                changes["bg_image_opacity"] = self._bg_opacity_override
            return replace(base, **changes) if changes else base

    @property
    def bg_opacity_override(self) -> Optional[float]:
        with self._lock:
            return self._bg_opacity_override

    def set_bg_opacity(self, opacity: Optional[float]) -> Skin:
        """Fija (0.0-1.0) o quita (`None`) la opacidad personalizada del fondo."""
        with self._lock:
            if opacity is None:
                self._bg_opacity_override = None
            else:
                self._bg_opacity_override = max(0.0, min(1.0, float(opacity)))
            return self.active_skin

    @property
    def custom_bg_image(self) -> str:
        """Ruta del fondo personalizado activo o cadena vacía si no hay ninguno."""
        with self._lock:
            return str(self._custom_bg_override) if self._custom_bg_override else ""

    def select_skin(self, skin_id: str) -> Skin:
        """Cambia el skin activo por `skin_id` (o nombre visible) sin reiniciar audio."""
        with self._lock:
            if skin_id in self._skins:
                self._active_skin_id = skin_id
            else:
                for sid, skin in self._skins.items():
                    if skin.name.lower() == skin_id.lower():
                        self._active_skin_id = sid
                        break
                else:
                    raise KeyError(f"Skin no encontrado: {skin_id!r}")

            return self.active_skin

    def cycle_skin(self) -> Skin:
        """Avanza al siguiente skin disponible en orden circular."""
        with self._lock:
            skins = self.list_skins()
            ids = [s.skin_id for s in skins]
            idx = ids.index(self._active_skin_id) if self._active_skin_id in ids else 0
            next_id = ids[(idx + 1) % len(ids)]
            return self.select_skin(next_id)

    def set_custom_bg_image(self, image_path: Optional[str | Path]) -> Skin:
        """Aplica o quita (`None`) una imagen de fondo personalizada sobre el skin activo."""
        with self._lock:
            if not image_path:
                self._custom_bg_override = None
            else:
                candidate = Path(image_path)
                if not candidate.is_file():
                    raise FileNotFoundError(f"Imagen de fondo no encontrada: {candidate}")
                if candidate.suffix.lower() not in ALLOWED_BG_EXTENSIONS:
                    logger.warning(
                        "bg_image personalizado rechazado (extensión no permitida): %s",
                        candidate.name,
                    )
                    raise ValueError(
                        f"Extensión de imagen de fondo no permitida ({candidate.suffix or 'sin extensión'}): {candidate.name}"
                    )
                self._custom_bg_override = candidate
            return self.active_skin

    def resolve_bg_image_path(self, skin: Optional[Skin] = None) -> Optional[Path]:
        """Resuelve la ruta real de `bg_image` bloqueando path traversal en rutas de skins `.json`.

        - Override elegido por el usuario (prefs / selector): se acepta cualquier imagen existente
          con extensión en `ALLOWED_BG_EXTENSIONS`.
        - `bg_image` declarado en un skin: debe ser una imagen dentro de `skins/`, el directorio de
          datos o el bundle (`..` o rutas absolutas externas se rechazan).
        """
        with self._lock:
            target = skin or self.active_skin
            override = self._custom_bg_override

        raw = (target.bg_image or "").strip()
        if not raw:
            return None

        if override is not None and Path(raw) == override:
            if override.suffix.lower() not in ALLOWED_BG_EXTENSIONS:
                return None
            return override if override.is_file() else None

        return self.resolve_skin_declared_bg(raw)

    def resolve_skin_declared_bg(self, raw: str) -> Optional[Path]:
        """Resuelve una ruta `bg_image` declarada por un skin aplicando la política de seguridad."""
        raw = (raw or "").strip()
        if not raw:
            return None
        roots = (self.skins_dir, BUNDLE_DIR / "skins", BASE_DIR, BUNDLE_DIR)
        declared = Path(raw)
        candidates = [declared] if declared.is_absolute() else [self.skins_dir / raw, BASE_DIR / raw, BUNDLE_DIR / raw]
        for cand in candidates:
            if not cand.is_file():
                continue
            if cand.suffix.lower() not in ALLOWED_BG_EXTENSIONS:
                logger.warning("bg_image rechazado (extensión no permitida): %s", raw)
                continue
            if not _is_within(cand, roots):
                logger.warning("bg_image rechazado (fuera de skins/datos, posible path traversal): %s", raw)
                continue
            return cand
        return None
