"""Persistencia atómica de preferencias de usuario en `user_prefs.json`.

Guarda y restaura automáticamente al abrir/cerrar la aplicación:
- Skin activo e imagen de fondo personalizada (`skin_id`, `custom_bg_image`)
- Volúmenes independientes (`music_volume`, `dj_volume`)
- Estado del DJ (`auto_dj` ON/SIN DJ, `dj_muted`)
- Voz del DJ (`voice_name`, `voice_rate`, `duck_volume`, `tracks_per_block`)
- Calidad de audio (`audio_quality`, `reload_on_quality_change`)
- Ecualizador 10 bandas (`eq_enabled`, `eq_gains`)
- Modo de ventana (`window_mode`: `full` o `mini`)
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

from config import BASE_DIR, atomic_write_text, settings
from dj_brain import (
    DEFAULT_DJ_PERSONA,
    DEFAULT_DJ_SPEECH_FREQUENCY,
    DJ_SPEECH_FREQUENCIES,
    VALID_DJ_PERSONAS,
)
from i18n import DEFAULT_LANGUAGE, VALID_LANGUAGE_CODES
from voice_engine import DUCK_VOLUME_MAX, DUCK_VOLUME_MIN, sanitize_custom_voices

logger = logging.getLogger(__name__)

DEFAULT_PREFS_FILE: Path = BASE_DIR / "user_prefs.json"
EQ_BAND_COUNT: int = 10
VALID_AUDIO_QUALITIES: tuple[str, ...] = ("HI_RES_LOSSLESS", "LOSSLESS", "HIGH", "LOW")
VALID_REPLAYGAIN_MODES: tuple[str, ...] = ("off", "track", "album")
DEFAULT_REPLAYGAIN_MODE: str = "off"
VALID_TRANSITION_FADE_MS: tuple[int, ...] = (0, 250, 500, 1000)
DEFAULT_TRANSITION_FADE_MS: int = 0
MIN_VOICE_RATE: int = -20
MAX_VOICE_RATE: int = 30
_VOICE_RATE_RE = re.compile(r"^([+-]\d+)%$")

PUBLIC_PREF_KEYS: frozenset[str] = frozenset(
    {
        "skin_id",
        "custom_bg_image",
        "music_volume",
        "dj_volume",
        "auto_dj",
        "dj_muted",
        "voice_name",
        "voice_rate",
        "duck_volume",
        "tracks_per_block",
        "audio_quality",
        "reload_on_quality_change",
        "eq_enabled",
        "eq_gains",
        "window_mode",
        "audio_device",
        "wasapi_exclusive",
        "bg_image_opacity",
        "custom_voices",
        "language",
        "close_to_tray",
        "gemini_auto_fallback",
        "sync_likes_to_tidal",
        "dj_persona",
        "dj_speech_frequency",
        "replaygain_mode",
        "transition_fade_ms",
        "device_profiles",
        "discord_rpc_enabled",
        "scrobble_listenbrainz_enabled",
        "scrobble_lastfm_enabled",
        "visualizer_live_fft",
        "visualizer_gpu_shader",
    }
)


def _clamp(val: float, lo: float, hi: float) -> float:
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"Non-finite value: {val!r}")
    return max(lo, min(hi, num))


def _validate_audio_quality(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().upper()
    return norm if norm in VALID_AUDIO_QUALITIES else None


def _validate_language(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if norm in VALID_LANGUAGE_CODES else None


def _validate_dj_persona(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if norm in VALID_DJ_PERSONAS else None


def _validate_dj_speech_frequency(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if norm in DJ_SPEECH_FREQUENCIES else None


def _validate_replaygain_mode(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if norm in VALID_REPLAYGAIN_MODES else None


def _validate_transition_fade_ms(raw: Any) -> Optional[int]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not num.is_integer():
        return None
    ival = int(num)
    return ival if ival in VALID_TRANSITION_FADE_MS else None


def _sanitize_eq_gains(raw: Any) -> Optional[list[float]]:
    if not isinstance(raw, (list, tuple)) or len(raw) != EQ_BAND_COUNT:
        return None
    if any(isinstance(g, bool) for g in raw):
        return None
    try:
        return [round(_clamp(float(g), -12.0, 12.0), 1) for g in raw]
    except (TypeError, ValueError):
        return None


def _sanitize_device_profiles(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for raw_dev_id, raw_prof in raw.items():
        if not isinstance(raw_dev_id, str):
            continue
        dev_id = raw_dev_id.strip()
        if not dev_id or not isinstance(raw_prof, dict):
            continue
        entry: dict[str, Any] = {}
        if isinstance(raw_prof.get("eq_enabled"), bool):
            entry["eq_enabled"] = raw_prof["eq_enabled"]
        gains = _sanitize_eq_gains(raw_prof.get("eq_gains"))
        if gains is not None:
            entry["eq_gains"] = gains
        if isinstance(raw_prof.get("wasapi_exclusive"), bool):
            entry["wasapi_exclusive"] = raw_prof["wasapi_exclusive"]
        rg = _validate_replaygain_mode(raw_prof.get("replaygain_mode"))
        if rg is not None:
            entry["replaygain_mode"] = rg
        if entry:
            clean[dev_id] = entry
    return clean


def _validate_voice_rate(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    m = _VOICE_RATE_RE.match(cleaned)
    if not m:
        return None
    val = int(m.group(1))
    if not (MIN_VOICE_RATE <= val <= MAX_VOICE_RATE):
        return None
    return cleaned


class UserPreferences:
    """Almacén ligero y thread-safe con guardado atómico y debounce para sliders."""

    def __init__(self, file_path: Optional[Path] = None) -> None:
        self.file_path: Path = Path(file_path) if file_path else DEFAULT_PREFS_FILE
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._save_timer: Optional[threading.Timer] = None
        self._save_gen: int = 0
        self._closed: bool = False

        # Valores por defecto
        self.skin_id: str = "winamp_classic"
        self.custom_bg_image: str = ""
        self.music_volume: float = 100.0
        self.dj_volume: float = 100.0
        self.auto_dj: Optional[bool] = None  # None -> usa has_gemini_config la primera vez
        self.dj_muted: bool = False
        self.voice_name: str = settings.edge_tts_voice
        self.voice_rate: str = "+4%"
        self.duck_volume: float = 20.0
        self.tracks_per_block: int = 5
        default_q = _validate_audio_quality(settings.tidal_preferred_quality) or "HI_RES_LOSSLESS"
        self.audio_quality: str = default_q
        self.reload_on_quality_change: bool = True
        self.eq_enabled: bool = True
        self.eq_gains: list[float] = [0.0] * EQ_BAND_COUNT
        self.window_mode: str = "full"
        self.audio_device: str = "auto"
        self.wasapi_exclusive: bool = False
        self.bg_image_opacity: Optional[float] = None  # None -> usa la opacidad del skin
        self.custom_voices: list[dict[str, str]] = []
        self.language: str = DEFAULT_LANGUAGE
        self.close_to_tray: bool = True
        self.gemini_auto_fallback: bool = True
        self.sync_likes_to_tidal: bool = False
        self.dj_persona: str = DEFAULT_DJ_PERSONA
        self.dj_speech_frequency: str = DEFAULT_DJ_SPEECH_FREQUENCY
        self.replaygain_mode: str = DEFAULT_REPLAYGAIN_MODE
        self.transition_fade_ms: int = DEFAULT_TRANSITION_FADE_MS
        self.device_profiles: dict[str, dict[str, Any]] = {}
        self.discord_rpc_enabled: bool = False
        self.scrobble_listenbrainz_enabled: bool = False
        self.scrobble_lastfm_enabled: bool = False
        self.visualizer_live_fft: bool = True
        self.visualizer_gpu_shader: bool = False

        self.load()

    def load(self) -> None:
        """Carga preferencias desde disco si el archivo existe."""
        if not self.file_path.is_file():
            return
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
        except Exception as exc:
            logger.warning("No se pudo leer %s (%s); se usarán valores por defecto.", self.file_path, exc)
            return

        with self._lock:
            if isinstance(raw.get("skin_id"), str) and raw["skin_id"].strip():
                self.skin_id = raw["skin_id"].strip()
            if isinstance(raw.get("custom_bg_image"), str):
                self.custom_bg_image = raw["custom_bg_image"].strip()
            if isinstance(raw.get("music_volume"), (int, float)) and not isinstance(raw.get("music_volume"), bool):
                try:
                    self.music_volume = round(_clamp(raw["music_volume"], 0.0, 100.0), 1)
                except (TypeError, ValueError):
                    pass
            if isinstance(raw.get("dj_volume"), (int, float)) and not isinstance(raw.get("dj_volume"), bool):
                try:
                    self.dj_volume = round(_clamp(raw["dj_volume"], 0.0, 100.0), 1)
                except (TypeError, ValueError):
                    pass
            if isinstance(raw.get("auto_dj"), bool):
                self.auto_dj = raw["auto_dj"]
            if isinstance(raw.get("dj_muted"), bool):
                self.dj_muted = raw["dj_muted"]
            if isinstance(raw.get("voice_name"), str) and raw["voice_name"].strip():
                self.voice_name = raw["voice_name"].strip()
            valid_rate = _validate_voice_rate(raw.get("voice_rate"))
            if valid_rate is not None:
                self.voice_rate = valid_rate
            elif "voice_rate" in raw:
                self.voice_rate = "+4%"
            if isinstance(raw.get("duck_volume"), (int, float)) and not isinstance(raw.get("duck_volume"), bool):
                try:
                    self.duck_volume = round(_clamp(raw["duck_volume"], DUCK_VOLUME_MIN, DUCK_VOLUME_MAX), 1)
                except (TypeError, ValueError):
                    pass
            if isinstance(raw.get("tracks_per_block"), (int, float)) and not isinstance(raw.get("tracks_per_block"), bool):
                try:
                    tval = float(raw["tracks_per_block"])
                    if math.isfinite(tval):
                        self.tracks_per_block = max(3, min(8, int(tval)))
                except (TypeError, ValueError):
                    pass
            valid_quality = _validate_audio_quality(raw.get("audio_quality"))
            if valid_quality is not None:
                self.audio_quality = valid_quality
            elif "audio_quality" in raw:
                self.audio_quality = _validate_audio_quality(settings.tidal_preferred_quality) or "HI_RES_LOSSLESS"
            if isinstance(raw.get("reload_on_quality_change"), bool):
                self.reload_on_quality_change = raw["reload_on_quality_change"]
            if isinstance(raw.get("eq_enabled"), bool):
                self.eq_enabled = raw["eq_enabled"]
            gains = _sanitize_eq_gains(raw.get("eq_gains"))
            if gains is not None:
                self.eq_gains = gains
            mode = raw.get("window_mode")
            if mode in ("full", "mini"):
                self.window_mode = mode
            if isinstance(raw.get("audio_device"), str) and raw["audio_device"].strip():
                self.audio_device = raw["audio_device"].strip()
            if isinstance(raw.get("wasapi_exclusive"), bool):
                self.wasapi_exclusive = raw["wasapi_exclusive"]
            op = raw.get("bg_image_opacity")
            if isinstance(op, (int, float)) and not isinstance(op, bool):
                try:
                    self.bg_image_opacity = round(_clamp(op, 0.0, 1.0), 2)
                except (TypeError, ValueError):
                    pass
            if "custom_voices" in raw:
                self.custom_voices = sanitize_custom_voices(raw.get("custom_voices"))
            valid_lang = _validate_language(raw.get("language"))
            if valid_lang is not None:
                self.language = valid_lang
            elif "language" in raw:
                self.language = DEFAULT_LANGUAGE
            if isinstance(raw.get("close_to_tray"), bool):
                self.close_to_tray = raw["close_to_tray"]
            if isinstance(raw.get("gemini_auto_fallback"), bool):
                self.gemini_auto_fallback = raw["gemini_auto_fallback"]
            if isinstance(raw.get("sync_likes_to_tidal"), bool):
                self.sync_likes_to_tidal = raw["sync_likes_to_tidal"]
            valid_persona = _validate_dj_persona(raw.get("dj_persona"))
            if valid_persona is not None:
                self.dj_persona = valid_persona
            elif "dj_persona" in raw:
                self.dj_persona = DEFAULT_DJ_PERSONA
            valid_freq = _validate_dj_speech_frequency(raw.get("dj_speech_frequency"))
            if valid_freq is not None:
                self.dj_speech_frequency = valid_freq
            elif "dj_speech_frequency" in raw:
                self.dj_speech_frequency = DEFAULT_DJ_SPEECH_FREQUENCY
            valid_rg = _validate_replaygain_mode(raw.get("replaygain_mode"))
            if valid_rg is not None:
                self.replaygain_mode = valid_rg
            elif "replaygain_mode" in raw:
                self.replaygain_mode = DEFAULT_REPLAYGAIN_MODE
            valid_fade = _validate_transition_fade_ms(raw.get("transition_fade_ms"))
            if valid_fade is not None:
                self.transition_fade_ms = valid_fade
            elif "transition_fade_ms" in raw:
                self.transition_fade_ms = DEFAULT_TRANSITION_FADE_MS
            if "device_profiles" in raw:
                self.device_profiles = _sanitize_device_profiles(raw.get("device_profiles"))
            if isinstance(raw.get("discord_rpc_enabled"), bool):
                self.discord_rpc_enabled = raw["discord_rpc_enabled"]
            if isinstance(raw.get("scrobble_listenbrainz_enabled"), bool):
                self.scrobble_listenbrainz_enabled = raw["scrobble_listenbrainz_enabled"]
            if isinstance(raw.get("scrobble_lastfm_enabled"), bool):
                self.scrobble_lastfm_enabled = raw["scrobble_lastfm_enabled"]
            if isinstance(raw.get("visualizer_live_fft"), bool):
                self.visualizer_live_fft = raw["visualizer_live_fft"]
            if isinstance(raw.get("visualizer_gpu_shader"), bool):
                self.visualizer_gpu_shader = raw["visualizer_gpu_shader"]

    def _snapshot_unlocked(self) -> dict[str, Any]:
        return {
            "skin_id": self.skin_id,
            "custom_bg_image": self.custom_bg_image,
            "music_volume": round(self.music_volume, 1),
            "dj_volume": round(self.dj_volume, 1),
            "auto_dj": self.auto_dj,
            "dj_muted": self.dj_muted,
            "voice_name": self.voice_name,
            "voice_rate": self.voice_rate,
            "duck_volume": round(self.duck_volume, 1),
            "tracks_per_block": int(self.tracks_per_block),
            "audio_quality": self.audio_quality,
            "reload_on_quality_change": self.reload_on_quality_change,
            "eq_enabled": self.eq_enabled,
            "eq_gains": [round(float(g), 1) for g in self.eq_gains],
            "window_mode": self.window_mode,
            "audio_device": self.audio_device,
            "wasapi_exclusive": self.wasapi_exclusive,
            "bg_image_opacity": self.bg_image_opacity,
            "custom_voices": [dict(v) for v in self.custom_voices],
            "language": self.language,
            "close_to_tray": self.close_to_tray,
            "gemini_auto_fallback": self.gemini_auto_fallback,
            "sync_likes_to_tidal": self.sync_likes_to_tidal,
            "dj_persona": self.dj_persona,
            "dj_speech_frequency": self.dj_speech_frequency,
            "replaygain_mode": self.replaygain_mode,
            "transition_fade_ms": int(self.transition_fade_ms),
            "device_profiles": {
                dev_id: {
                    k: (list(v) if isinstance(v, list) else v)
                    for k, v in prof.items()
                }
                for dev_id, prof in self.device_profiles.items()
            },
            "discord_rpc_enabled": self.discord_rpc_enabled,
            "scrobble_listenbrainz_enabled": self.scrobble_listenbrainz_enabled,
            "scrobble_lastfm_enabled": self.scrobble_lastfm_enabled,
            "visualizer_live_fft": self.visualizer_live_fft,
            "visualizer_gpu_shader": self.visualizer_gpu_shader,
        }

    def get_device_profile(self, device_id: str) -> Optional[dict[str, Any]]:
        """Devuelve una copia del perfil guardado para `device_id`, o `None` si no existe."""
        key = (device_id or "").strip()
        if not key:
            return None
        with self._lock:
            prof = self.device_profiles.get(key)
            if not isinstance(prof, dict):
                return None
            return {k: (list(v) if isinstance(v, list) else v) for k, v in prof.items()}

    def save_device_profile(
        self,
        device_id: str,
        *,
        eq_enabled: bool,
        eq_gains: Sequence[float],
        wasapi_exclusive: bool,
        replaygain_mode: str = DEFAULT_REPLAYGAIN_MODE,
        immediate: bool = True,
    ) -> None:
        """Guarda de forma validada el perfil de audio asociado a `device_id`."""
        key = (device_id or "").strip()
        if not key:
            return
        gains = _sanitize_eq_gains(list(eq_gains))
        if gains is None:
            gains = [0.0] * EQ_BAND_COUNT
        rg = _validate_replaygain_mode(replaygain_mode) or DEFAULT_REPLAYGAIN_MODE
        with self._lock:
            self.device_profiles[key] = {
                "eq_enabled": bool(eq_enabled),
                "eq_gains": gains,
                "wasapi_exclusive": bool(wasapi_exclusive),
                "replaygain_mode": rg,
            }
        if immediate:
            self.save_now()
        else:
            self._schedule_save()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_unlocked()

    def update(self, *, immediate: bool = True, **changes: Any) -> None:
        """Actualiza uno o más campos públicos permitidos y persiste a disco."""
        with self._lock:
            for key, val in changes.items():
                if not isinstance(key, str) or key.startswith("_") or key not in PUBLIC_PREF_KEYS:
                    logger.debug("Clave de preferencia ignorada: %r", key)
                    continue
                if key in ("skin_id", "voice_name", "audio_device"):
                    if isinstance(val, str) and val.strip():
                        setattr(self, key, val.strip())
                    else:
                        logger.warning("Valor inválido para %s: %r", key, val)
                elif key == "custom_bg_image":
                    if isinstance(val, str):
                        self.custom_bg_image = val.strip()
                    else:
                        logger.warning("Valor inválido para custom_bg_image: %r", val)
                elif key in ("music_volume", "dj_volume"):
                    if not isinstance(val, bool):
                        try:
                            setattr(self, key, round(_clamp(float(val), 0.0, 100.0), 1))
                        except (TypeError, ValueError):
                            logger.warning("Valor inválido para %s: %r", key, val)
                elif key == "duck_volume":
                    if not isinstance(val, bool):
                        try:
                            setattr(self, key, round(_clamp(float(val), DUCK_VOLUME_MIN, DUCK_VOLUME_MAX), 1))
                        except (TypeError, ValueError):
                            logger.warning("Valor inválido para %s: %r", key, val)
                elif key == "tracks_per_block":
                    if not isinstance(val, bool):
                        try:
                            num = float(val)
                            if not math.isfinite(num):
                                raise ValueError("non-finite")
                            setattr(self, key, max(3, min(8, int(num))))
                        except (TypeError, ValueError):
                            logger.warning("Valor inválido para %s: %r", key, val)
                elif key == "eq_gains":
                    gains = _sanitize_eq_gains(val)
                    if gains is not None:
                        self.eq_gains = gains
                    else:
                        logger.warning("Valores inválidos para eq_gains: %r", val)
                elif key == "audio_quality":
                    valid_q = _validate_audio_quality(val)
                    if valid_q is not None:
                        self.audio_quality = valid_q
                elif key == "voice_rate":
                    valid_r = _validate_voice_rate(val)
                    if valid_r is not None:
                        self.voice_rate = valid_r
                elif key == "window_mode":
                    if val in ("full", "mini"):
                        self.window_mode = str(val)
                elif key == "bg_image_opacity":
                    if val is None:
                        self.bg_image_opacity = None
                    elif not isinstance(val, bool):
                        try:
                            self.bg_image_opacity = round(_clamp(float(val), 0.0, 1.0), 2)
                        except (TypeError, ValueError):
                            logger.warning("Valor inválido para bg_image_opacity: %r", val)
                elif key == "custom_voices":
                    self.custom_voices = sanitize_custom_voices(val)
                elif key == "language":
                    valid_l = _validate_language(val)
                    if valid_l is not None:
                        self.language = valid_l
                elif key == "dj_persona":
                    valid_p = _validate_dj_persona(val)
                    if valid_p is not None:
                        self.dj_persona = valid_p
                elif key == "dj_speech_frequency":
                    valid_f = _validate_dj_speech_frequency(val)
                    if valid_f is not None:
                        self.dj_speech_frequency = valid_f
                elif key == "replaygain_mode":
                    valid_rg = _validate_replaygain_mode(val)
                    if valid_rg is not None:
                        self.replaygain_mode = valid_rg
                elif key == "transition_fade_ms":
                    valid_fade = _validate_transition_fade_ms(val)
                    if valid_fade is not None:
                        self.transition_fade_ms = valid_fade
                elif key == "device_profiles":
                    self.device_profiles = _sanitize_device_profiles(val)
                elif key == "auto_dj":
                    if val is None or isinstance(val, bool):
                        self.auto_dj = val
                elif key in (
                    "dj_muted",
                    "reload_on_quality_change",
                    "eq_enabled",
                    "wasapi_exclusive",
                    "close_to_tray",
                    "gemini_auto_fallback",
                    "sync_likes_to_tidal",
                    "discord_rpc_enabled",
                    "scrobble_listenbrainz_enabled",
                    "scrobble_lastfm_enabled",
                    "visualizer_live_fft",
                    "visualizer_gpu_shader",
                ):
                    if isinstance(val, bool):
                        setattr(self, key, val)

        if immediate:
            self.save_now()
        else:
            self._schedule_save()

    def _schedule_save(self, delay_sec: float = 0.35) -> None:
        with self._lock:
            if self._closed:
                return
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_gen += 1
            gen = self._save_gen
            timer = threading.Timer(delay_sec, self._save_from_timer, args=(gen,))
            timer.daemon = True
            self._save_timer = timer
        timer.start()

    def _save_from_timer(self, gen: int) -> None:
        with self._io_lock:
            with self._lock:
                if self._closed or gen != self._save_gen:
                    return
                self._save_timer = None
                payload = self._snapshot_unlocked()
            self._write_payload(payload)

    def _write_payload(self, payload: dict[str, Any]) -> None:
        try:
            atomic_write_text(
                self.file_path,
                json.dumps(payload, indent=2, ensure_ascii=False),
            )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("No se pudo guardar %s: %s", self.file_path, exc)

    def save_now(self) -> None:
        """Escribe `user_prefs.json` de forma atómica con archivo temporal único."""
        with self._io_lock:
            with self._lock:
                self._save_gen += 1
                if self._save_timer is not None:
                    self._save_timer.cancel()
                    self._save_timer = None
                payload = self._snapshot_unlocked()
            self._write_payload(payload)

    def close(self) -> None:
        """Cancela cualquier timer pendiente, bloquea futuros timers y persiste al cerrar."""
        with self._io_lock:
            with self._lock:
                already_closed = self._closed
                self._closed = True
                self._save_gen += 1
                if self._save_timer is not None:
                    self._save_timer.cancel()
                    self._save_timer = None
                if already_closed:
                    return
                payload = self._snapshot_unlocked()
            self._write_payload(payload)
