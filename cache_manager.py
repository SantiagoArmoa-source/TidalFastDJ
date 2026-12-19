"""Cálculo y limpieza segura de cachés locales de TidalFast DJ (carátulas, pistas y TTS).

Regla de seguridad: nunca se tocan `.env`, `session.json`, `user_prefs.json`, `dj_memory.db`
(ni sus archivos `-wal`/`-shm`), `dj_memory.json` ni la carpeta `skins/`. Todas las funciones son síncronas y pensadas para ejecutarse en un
hilo de fondo (la UI las invoca mediante un pool).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from config import BASE_DIR

logger = logging.getLogger(__name__)

PROTECTED_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        "session.json",
        "user_prefs.json",
        "dj_memory.json",
        "dj_memory.db",
        "dj_memory.db-wal",
        "dj_memory.db-shm",
    }
)
PROTECTED_DIR_NAMES: frozenset[str] = frozenset({"skins"})

CACHE_KEYS: tuple[str, ...] = ("covers", "tracks", "tts")


@dataclass(frozen=True)
class CacheTarget:
    """Descripción de una caché en disco: carpeta + patrones, o un archivo único."""

    key: str
    label: str
    path: Path
    is_dir: bool
    patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class CacheStats:
    items: int
    size_bytes: int


def default_targets(base_dir: Optional[Path] = None) -> dict[str, CacheTarget]:
    """Objetivos de caché estándar relativos al directorio de datos del usuario."""
    root = Path(base_dir) if base_dir else BASE_DIR
    return {
        "covers": CacheTarget(
            "covers", "Carátulas", root / "cover_cache", True, ("*.jpg", "*.tmp")
        ),
        "tracks": CacheTarget(
            "tracks", "Pistas resueltas y feed de Inicio", root / "track_cache.json", False
        ),
        "tts": CacheTarget(
            "tts", "Audio TTS temporal", root / "voice_cache", True, ("*.mp3", "*.tmp")
        ),
    }


def format_size(num_bytes: int) -> str:
    """Formatea bytes como KB / MB legibles."""
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _is_protected(path: Path) -> bool:
    if path.name.lower() in PROTECTED_NAMES:
        return True
    return any(part.lower() in PROTECTED_DIR_NAMES for part in path.parts)


def _iter_files(target: CacheTarget) -> list[Path]:
    """Archivos que pertenecen realmente a la caché (nunca protegidos)."""
    files: list[Path] = []
    try:
        if target.is_dir:
            if not target.path.is_dir() or _is_protected(target.path):
                return []
            seen: set[Path] = set()
            for pattern in target.patterns:
                for f in target.path.glob(pattern):
                    if f.is_file() and f not in seen and not _is_protected(f):
                        seen.add(f)
                        files.append(f)
        elif target.path.is_file() and not _is_protected(target.path):
            files.append(target.path)
    except OSError as exc:
        logger.debug("No se pudo listar la caché %s: %s", target.key, exc)
    return files


def compute_stats(target: CacheTarget) -> CacheStats:
    items = 0
    total = 0
    for f in _iter_files(target):
        try:
            total += f.stat().st_size
            items += 1
        except OSError:
            continue
    return CacheStats(items=items, size_bytes=total)


def clear_target(target: CacheTarget) -> CacheStats:
    """Borra únicamente los archivos de la caché y devuelve lo liberado."""
    removed = 0
    freed = 0
    for f in _iter_files(target):
        try:
            size = f.stat().st_size
            f.unlink()
            removed += 1
            freed += size
        except OSError as exc:
            logger.debug("No se pudo borrar %s: %s", f, exc)
    return CacheStats(items=removed, size_bytes=freed)
