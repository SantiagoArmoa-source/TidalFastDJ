"""Adaptador Python seguro para Windows System Media Transport Controls (SMTC).

Carga opcionalmente `libs/tidalfast_win.dll` (C++/WinRT con ABI C plano) vía `ctypes`.
En sistemas no Windows o si la DLL no está presente, degrada limpiamente a no-op
sin bloquear ni lanzar excepciones hacia la reproducción o la interfaz.
"""

from __future__ import annotations

import ctypes
import logging
import platform
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from config import BASE_DIR, LIBS_DIR

logger = logging.getLogger(__name__)

# Constantes alineadas con `native/tidalfast_win/tidalfast_win.h`.
STATE_STOPPED = 0
STATE_PAUSED = 1
STATE_PLAYING = 2

CMD_PLAY = 1
CMD_PAUSE = 2
CMD_PLAY_PAUSE = 3
CMD_NEXT = 4
CMD_PREVIOUS = 5
CMD_STOP = 6

_CMD_NAMES: dict[int, str] = {
    CMD_PLAY: "play",
    CMD_PAUSE: "pause",
    CMD_PLAY_PAUSE: "play_pause",
    CMD_NEXT: "next",
    CMD_PREVIOUS: "previous",
    CMD_STOP: "stop",
}

_STATE_MAP: dict[str, int] = {
    "stopped": STATE_STOPPED,
    "idle": STATE_STOPPED,
    "paused": STATE_PAUSED,
    "playing": STATE_PLAYING,
}

_COMMAND_CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_void_p)


def find_native_dll(search_dirs: Optional[tuple[Path, ...]] = None) -> Optional[Path]:
    """Busca `tidalfast_win.dll` en `libs/` o junto a la raíz/ejecutable."""
    candidates_dirs = search_dirs if search_dirs is not None else (LIBS_DIR, BASE_DIR)
    for directory in candidates_dirs:
        candidate = Path(directory) / "tidalfast_win.dll"
        if candidate.is_file():
            return candidate
    return None


def _configure_library(lib: ctypes.CDLL) -> None:
    lib.tfwin_create.argtypes = [ctypes.c_size_t, _COMMAND_CB_TYPE, ctypes.c_void_p]
    lib.tfwin_create.restype = ctypes.c_void_p
    lib.tfwin_set_metadata.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.tfwin_set_metadata.restype = ctypes.c_int
    lib.tfwin_set_playback_state.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.tfwin_set_playback_state.restype = ctypes.c_int
    lib.tfwin_set_timeline.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.c_int64]
    lib.tfwin_set_timeline.restype = ctypes.c_int
    lib.tfwin_destroy.argtypes = [ctypes.c_void_p]
    lib.tfwin_destroy.restype = None
    if hasattr(lib, "tfwin_last_error"):
        lib.tfwin_last_error.argtypes = []
        lib.tfwin_last_error.restype = ctypes.c_char_p


class WindowsMediaController:
    """Controlador thread-safe de SMTC y teclas multimedia globales en Windows."""

    def __init__(
        self,
        on_command: Optional[Callable[[str], None]] = None,
        *,
        dll_path: Optional[Path] = None,
        timeline_interval_sec: float = 2.0,
        _platform_name: Optional[str] = None,
        _lib_loader: Optional[Callable[[Path], ctypes.CDLL]] = None,
    ) -> None:
        self._on_command = on_command
        self._dll_path = Path(dll_path) if dll_path is not None else None
        self._timeline_interval_sec = max(0.25, float(timeline_interval_sec))
        self._platform_name = _platform_name if _platform_name is not None else platform.system()
        self._lib_loader = _lib_loader if _lib_loader is not None else ctypes.CDLL

        self._lock = threading.RLock()
        self._lib: Optional[ctypes.CDLL] = None
        self._handle: Optional[int] = None
        self._cb_ref: Optional[ctypes._CFuncPtr] = None  # mantiene viva la función ctypes
        self._closed: bool = False
        self._warned_unavailable: bool = False

        self._last_state: Optional[int] = None
        self._last_timeline_mono: float = 0.0
        self._last_timeline_pos_ms: int = -1
        self._last_timeline_dur_ms: int = -1

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._handle is not None and not self._closed

    def _warn_once(self, message: str, *args: object) -> None:
        if not self._warned_unavailable:
            self._warned_unavailable = True
            logger.warning(message, *args)

    def _trampoline(self, command_code: int, _user_data: int) -> None:
        with self._lock:
            if self._closed:
                return
            callback = self._on_command
        cmd_name = _CMD_NAMES.get(int(command_code))
        if cmd_name is None or callback is None:
            return
        try:
            callback(cmd_name)
        except Exception:
            logger.debug("Error despachando comando SMTC %s", cmd_name, exc_info=True)

    def attach(self, hwnd: int) -> bool:
        """Asocia SMTC al `HWND` de la ventana principal. Devuelve `True` si quedó activo."""
        with self._lock:
            if self._closed:
                return False
            if self._handle is not None:
                return True
            if self._platform_name != "Windows":
                return False
            try:
                hwnd_int = int(hwnd or 0)
            except (TypeError, ValueError):
                hwnd_int = 0
            if hwnd_int <= 0:
                return False

            resolved_dll = self._dll_path if self._dll_path is not None else find_native_dll()
            if resolved_dll is None or not resolved_dll.is_file():
                self._warn_once("SMTC deshabilitado: no se encontró tidalfast_win.dll.")
                return False

            try:
                lib = self._lib_loader(str(resolved_dll))
                _configure_library(lib)
                cb = _COMMAND_CB_TYPE(self._trampoline)
                handle = lib.tfwin_create(ctypes.c_size_t(hwnd_int), cb, None)
                if not handle:
                    err_txt = ""
                    if hasattr(lib, "tfwin_last_error"):
                        raw = lib.tfwin_last_error()
                        err_txt = raw.decode("utf-8", errors="replace") if raw else ""
                    self._warn_once(
                        "No se pudo inicializar Windows SMTC (%s).",
                        err_txt or "handle nulo",
                    )
                    return False
                self._lib = lib
                self._handle = int(handle)
                self._cb_ref = cb
                self._last_state = STATE_STOPPED
                logger.info("Windows SMTC inicializado desde %s", resolved_dll)
                return True
            except Exception as exc:
                self._warn_once("SMTC deshabilitado por error al cargar tidalfast_win.dll: %s", exc)
                self._lib = None
                self._handle = None
                self._cb_ref = None
                return False

    def set_metadata(
        self,
        *,
        title: str,
        artist: str,
        album: str = "",
        cover_url: Optional[str] = None,
    ) -> bool:
        """Publica metadatos de pista en SMTC de forma segura."""
        with self._lock:
            if self._closed or self._handle is None or self._lib is None:
                return False
            lib = self._lib
            handle = self._handle
            # Forzar refresco de línea de tiempo al cambiar de pista.
            self._last_timeline_mono = 0.0
        try:
            title_b = (title or "").encode("utf-8", errors="replace")
            artist_b = (artist or "").encode("utf-8", errors="replace")
            album_b = (album or "").encode("utf-8", errors="replace")
            cover_raw = (cover_url or "").strip()
            cover_b = cover_raw.encode("utf-8", errors="replace") if cover_raw else None
            return bool(lib.tfwin_set_metadata(handle, title_b, artist_b, album_b, cover_b))
        except Exception:
            logger.debug("Error actualizando metadatos SMTC", exc_info=True)
            return False

    def set_playback_state(self, state: str | int) -> bool:
        """Actualiza el estado de reproducción (`playing`, `paused`, `stopped`)."""
        if isinstance(state, str):
            code = _STATE_MAP.get(state.strip().lower(), STATE_STOPPED)
        else:
            code = int(state) if state in (STATE_STOPPED, STATE_PAUSED, STATE_PLAYING) else STATE_STOPPED

        with self._lock:
            if self._closed or self._handle is None or self._lib is None:
                return False
            if self._last_state == code:
                return True
            lib = self._lib
            handle = self._handle
            self._last_state = code
        try:
            return bool(lib.tfwin_set_playback_state(handle, code))
        except Exception:
            logger.debug("Error actualizando estado SMTC", exc_info=True)
            return False

    def set_timeline(self, position_sec: float, duration_sec: float, *, force: bool = False) -> bool:
        """Actualiza posición y duración en SMTC aplicando throttling."""
        pos_ms = max(0, int(round(max(0.0, float(position_sec or 0.0)) * 1000.0)))
        dur_ms = max(0, int(round(max(0.0, float(duration_sec or 0.0)) * 1000.0)))
        if dur_ms > 0 and pos_ms > dur_ms:
            pos_ms = dur_ms

        now = time.monotonic()
        with self._lock:
            if self._closed or self._handle is None or self._lib is None:
                return False
            jumped = abs(pos_ms - self._last_timeline_pos_ms) >= 2500
            dur_changed = dur_ms != self._last_timeline_dur_ms
            if not force and not jumped and not dur_changed:
                if (now - self._last_timeline_mono) < self._timeline_interval_sec:
                    return True
            lib = self._lib
            handle = self._handle
            self._last_timeline_mono = now
            self._last_timeline_pos_ms = pos_ms
            self._last_timeline_dur_ms = dur_ms
        try:
            return bool(lib.tfwin_set_timeline(handle, pos_ms, dur_ms))
        except Exception:
            logger.debug("Error actualizando línea de tiempo SMTC", exc_info=True)
            return False

    def close(self) -> None:
        """Libera recursos SMTC y desregistra callbacks de forma idempotente."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            lib = self._lib
            handle = self._handle
            self._handle = None
            self._lib = None
            self._on_command = None
        if lib is not None and handle is not None:
            try:
                lib.tfwin_destroy(handle)
            except Exception:
                logger.debug("Error liberando handle SMTC", exc_info=True)
        with self._lock:
            self._cb_ref = None
