"""Motor de audio de alta fidelidad basado en libmpv (TidalFast DJ).

Responsabilidades:
- Descubrimiento seguro de `libmpv-2.dll` en Windows con mensaje de diagnóstico claro.
- Arquitectura dual ultraligera (`video=False`, caché acotada para <60 MB RAM):
  1. `music_player`: música Hi-Res / Lossless con soporte MPEG-DASH y EQ de 10 bandas (`lavfi`).
  2. `voice_player`: locuciones del DJ AI independientes.
- `duck_and_speak(audio_path)`: reducción suave de volumen (100% -> 25% -> 100%) thread-safe.
"""

from __future__ import annotations

import base64
import logging
import os
import platform
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from config import BASE_DIR, BUNDLE_DIR, LIBS_DIR
from i18n import tr

logger = logging.getLogger(__name__)

# Bandas clásicas estilo Winamp para ecualizador gráfico de 10 bandas (60 Hz a 16 kHz)
EQ_FREQUENCIES: tuple[int, ...] = (60, 170, 310, 600, 1000, 3000, 6000, 12000, 14000, 16000)
EQ_MIN_DB: float = -12.0
EQ_MAX_DB: float = 12.0

VALID_REPLAYGAIN_MODES: tuple[str, ...] = ("off", "track", "album")
_REPLAYGAIN_MPV_MAP: dict[str, str] = {"off": "no", "track": "track", "album": "album"}

_DLL_HANDLES: list[Any] = []


class AudioEngineError(RuntimeError):
    """Error base del motor de audio."""


class MpvLibraryNotFoundError(AudioEngineError):
    """Se lanza cuando `libmpv-2.dll` (o `libmpv`) no se encuentra disponible."""


def _get_dll_search_dirs() -> tuple[Path, ...]:
    candidates: list[Path] = [BASE_DIR, LIBS_DIR, BUNDLE_DIR, BUNDLE_DIR / "libs"]
    env_dir = os.getenv("LIBMPV_DIR", "").strip()
    if env_dir:
        candidates.insert(0, Path(env_dir))
    # Preservar orden eliminando duplicados
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return tuple(unique)


def _configure_windows_dll_paths() -> None:
    """Agrega la raíz del proyecto, `libs/` y `LIBMPV_DIR` al PATH y DLL search path en Windows."""
    if platform.system() != "Windows":
        return

    current_path = os.environ.get("PATH", "")
    path_parts = current_path.split(os.pathsep) if current_path else []
    prepend: list[str] = []

    for directory in _get_dll_search_dirs():
        if directory.is_dir():
            dir_str = str(directory)
            if dir_str not in path_parts:
                prepend.append(dir_str)
            if hasattr(os, "add_dll_directory"):
                try:
                    _DLL_HANDLES.append(os.add_dll_directory(dir_str))
                except OSError:
                    pass

    if prepend:
        os.environ["PATH"] = os.pathsep.join(prepend + path_parts)


def _build_missing_mpv_message(original_error: Exception) -> str:
    """Genera instrucciones claras para instalar `libmpv-2.dll` en Windows."""
    if platform.system() == "Windows":
        arch = platform.architecture()[0]
        return (
            "\n"
            "========================================================================\n"
            "  ERROR: No se encontró 'libmpv-2.dll' para python-mpv en Windows\n"
            "========================================================================\n"
            f"  Detalle técnico: {original_error}\n\n"
            "  Cómo solucionarlo:\n"
            "  1. Descarga el paquete 'libmpv' (build x86_64 si tu Python es 64-bit)\n"
            "     desde: https://sourceforge.net/projects/mpv-player-windows/files/libmpv/\n"
            f"     (Tu intérprete Python actual es: {arch})\n"
            "  2. Extrae el archivo 'libmpv-2.dll' del .7z descargado.\n"
            "  3. Coloca 'libmpv-2.dll' en cualquiera de estas rutas:\n"
            f"     - Raíz del proyecto: {BASE_DIR / 'libmpv-2.dll'}\n"
            f"     - Carpeta libs:      {LIBS_DIR / 'libmpv-2.dll'}\n"
            "     (También puede estar en cualquier carpeta incluida en el PATH de Windows).\n"
            "========================================================================\n"
        )
    return (
        f"No se pudo cargar libmpv ({original_error}). "
        "Instala la librería del sistema (por ejemplo: `sudo apt install libmpv2` o `brew install mpv`)."
    )


def _import_mpv() -> Any:
    """Importa `python-mpv` de forma segura con detección de `libmpv-2.dll`."""
    _configure_windows_dll_paths()
    try:
        import mpv  # type: ignore[import-untyped]

        return mpv
    except (OSError, ImportError) as exc:
        raise MpvLibraryNotFoundError(_build_missing_mpv_message(exc)) from exc


class AudioEngine:
    """Motor dual de reproducción de audio con ecualizador `lavfi` y ducking suave."""

    def __init__(
        self,
        initial_volume: float = 100.0,
        initial_voice_volume: float = 100.0,
        initial_audio_device: str = "auto",
        initial_wasapi_exclusive: bool = False,
        initial_replaygain_mode: str = "off",
    ) -> None:
        self._mpv = _import_mpv()
        self._closed = False
        self._duck_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._voice_finished = threading.Event()
        self._voice_epoch: int = 0
        self._voice_play_token: int = 0
        self._voice_armed_token: int = 0

        self._base_volume: float = self._clamp(initial_volume, 0.0, 100.0)
        self._voice_volume: float = self._clamp(initial_voice_volume, 0.0, 100.0)
        self._is_ducking: bool = False
        self._audio_device: str = (initial_audio_device or "auto").strip() or "auto"
        self._wasapi_exclusive: bool = bool(initial_wasapi_exclusive)
        self._replaygain_mode: str = self._normalize_replaygain_mode(initial_replaygain_mode)

        # Estado del ecualizador de 10 bandas
        self._eq_gains: list[float] = [0.0] * len(EQ_FREQUENCIES)
        self._eq_enabled: bool = True

        # Archivo temporal para manifiestos MPEG-DASH (.mpd) y voces DJ temporales
        self._temp_mpd_path: Optional[Path] = None
        self._temp_voice_paths: set[Path] = set()

        # Callbacks de fin natural (EOF) de pista musical para el DJ AI / cola
        self._track_end_callbacks: list[Callable[[], None]] = []

        # Instancia 1: Reproductor de música (Hi-Res FLAC / DASH + EQ lavfi)
        self.music_player = self._create_music_player()
        self.music_player.volume = self._base_volume

        # Instancia 2: Reproductor ultraligero para la voz del DJ
        self.voice_player = self._create_voice_player()
        self.voice_player.volume = self._ui_to_mpv_voice_volume(self._voice_volume)

        # Aplicar salida WASAPI guardada (con fallback seguro a 'auto' si fue desconectada)
        self.set_audio_device(self._audio_device)
        if self._wasapi_exclusive:
            self.set_wasapi_exclusive(True)
        else:
            self._apply_replaygain()

        @self.music_player.event_callback("end-file")
        def _on_music_end(event: Any) -> None:
            if self._closed or not self._is_eof_event(event):
                return
            with self._state_lock:
                callbacks = list(self._track_end_callbacks)
            for cb in callbacks:
                threading.Thread(
                    target=self._invoke_callback_safe,
                    args=(cb,),
                    name="TidalFast-EOFCallback",
                    daemon=True,
                ).start()

        @self.voice_player.event_callback("end-file")
        def _on_voice_end(event: Any) -> None:
            with self._state_lock:
                armed = self._voice_armed_token
            if armed == 0:
                return
            if self._is_stop_event(event) and not bool(getattr(self.voice_player, "idle_active", True)):
                return
            with self._state_lock:
                if self._voice_armed_token != armed:
                    return
                self._voice_armed_token = 0
            self._voice_finished.set()

    def _create_music_player(self) -> Any:
        """Crea la instancia `music_player` optimizada para audio Hi-Res, DASH y WASAPI."""
        extra_opts: dict[str, Any] = {}
        if os.name == "nt":
            extra_opts["ao"] = "wasapi"
        return self._mpv.MPV(
            video=False,
            vid="no",
            vo="null",
            osc=False,
            osd_level=0,
            audio_display="no",
            input_default_bindings=False,
            input_vo_keyboard=False,
            # Soporte robusto para manifiestos MPEG-DASH (HI_RES_LOSSLESS de TIDAL)
            audio_exclusive=False,
            volume_max=150,
            cache=True,
            demuxer_max_bytes="16MiB",
            demuxer_max_back_bytes="4MiB",
            demuxer_lavf_o='protocol_whitelist="file,http,https,tcp,tls,crypto,data,pipe",allowed_extensions=ALL',
            ytdl=False,
            **extra_opts,
        )

    def _create_voice_player(self) -> Any:
        """Crea la instancia `voice_player` optimizada para Edge TTS (48kHz estéreo compartido)."""
        extra_opts: dict[str, Any] = {}
        if os.name == "nt":
            extra_opts["ao"] = "wasapi"
        return self._mpv.MPV(
            video=False,
            vid="no",
            vo="null",
            osc=False,
            osd_level=0,
            audio_display="no",
            input_default_bindings=False,
            input_vo_keyboard=False,
            # Forzar 48kHz estéreo en WASAPI compartido evita silencios con MP3 mono 24kHz en DACs/routers
            audio_exclusive=False,
            audio_channels="stereo",
            audio_samplerate=48000,
            volume_max=150,
            mute=False,
            cache=False,
            demuxer_max_bytes="2MiB",
            demuxer_max_back_bytes="512KiB",
            ytdl=False,
            **extra_opts,
        )

    # ------------------------------------------------------------------
    # Salidas de audio WASAPI y modo Exclusivo (Bit-Perfect)
    # ------------------------------------------------------------------

    @property
    def audio_device(self) -> str:
        with self._state_lock:
            return self._audio_device

    @property
    def wasapi_exclusive(self) -> bool:
        with self._state_lock:
            return self._wasapi_exclusive

    @property
    def replaygain_mode(self) -> str:
        with self._state_lock:
            return self._replaygain_mode

    @property
    def replaygain_bypassed(self) -> bool:
        with self._state_lock:
            return self._wasapi_exclusive and self._replaygain_mode != "off"

    @property
    def eq_enabled(self) -> bool:
        with self._state_lock:
            return self._eq_enabled

    @property
    def eq_gains(self) -> list[float]:
        with self._state_lock:
            return list(self._eq_gains)

    @staticmethod
    def _normalize_replaygain_mode(mode: Any) -> str:
        if isinstance(mode, str):
            norm = mode.strip().lower()
            if norm in VALID_REPLAYGAIN_MODES:
                return norm
        return "off"

    @staticmethod
    def _mpv_replaygain_value(mode: str) -> str:
        return _REPLAYGAIN_MPV_MAP.get(mode, "no")

    def _apply_replaygain(self) -> None:
        with self._state_lock:
            exclusive = self._wasapi_exclusive
            mode = self._replaygain_mode
        mpv_val = "no" if exclusive else self._mpv_replaygain_value(mode)
        try:
            self.music_player.replaygain = mpv_val
        except Exception as exc:
            logger.warning("No se pudo establecer replaygain=%s en libmpv: %s", mpv_val, exc)

    def set_replaygain_mode(self, mode: str) -> str:
        """Configura ReplayGain (`off`/`track`/`album`); fuerza `no` en WASAPI Exclusivo."""
        self._ensure_open()
        norm = self._normalize_replaygain_mode(mode)
        with self._state_lock:
            self._replaygain_mode = norm
            exclusive = self._wasapi_exclusive
        mpv_val = "no" if exclusive else self._mpv_replaygain_value(norm)
        try:
            self.music_player.replaygain = mpv_val
        except Exception as exc:
            logger.warning("No se pudo establecer replaygain=%s en libmpv: %s", mpv_val, exc)
        logger.info("ReplayGain configurado: %s (libmpv=%s, exclusivo=%s)", norm, mpv_val, exclusive)
        return norm

    def list_audio_devices(self) -> list[tuple[str, str]]:
        """Lista los dispositivos de salida WASAPI disponibles `(device_id, descripcion)`."""
        self._ensure_open()
        out: list[tuple[str, str]] = [("auto", tr("bar.wasapi_auto"))]
        try:
            raw = self.music_player.audio_device_list or []
        except Exception:
            raw = []

        wasapi_devs: list[tuple[str, str]] = []
        other_devs: list[tuple[str, str]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "") or "").strip()
            desc = str(entry.get("description", "") or name).strip()
            if not name or name == "auto":
                continue
            if name.startswith("wasapi/"):
                wasapi_devs.append((name, desc))
            elif name != "openal":
                other_devs.append((name, desc))

        out.extend(wasapi_devs if wasapi_devs else other_devs)
        return out

    def get_audio_device_label(self, device_id: Optional[str] = None) -> str:
        target = (device_id or self.audio_device or "auto").strip()
        for dev_id, desc in self.list_audio_devices():
            if dev_id == target:
                return desc
        return tr("bar.wasapi_auto")

    def set_audio_device(self, device_id: str) -> str:
        """Cambia en caliente la salida de audio de música y voz (fallback seguro a `auto`)."""
        self._ensure_open()
        candidate = (device_id or "auto").strip() or "auto"
        if candidate != "auto":
            available_ids = {d_id for d_id, _ in self.list_audio_devices()}
            if candidate not in available_ids:
                logger.warning("Salida de audio '%s' no encontrada; usando 'auto'.", candidate)
                candidate = "auto"

        with self._state_lock:
            self._audio_device = candidate

        for player in (self.music_player, self.voice_player):
            try:
                player.audio_device = candidate
            except Exception as exc:
                logger.warning("No se pudo asignar audio_device=%s: %s", candidate, exc)

        self._reload_music_ao()
        logger.info("Salida de audio activa: %s", candidate)
        return candidate

    def set_wasapi_exclusive(self, enabled: bool) -> bool:
        """Activa o desactiva WASAPI Exclusivo (Bit-Perfect) en vivo vía `ao-reload`."""
        self._ensure_open()
        target = bool(enabled)
        with self._state_lock:
            self._wasapi_exclusive = target
            currently_ducking = self._is_ducking

        if not currently_ducking:
            try:
                self.music_player.audio_exclusive = target
            except Exception as exc:
                logger.warning("No se pudo cambiar audio_exclusive=%s: %s", target, exc)
            self._apply_replaygain()
            self._reload_music_ao()

        logger.info("WASAPI Exclusivo (Bit-Perfect): %s", "ON" if target else "OFF")
        return target

    def _reload_music_ao(self) -> None:
        """Reabre la salida de audio de `music_player` sin cortar la canción actual."""
        try:
            self.music_player.command("ao-reload")
        except Exception as exc:
            logger.warning("No se pudo reabrir la salida de audio (ao-reload): %s", exc)

    # ------------------------------------------------------------------
    # Reproducción de música (URL directa o Manifiesto MPEG-DASH)
    # ------------------------------------------------------------------

    def play_music(
        self,
        source: str,
        *,
        is_dash: bool = False,
        manifest_xml: Optional[str] = None,
        start_seconds: float = 0.0,
        start_paused: bool = False,
    ) -> None:
        """Reproduce una URL directa, archivo local o manifiesto MPEG-DASH.

        Si recibe un manifiesto DASH (`is_dash=True` o `data:application/dash+xml;base64,...`),
        escribe un archivo `.mpd` temporal para máxima compatibilidad con FFmpeg/libmpv.
        Permite iniciar directamente en `start_seconds` (útil al cambiar de calidad en caliente).
        """
        self._ensure_open()
        playback_target = source

        # Detectar data URI de DASH automáticamente si no se pasó manifest_xml
        dash_prefix = "data:application/dash+xml;base64,"
        if manifest_xml is None and source.startswith(dash_prefix):
            b64_payload = source[len(dash_prefix) :]
            manifest_xml = base64.b64decode(b64_payload).decode("utf-8")
            is_dash = True

        if is_dash and manifest_xml:
            playback_target = str(self._write_temp_mpd(manifest_xml))
            logger.debug("Reproduciendo manifiesto MPEG-DASH desde %s", playback_target)
        else:
            self._cleanup_temp_mpd()

        try:
            self.music_player.start = (
                f"+{float(start_seconds):.2f}" if start_seconds and start_seconds > 0.5 else "none"
            )
        except Exception as exc:
            logger.debug("No se pudo establecer start offset en libmpv: %s", exc)
        self.music_player.pause = bool(start_paused)
        self.music_player.play(playback_target)

    def _write_temp_mpd(self, manifest_xml: str) -> Path:
        """Escribe el manifiesto DASH en un archivo temporal gestionado por el motor."""
        self._cleanup_temp_mpd()
        fd, raw_path = tempfile.mkstemp(prefix="tidalfast_", suffix=".mpd")
        path = Path(raw_path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(manifest_xml)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        self._temp_mpd_path = path
        return path

    def _cleanup_temp_mpd(self) -> None:
        if self._temp_mpd_path is not None:
            try:
                self._temp_mpd_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_mpd_path = None

    # ------------------------------------------------------------------
    # Controles de transporte y volumen
    # ------------------------------------------------------------------

    def pause(self) -> None:
        self._ensure_open()
        self.music_player.pause = True

    def resume(self) -> None:
        self._ensure_open()
        self.music_player.pause = False

    def toggle_pause(self) -> bool:
        """Alterna pausa/reproducción y devuelve el nuevo estado `paused`."""
        self._ensure_open()
        new_state = not bool(self.music_player.pause)
        self.music_player.pause = new_state
        return new_state

    def stop_music(self) -> None:
        self._ensure_open()
        self.music_player.stop()
        self._cleanup_temp_mpd()

    def fade_out_and_pause(
        self,
        duration_seconds: float = 4.0,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Atenúa el volumen con smoothstep, pausa y restaura `_base_volume` para el próximo play."""
        def _aborted() -> bool:
            return self._closed or (cancel_check is not None and cancel_check())

        with self._state_lock:
            if _aborted():
                return False
            base_vol = self._base_volume
            raw_now = self.music_player.volume
            start_vol = float(raw_now) if raw_now is not None else base_vol

        self._ramp_music_volume(start_vol, 0.0, duration_seconds, cancel_check=_aborted)

        if _aborted():
            with self._state_lock:
                if not self._closed and not self._is_ducking:
                    self.music_player.volume = self._base_volume
            return False

        try:
            self.pause()
        finally:
            with self._state_lock:
                if not self._closed and not self._is_ducking:
                    self.music_player.volume = self._base_volume
        return True

    def fade_out_for_transition(
        self,
        fade_ms: int,
        *,
        on_faded: Optional[Callable[[], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Breve fade-out smoothstep para cambios de pista/stop.

        Ejecuta `on_faded()` con el volumen atenuado antes de restaurar `_base_volume`
        en `finally` para evitar picos audibles del tema saliente.
        Omite la atenuación limpiamente si `fade_ms <= 0`, `_closed`, `_is_ducking` o idle/pausa.
        """
        def _aborted() -> bool:
            with self._state_lock:
                closed_or_ducking = self._closed or self._is_ducking
            return closed_or_ducking or (cancel_check is not None and cancel_check())

        duration_seconds = max(0.0, min(2.0, float(max(0, int(fade_ms))) / 1000.0))
        with self._state_lock:
            closed = self._closed
            ducking = self._is_ducking
            base_vol = self._base_volume
            idle = bool(getattr(self.music_player, "idle_active", True))
            paused = bool(getattr(self.music_player, "pause", False))
            raw_now = self.music_player.volume
            start_vol = float(raw_now) if raw_now is not None else base_vol

        if closed:
            return False
        if cancel_check is not None and cancel_check():
            return False

        if duration_seconds <= 0.0 or ducking or idle or paused:
            if on_faded is not None and not closed and not (cancel_check is not None and cancel_check()):
                on_faded()
            return False

        steps = max(4, min(16, int(round(duration_seconds * 30.0))))
        try:
            self._ramp_music_volume(start_vol, 0.0, duration_seconds, steps=steps, cancel_check=_aborted)
            if _aborted():
                return False
            if on_faded is not None:
                on_faded()
            return True
        finally:
            with self._state_lock:
                if not self._closed and not self._is_ducking:
                    self.music_player.volume = self._base_volume

    def stop_voice(self) -> None:
        """Corta instantáneamente la voz del DJ y libera cualquier ducking en curso."""
        with self._state_lock:
            self._voice_epoch += 1
            self._voice_armed_token = 0
            closed = self._closed
        if closed:
            return
        self._voice_finished.set()
        try:
            self.voice_player.stop()
        except Exception:
            pass

    def seek(self, position_seconds: float) -> None:
        self._ensure_open()
        self.music_player.seek(max(0.0, float(position_seconds)), reference="absolute")

    def set_volume(self, volume: float) -> float:
        """Ajusta el volumen base de la música (0..100)."""
        self._ensure_open()
        clamped = self._clamp(volume, 0.0, 100.0)
        with self._state_lock:
            self._base_volume = clamped
            if not self._is_ducking:
                self.music_player.volume = clamped
        return clamped

    @staticmethod
    def _ui_to_mpv_voice_volume(ui_percent: float) -> float:
        """Convierte 0..100% de UI a volumen perceptual en libmpv (compensa la curva cúbica)."""
        pct = max(0.0, min(100.0, float(ui_percent)))
        if pct <= 0.0:
            return 0.0
        # Curva perceptual: 10% -> ~41 mpv (audible suave), 50% -> ~84, 100% -> 115 (claridad broadcast)
        return round(115.0 * ((pct / 100.0) ** 0.45), 1)

    def set_voice_volume(self, volume: float) -> float:
        """Ajusta de forma independiente el volumen de la voz del DJ (0..100)."""
        self._ensure_open()
        clamped = self._clamp(volume, 0.0, 100.0)
        mpv_vol = self._ui_to_mpv_voice_volume(clamped)
        with self._state_lock:
            self._voice_volume = clamped
            self.voice_player.mute = False
            self.voice_player.volume = mpv_vol
        return clamped

    @property
    def volume(self) -> float:
        if self._closed:
            return 0.0
        try:
            return float(self.music_player.volume or 0.0)
        except Exception:
            return 0.0

    @property
    def voice_volume(self) -> float:
        with self._state_lock:
            return self._voice_volume

    @property
    def time_remaining(self) -> Optional[float]:
        """Segundos restantes en la pista actual, o None si está inactivo."""
        if self._closed:
            return None
        try:
            rem = self.music_player.time_remaining
            return float(rem) if rem is not None else None
        except Exception:
            return None

    @property
    def duration(self) -> float:
        if self._closed:
            return 0.0
        try:
            return float(self.music_player.duration or 0.0)
        except Exception:
            return 0.0

    @property
    def is_playing(self) -> bool:
        if self._closed:
            return False
        try:
            return not bool(self.music_player.idle_active) and not bool(self.music_player.pause)
        except Exception:
            return False

    def register_track_end_callback(self, callback: Callable[[], None]) -> None:
        """Registra un callback invocado cuando una pista termina naturalmente (EOF)."""
        with self._state_lock:
            if callback not in self._track_end_callbacks:
                self._track_end_callbacks.append(callback)

    def unregister_track_end_callback(self, callback: Callable[[], None]) -> None:
        """Elimina un callback previamente registrado para EOF."""
        with self._state_lock:
            if callback in self._track_end_callbacks:
                self._track_end_callbacks.remove(callback)

    def get_status(self) -> dict[str, Any]:
        """Devuelve un resumen ligero del estado actual de reproducción."""
        self._ensure_open()
        paused = bool(self.music_player.pause)
        idle = bool(self.music_player.idle_active)
        position = float(self.music_player.time_pos or 0.0)
        duration = float(self.music_player.duration or 0.0)
        raw_vol = self.music_player.volume
        vol = float(raw_vol) if raw_vol is not None else 0.0
        rem = self.time_remaining
        with self._state_lock:
            base_vol = self._base_volume
            voice_vol = self._voice_volume
            ducking = self._is_ducking
            eq_enabled = self._eq_enabled
            eq_gains = list(self._eq_gains)
            rg_mode = self._replaygain_mode
            rg_bypassed = self._wasapi_exclusive and self._replaygain_mode != "off"
        return {
            "paused": paused,
            "idle": idle,
            "position": position,
            "duration": duration,
            "time_remaining": rem,
            "volume": vol,
            "base_volume": base_vol,
            "voice_volume": voice_vol,
            "ducking": ducking,
            "eq_enabled": eq_enabled,
            "eq_gains": eq_gains,
            "replaygain_mode": rg_mode,
            "replaygain_bypassed": rg_bypassed,
        }

    # ------------------------------------------------------------------
    # Ecualizador de 10 bandas usando FFmpeg `lavfi`
    # ------------------------------------------------------------------

    def set_eq_band(self, band_index: int, gain_db: float) -> None:
        """Ajusta la ganancia (en dB, de -12 a +12) de una de las 10 bandas (0..9)."""
        self._ensure_open()
        if not 0 <= band_index < len(EQ_FREQUENCIES):
            raise IndexError(
                f"band_index debe estar entre 0 y {len(EQ_FREQUENCIES) - 1}, recibido: {band_index}"
            )
        clamped = self._clamp(gain_db, EQ_MIN_DB, EQ_MAX_DB)
        with self._state_lock:
            self._eq_gains[band_index] = clamped
            af_graph = self._build_lavfi_eq_string_unlocked()
        self._apply_eq_filter_str(af_graph)

    def set_eq_gains(self, gains: Sequence[float]) -> None:
        """Configura simultáneamente las 10 bandas del ecualizador."""
        self._ensure_open()
        if len(gains) != len(EQ_FREQUENCIES):
            raise ValueError(
                f"Se requieren exactamente {len(EQ_FREQUENCIES)} valores de ganancia (recibidos: {len(gains)})."
            )
        clamped_list = [self._clamp(g, EQ_MIN_DB, EQ_MAX_DB) for g in gains]
        with self._state_lock:
            self._eq_gains = clamped_list
            af_graph = self._build_lavfi_eq_string_unlocked()
        self._apply_eq_filter_str(af_graph)

    def set_eq_enabled(self, enabled: bool) -> None:
        """Activa o desactiva (bypass bit-transparente) el ecualizador."""
        self._ensure_open()
        with self._state_lock:
            self._eq_enabled = bool(enabled)
            af_graph = self._build_lavfi_eq_string_unlocked()
        self._apply_eq_filter_str(af_graph)

    def reset_eq(self) -> None:
        """Restablece todas las bandas a 0.0 dB (bypass limpio sin DSP)."""
        self._ensure_open()
        with self._state_lock:
            self._eq_gains = [0.0] * len(EQ_FREQUENCIES)
            af_graph = self._build_lavfi_eq_string_unlocked()
        self._apply_eq_filter_str(af_graph)

    def _build_lavfi_eq_string_unlocked(self) -> str:
        if not self._eq_enabled or all(abs(g) < 0.05 for g in self._eq_gains):
            return ""
        filters = [
            f"equalizer=f={freq}:t=o:w=1:g={gain:.1f}"
            for freq, gain in zip(EQ_FREQUENCIES, self._eq_gains)
            if abs(gain) >= 0.05
        ]
        return f"lavfi=[{','.join(filters)}]" if filters else ""

    def build_lavfi_eq_string(self) -> str:
        """Construye la cadena `lavfi=[...]` para las 10 bandas activas."""
        with self._state_lock:
            return self._build_lavfi_eq_string_unlocked()

    def _apply_eq_filter(self) -> None:
        self._apply_eq_filter_str(self.build_lavfi_eq_string())

    def _apply_eq_filter_str(self, af_graph: str) -> None:
        self.music_player.af = af_graph
        logger.debug("Filtro EQ aplicado: %s", af_graph or "<bypass>")

    # ------------------------------------------------------------------
    # Ducking suave para locuciones del DJ AI
    # ------------------------------------------------------------------

    def duck_and_speak(
        self,
        audio_path: str | Path,
        *,
        duck_level: float = 25.0,
        fade_down_seconds: float = 0.45,
        fade_up_seconds: float = 0.55,
        max_wait_seconds: float = 120.0,
        delete_after: bool = False,
    ) -> None:
        """Baja suavemente `music_player.volume` al 25%, reproduce la voz del DJ y sube al 100%.

        Garantiza restauración del volumen original incluso si ocurre un error al reproducir
        el audio del DJ. Si `delete_after=True`, elimina el archivo temporal `.mp3` al finalizar.
        """
        self._ensure_open()
        voice_file = Path(audio_path)
        if not voice_file.is_file():
            raise FileNotFoundError(f"Archivo de audio del DJ no encontrado: {voice_file}")

        if delete_after:
            with self._state_lock:
                self._temp_voice_paths.add(voice_file)

        target_duck = self._clamp(duck_level, 0.0, 100.0)
        with self._state_lock:
            my_epoch = self._voice_epoch

        def _is_cancelled() -> bool:
            with self._state_lock:
                return self._closed or self._voice_epoch != my_epoch

        with self._duck_lock:
            if _is_cancelled():
                if delete_after:
                    self._remove_temp_voice_file(voice_file)
                return
            with self._state_lock:
                restore_volume = self._base_volume
                self._is_ducking = True
                temp_released_exclusive = self._wasapi_exclusive

            # Si WASAPI Exclusivo está activo, liberamos brevemente el bloqueo exclusivo del DAC
            # para que la voz del DJ pueda mezclarse en WASAPI compartido y luego restauramos Bit-Perfect.
            if temp_released_exclusive:
                try:
                    self.music_player.audio_exclusive = False
                    self._reload_music_ao()
                    time.sleep(0.12)
                except Exception:
                    pass

            # Ducking proporcional al volumen actual de la música (si MUS=45% y duck=20%, baja a ~9%)
            effective_duck = max(0.0, min(restore_volume, round(restore_volume * (target_duck / 100.0), 2)))
            raw_vol = self.music_player.volume
            current_vol = float(raw_vol) if raw_vol is not None else restore_volume

            play_token = 0
            try:
                # 1. Bajada suave proporcional
                self._ramp_music_volume(
                    current_vol,
                    effective_duck,
                    fade_down_seconds,
                    cancel_check=_is_cancelled,
                )
                if _is_cancelled():
                    return

                # 2. Drenar cualquier reproducción anterior en voice_player para evitar eventos end-file obsoletos
                if not bool(self.voice_player.idle_active):
                    try:
                        self.voice_player.stop()
                    except Exception:
                        pass
                    deadline = time.monotonic() + 0.25
                    while not bool(self.voice_player.idle_active) and time.monotonic() < deadline:
                        if _is_cancelled():
                            return
                        time.sleep(0.02)

                if _is_cancelled():
                    return

                self._voice_finished.clear()
                with self._state_lock:
                    target_voice_vol = self._ui_to_mpv_voice_volume(self._voice_volume)
                    self._voice_play_token += 1
                    play_token = self._voice_play_token
                    self._voice_armed_token = play_token
                self.voice_player.mute = False
                self.voice_player.volume = target_voice_vol
                self.voice_player.pause = False
                self.voice_player.play(str(voice_file))

                if _is_cancelled():
                    try:
                        self.voice_player.stop()
                    except Exception:
                        pass
                    return

                completed = self._voice_finished.wait(timeout=max_wait_seconds)
                if not completed and not self._closed:
                    logger.warning(
                        "Tiempo máximo (%ss) superado esperando la voz del DJ; deteniendo voice_player.",
                        max_wait_seconds,
                    )
                    self.voice_player.stop()
            finally:
                # 3. Subida suave al volumen objetivo actual (ej. 25% -> 100%)
                with self._state_lock:
                    if play_token and self._voice_armed_token == play_token:
                        self._voice_armed_token = 0
                if not self._closed:
                    with self._state_lock:
                        target_restore = self._base_volume
                    raw_now = self.music_player.volume
                    now_vol = float(raw_now) if raw_now is not None else effective_duck
                    self._ramp_music_volume(now_vol, target_restore, fade_up_seconds)
                with self._state_lock:
                    self._is_ducking = False
                    restore_exclusive = self._wasapi_exclusive
                if not self._closed and temp_released_exclusive and restore_exclusive:
                    try:
                        self.music_player.audio_exclusive = True
                        self._reload_music_ao()
                    except Exception:
                        pass
                if delete_after:
                    self._remove_temp_voice_file(voice_file)

    def _remove_temp_voice_file(self, path: Path) -> None:
        """Elimina un archivo temporal `.mp3` esperando brevemente si libmpv aún libera el handle."""
        for attempt in range(5):
            try:
                path.unlink(missing_ok=True)
                with self._state_lock:
                    self._temp_voice_paths.discard(path)
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.08)
            except OSError:
                return

    def _ramp_music_volume(
        self,
        start_vol: float,
        end_vol: float,
        duration_seconds: float,
        steps: int = 18,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Interpola suavemente (curva smoothstep) el volumen de `music_player`."""
        def _aborted() -> bool:
            return self._closed or (cancel_check is not None and cancel_check())

        if _aborted():
            return
        if duration_seconds <= 0 or steps <= 1 or abs(end_vol - start_vol) < 0.25:
            if not _aborted():
                self.music_player.volume = end_vol
            return

        step_delay = duration_seconds / steps
        delta = end_vol - start_vol
        for i in range(1, steps + 1):
            if _aborted():
                return
            t = i / steps
            # Curva smoothstep: transición natural al oído humano
            eased = t * t * (3.0 - 2.0 * t)
            self.music_player.volume = round(start_vol + delta * eased, 2)
            time.sleep(step_delay)

        if not _aborted():
            self.music_player.volume = end_vol

    def duck_and_speak_async(
        self,
        audio_path: str | Path,
        *,
        delay_seconds: float = 0.0,
        duck_level: float = 25.0,
        fade_down_seconds: float = 0.45,
        fade_up_seconds: float = 0.55,
        delete_after: bool = False,
    ) -> threading.Thread:
        """Ejecuta `duck_and_speak` en un hilo demonio sin bloquear el hilo llamador."""
        self._ensure_open()

        def _worker() -> None:
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            if self._closed:
                if delete_after:
                    self._remove_temp_voice_file(Path(audio_path))
                return
            try:
                self.duck_and_speak(
                    audio_path,
                    duck_level=duck_level,
                    fade_down_seconds=fade_down_seconds,
                    fade_up_seconds=fade_up_seconds,
                    delete_after=delete_after,
                )
            except Exception as exc:
                logger.error("Error en duck_and_speak_async: %s", exc)
                if delete_after:
                    self._remove_temp_voice_file(Path(audio_path))

        thread = threading.Thread(
            target=_worker,
            name="TidalFast-DJDuck",
            daemon=True,
        )
        thread.start()
        return thread

    def play_with_dj_intro(
        self,
        source: str,
        voice_audio_path: Optional[str | Path],
        *,
        is_dash: bool = False,
        manifest_xml: Optional[str] = None,
        intro_delay_seconds: float = 0.45,
        blocking_voice: bool = False,
        delete_voice_after: bool = False,
    ) -> Optional[threading.Thread]:
        """Inicia la pista musical y lanza la presentación del DJ con ducking suave."""
        self.play_music(source, is_dash=is_dash, manifest_xml=manifest_xml)
        if not voice_audio_path:
            return None

        if blocking_voice:
            if intro_delay_seconds > 0:
                time.sleep(intro_delay_seconds)
            if not self._closed:
                self.duck_and_speak(voice_audio_path, delete_after=delete_voice_after)
            elif delete_voice_after:
                self._remove_temp_voice_file(Path(voice_audio_path))
            return None

        return self.duck_and_speak_async(
            voice_audio_path,
            delay_seconds=intro_delay_seconds,
            delete_after=delete_voice_after,
        )

    def _is_eof_event(self, event: Any) -> bool:
        """Determina si un evento `end-file` de libmpv corresponde a fin natural (EOF)."""
        eof_code = getattr(self._mpv.MpvEventEndFile, "EOF", 0)
        try:
            if isinstance(event, dict):
                ev_data = event.get("event", event)
                return ev_data.get("reason") in (eof_code, "eof")
            data = getattr(event, "data", None)
            if data is not None:
                return getattr(data, "reason", None) in (eof_code, "eof")
            return getattr(event, "reason", None) in (eof_code, "eof")
        except Exception:
            return False

    def _is_stop_event(self, event: Any) -> bool:
        """Determina si un evento `end-file` de libmpv corresponde a una detención manual (STOP)."""
        stop_code = getattr(self._mpv.MpvEventEndFile, "STOP", 2)
        try:
            if isinstance(event, dict):
                ev_data = event.get("event", event)
                return ev_data.get("reason") in (stop_code, "stop")
            data = getattr(event, "data", None)
            if data is not None:
                return getattr(data, "reason", None) in (stop_code, "stop")
            return getattr(event, "reason", None) in (stop_code, "stop")
        except Exception:
            return False

    @staticmethod
    def _invoke_callback_safe(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as exc:
            logger.error("Error en callback de fin de pista (EOF): %s", exc)

    # ------------------------------------------------------------------
    # Ciclo de vida y limpieza de recursos
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Detiene ambos reproductores, espera salida segura de ducking y llama `mpv.terminate()`."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._voice_epoch += 1
            self._voice_armed_token = 0
            self._track_end_callbacks.clear()
        self._voice_finished.set()

        # Detener voice_player primero para liberar cualquier duck_and_speak en curso
        try:
            self.voice_player.stop()
        except Exception:
            pass

        # Esperar brevemente a que el hilo de ducking salga sin colisionar con terminate()
        acquired = self._duck_lock.acquire(timeout=1.5)
        try:
            for player in (self.voice_player, self.music_player):
                try:
                    player.stop()
                except Exception:
                    pass
                try:
                    player.terminate()
                except Exception:
                    pass
        finally:
            if acquired:
                self._duck_lock.release()

        self._cleanup_temp_mpd()
        with self._state_lock:
            pending_voices = list(self._temp_voice_paths)
            self._temp_voice_paths.clear()
        for vpath in pending_voices:
            try:
                vpath.unlink(missing_ok=True)
            except OSError:
                pass

    def _ensure_open(self) -> None:
        if self._closed:
            raise AudioEngineError("El motor de audio ya fue cerrado.")

    @staticmethod
    def _clamp(value: float, low: float, high: float) -> float:
        return max(low, min(high, float(value)))

    def __enter__(self) -> "AudioEngine":
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()
