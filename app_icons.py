"""Generador de íconos retro minimalistas inspirados en TIDAL para TidalFast AI DJ.

Motivo visual: los 4 diamantes geométricos dispuestos en T (referencia al logo de TIDAL),
reinterpretados con estética retro minimalista (marco oscuro CRT/biselado + verde neón fósforo
y micro-scanlines en resoluciones grandes).

Se utiliza de forma unificada en:
- Ejecutable `TidalFastDJ.exe` (`assets/tidalfast.ico`)
- Barra de tareas de Windows y ventanas PySide6 (`QIcon`)
- Bandeja del sistema Windows (`QSystemTrayIcon`)
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from config import BASE_DIR, BUNDLE_DIR

ICON_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
)


def _draw_diamond(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    fill: tuple[int, int, int, int],
    highlight: Optional[tuple[int, int, int, int]] = None,
) -> None:
    pts = [
        (cx, cy - radius),
        (cx + radius, cy),
        (cx, cy + radius),
        (cx - radius, cy),
    ]
    draw.polygon(pts, fill=fill)
    if highlight is not None and radius >= 5.0:
        inner = radius * 0.42
        inner_pts = [
            (cx, cy - inner),
            (cx + inner, cy),
            (cx, cy + inner),
            (cx - inner, cy),
        ]
        draw.polygon(inner_pts, fill=highlight)


def render_retro_tidal_icon(
    size: int = 256,
    *,
    bg_color: tuple[int, int, int, int] = (14, 17, 20, 255),
    frame_outer: tuple[int, int, int, int] = (46, 56, 66, 255),
    frame_inner: tuple[int, int, int, int] = (24, 165, 80, 255),
    diamond_fill: tuple[int, int, int, int] = (30, 224, 102, 255),
    diamond_hi: tuple[int, int, int, int] = (180, 255, 205, 255),
) -> Image.Image:
    """Renderiza el ícono retro minimalista de 4 diamantes a la resolución pedida."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Fondo cuadrado con esquinas ligeramente recortadas (estilo hardware retro minimalista)
    margin = max(1, size // 32)
    cut = max(2, size // 10)
    x0, y0 = margin, margin
    x1, y1 = size - 1 - margin, size - 1 - margin
    oct_pts = [
        (x0 + cut, y0),
        (x1 - cut, y0),
        (x1, y0 + cut),
        (x1, y1 - cut),
        (x1 - cut, y1),
        (x0 + cut, y1),
        (x0, y1 - cut),
        (x0, y0 + cut),
    ]
    draw.polygon(oct_pts, fill=bg_color, outline=frame_outer)

    # Marco interior sutil neón en tamaños >= 32px
    if size >= 32:
        inset = max(2, size // 18)
        ix0, iy0 = x0 + inset, y0 + inset
        ix1, iy1 = x1 - inset, y1 - inset
        icut = max(2, cut - inset // 2)
        in_pts = [
            (ix0 + icut, iy0),
            (ix1 - icut, iy0),
            (ix1, iy0 + icut),
            (ix1, iy1 - icut),
            (ix1 - icut, iy1),
            (ix0 + icut, iy1),
            (ix0, iy1 - icut),
            (ix0, iy0 + icut),
        ]
        draw.line(in_pts + [in_pts[0]], fill=frame_inner, width=max(1, size // 48))

    # Micro scanlines retro CRT muy sutiles en tamaños >= 48px
    if size >= 48:
        step = max(3, size // 32)
        for y in range(y0 + cut, y1 - cut, step):
            draw.line([(x0 + 3, y), (x1 - 3, y)], fill=(255, 255, 255, 10), width=1)

    # Los 4 diamantes clásicos en forma de T (referencia directa a TIDAL)
    # Fila superior: 3 diamantes (izq, centro, der) | Fila inferior: 1 diamante central
    step_d = size * 0.235
    radius = step_d * 0.56
    cx = size / 2.0
    cy_top = size * 0.40
    cy_bot = cy_top + step_d

    positions = (
        (cx - step_d, cy_top),
        (cx, cy_top),
        (cx + step_d, cy_top),
        (cx, cy_bot),
    )

    for px, py in positions:
        _draw_diamond(draw, px, py, radius, fill=diamond_fill, highlight=diamond_hi if size >= 32 else None)

    return img


def get_ico_path() -> Path:
    """Devuelve la ruta de `assets/tidalfast.ico`, generándola si aún no existe."""
    for root_dir in (BASE_DIR, BUNDLE_DIR):
        candidate = root_dir / "assets" / "tidalfast.ico"
        if candidate.is_file():
            return candidate

    target = BASE_DIR / "assets" / "tidalfast.ico"
    return generate_ico_file(target)


def generate_ico_file(output_path: Optional[Path] = None) -> Path:
    """Genera un archivo `.ico` multi-resolución (16px..256px) listo para Windows y PyInstaller."""
    target = Path(output_path) if output_path else (BASE_DIR / "assets" / "tidalfast.ico")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Renderizamos el maestro en 256x256 y guardamos todas las resoluciones estándar
    base_img = render_retro_tidal_icon(256)
    base_img.save(target, format="ICO", sizes=list(ICON_SIZES))
    return target


if __name__ == "__main__":
    ico = generate_ico_file()
    print(f"Icono generado: {ico} ({ico.stat().st_size} bytes)")
