"""Configuración central de TidalFast DJ.

Carga variables de entorno desde `.env` con un impacto mínimo en memoria
usando dataclasses con `slots=True`.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv


class LazyModule:
    """Proxy transparente que carga un módulo o atributo solo al primer acceso (compatible con mock.patch)."""

    def __init__(self, mod_name: str, attr: Optional[str] = None) -> None:
        object.__setattr__(self, "_mod_name", mod_name)
        object.__setattr__(self, "_attr", attr)
        object.__setattr__(self, "_real", None)

    def _load(self) -> Any:
        real = object.__getattribute__(self, "_real")
        if real is None:
            import importlib

            mod = importlib.import_module(object.__getattribute__(self, "_mod_name"))
            attr = object.__getattribute__(self, "_attr")
            real = getattr(mod, attr) if attr else mod
            object.__setattr__(self, "_real", real)
        return real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._load(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._load(), name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._load()(*args, **kwargs)

if getattr(sys, "frozen", False) or "__compiled__" in globals():
    # En ejecutable compilado (Nuitka --standalone o PyInstaller --onedir), los archivos
    # de usuario (.env, session.json, skins/, libs/) viven junto a TidalFastDJ.exe.
    BASE_DIR: Path = Path(sys.executable).resolve().parent
    BUNDLE_DIR: Path = Path(getattr(sys, "_MEIPASS", BASE_DIR)).resolve()
else:
    BASE_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = BASE_DIR

LIBS_DIR: Path = BASE_DIR / "libs"
ENV_FILE: Path = BASE_DIR / ".env"
APP_VERSION: str = "1.0.4"
logger = logging.getLogger(__name__)
_ENV_LOCK = threading.Lock()
_WRITE_LOCK_STRIPES: tuple[threading.Lock, ...] = tuple(threading.Lock() for _ in range(64))
_AUTO_MODEL_ALIASES: frozenset[str] = frozenset({"auto", "auto (recomendado)", "auto (recommended)"})


def normalize_gemini_model(value: Optional[str]) -> str:
    """Normaliza `GEMINI_MODEL` convirtiendo vacío, espacios o etiquetas Auto a `'auto'`."""
    clean = str(value or "").strip()
    if not clean or clean.lower() in _AUTO_MODEL_ALIASES:
        return "auto"
    return clean

# Carga .env desde la raíz del proyecto sin sobreescribir variables ya definidas en el sistema.
load_dotenv(dotenv_path=ENV_FILE, override=False)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Escribe bytes en `path` de forma atómica usando un archivo temporal único."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
        stripe = _WRITE_LOCK_STRIPES[hash(path.resolve()) & 63]
        with stripe:
            for attempt in range(4):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Escribe texto en `path` de forma atómica usando un archivo temporal único."""
    atomic_write_bytes(path, text.encode(encoding))


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Configuración inmutable de la aplicación."""

    base_dir: Path
    libs_dir: Path
    session_file: Path

    # Credencial y modelo de IA (Edge TTS no requiere API key)
    gemini_api_key: str
    gemini_model: str
    edge_tts_voice: str

    # Preferencias de streaming de TIDAL
    tidal_preferred_quality: str
    tidal_fallback_quality: str

    # Integraciones opcionales (Discord Rich Presence y Scrobbling)
    discord_client_id: str = ""
    listenbrainz_token: str = ""
    lastfm_api_key: str = ""
    lastfm_api_secret: str = ""
    lastfm_session_key: str = ""

    @property
    def has_gemini_config(self) -> bool:
        return bool(self.gemini_api_key and self.gemini_api_key != "your_gemini_api_key_here")


def _resolve_path(raw_path: str, default_name: str) -> Path:
    candidate = Path(raw_path.strip()) if raw_path.strip() else Path(default_name)
    return candidate if candidate.is_absolute() else BASE_DIR / candidate


def load_config() -> AppConfig:
    """Construye y devuelve la configuración activa desde el entorno."""
    session_raw = os.getenv("TIDAL_SESSION_FILE", "session.json")
    return AppConfig(
        base_dir=BASE_DIR,
        libs_dir=LIBS_DIR,
        session_file=_resolve_path(session_raw, "session.json"),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=normalize_gemini_model(os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")),
        edge_tts_voice=os.getenv("EDGE_TTS_VOICE", "pt-BR-FranciscaNeural").strip()
        or "pt-BR-FranciscaNeural",
        tidal_preferred_quality=os.getenv("TIDAL_PREFERRED_QUALITY", "HI_RES_LOSSLESS").strip().upper(),
        tidal_fallback_quality=os.getenv("TIDAL_FALLBACK_QUALITY", "LOSSLESS").strip().upper(),
        discord_client_id=os.getenv("DISCORD_CLIENT_ID", "").strip(),
        listenbrainz_token=os.getenv("LISTENBRAINZ_TOKEN", "").strip(),
        lastfm_api_key=os.getenv("LASTFM_API_KEY", "").strip(),
        lastfm_api_secret=os.getenv("LASTFM_API_SECRET", "").strip(),
        lastfm_session_key=os.getenv("LASTFM_SESSION_KEY", "").strip(),
    )


def save_env_setting(key: str, value: str) -> None:
    """Guarda o actualiza una clave en `.env` de forma atómica y actualiza `os.environ`."""
    clean_key = key.strip()
    if not clean_key or any(ch in clean_key for ch in ("=", "\r", "\n", " ", "\t")):
        return
    clean_val = str(value).replace("\r", "").replace("\n", "").strip()
    if clean_key == "GEMINI_MODEL":
        clean_val = normalize_gemini_model(clean_val)
    os.environ[clean_key] = clean_val

    try:
        with _ENV_LOCK:
            lines: list[str] = []
            if ENV_FILE.is_file():
                lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

            updated = False
            new_lines: list[str] = []
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k, _ = stripped.split("=", 1)
                    if k.strip() == clean_key:
                        new_lines.append(f"{clean_key}={clean_val}")
                        updated = True
                        continue
                new_lines.append(line)

            if not updated:
                new_lines.append(f"{clean_key}={clean_val}")

            atomic_write_text(ENV_FILE, "\n".join(new_lines) + "\n")
    except OSError as exc:
        # Si el directorio fuera de solo lectura, al menos queda en os.environ para la sesión
        logger.warning("No se pudo persistir %s en %s: %s", clean_key, ENV_FILE, exc)


settings: AppConfig = load_config()


def refresh_settings() -> AppConfig:
    """Recarga `settings` en caliente desde el entorno (tras `save_env_setting`) sin cambiar su identidad."""
    fresh = load_config()
    for f in fields(fresh):
        object.__setattr__(settings, f.name, getattr(fresh, f.name))
    return settings
