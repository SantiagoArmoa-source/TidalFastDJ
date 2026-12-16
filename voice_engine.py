"""Motor de Voz / TTS con Edge Neural TTS, caché SHA-256 y corte instantáneo (TidalFast DJ).

Características:
- Síntesis con Microsoft Edge Neural TTS (gratuito, sin API key) con voces brasileñas,
  multilingües y en español, velocidad configurable (defecto `+4%`) y botón de prueba de voz.
- Caché persistente en disco (`voice_cache/`) de hasta 16 MP3 nombrados por hash
  `SHA-256(voz|rate|texto)` con limpieza automática de los más antiguos.
- Reproducción con volumen independiente del DJ, corte instantáneo al detener o cambiar
  de vibe, y Audio Ducking suave gradual hasta `duck_volume` (defecto 20%).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

from audio_engine import AudioEngine
from config import BASE_DIR, LazyModule, atomic_write_bytes, settings

edge_tts = LazyModule("edge_tts")

logger = logging.getLogger(__name__)

VOICE_CACHE_DIR: Path = BASE_DIR / "voice_cache"
MAX_CACHED_MP3: int = 16
DUCK_VOLUME_MIN: float = 5.0
DUCK_VOLUME_MAX: float = 60.0

DEFAULT_VOICE_ID: str = "pt-BR-FranciscaNeural"

# Catálogo de voces neuronales disponibles en la UI (brasileñas + multilingües + español)
AVAILABLE_VOICES: tuple[tuple[str, str, str], ...] = (
    ("pt-BR-FranciscaNeural", "Francisca", "Francisca (pt-BR · Clásica)"),
    ("pt-BR-ThalitaMultilingualNeural", "Thalita", "Thalita (pt-BR · Multilingüe)"),
    ("es-AR-ElenaNeural", "Elena", "Elena (es-AR · Argentina)"),
    ("es-MX-DaliaNeural", "Dalia", "Dalia (es-MX · Neutra)"),
    ("es-ES-ElviraNeural", "Elvira", "Elvira (es-ES · España)"),
)

_VOICE_ALIASES: dict[str, str] = {
    "pt-br-franciscaneural": "pt-BR-FranciscaNeural",
    "francisca": "pt-BR-FranciscaNeural",
    "pt-br-thalitaneural": "pt-BR-ThalitaMultilingualNeural",
    "pt-br-thalitamultilingualneural": "pt-BR-ThalitaMultilingualNeural",
    "thalita": "pt-BR-ThalitaMultilingualNeural",
    "elena": "es-AR-ElenaNeural",
    "dalia": "es-MX-DaliaNeural",
    "elvira": "es-ES-ElviraNeural",
}


class VoiceEngineError(RuntimeError):
    """Error de síntesis o reproducción del motor de voz."""


_VOICE_ID_RE = re.compile(r"^[a-z]{2,3}-[A-Za-z]{2,4}(-[A-Za-z0-9]+)+$")
MAX_CUSTOM_VOICES: int = 40


def is_valid_voice_id(voice_id: object) -> bool:
    """Valida el formato `ShortName` de Edge TTS (ej. `es-AR-ElenaNeural`)."""
    return isinstance(voice_id, str) and bool(_VOICE_ID_RE.match(voice_id.strip()))


def sanitize_custom_voices(raw: object) -> list[dict[str, str]]:
    """Normaliza voces personalizadas `[{id, label}]`: valida, deduplica y excluye las integradas."""
    builtin_ids = {vid.lower() for vid, _, _ in AVAILABLE_VOICES}
    clean: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(raw, (list, tuple)):
        return clean
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("id") or "").strip()
        if not is_valid_voice_id(vid) or vid.lower() in builtin_ids or vid.lower() in seen:
            continue
        label = " ".join(str(entry.get("label") or "").split())[:40] or vid.split("-")[-1].replace("Neural", "")
        seen.add(vid.lower())
        clean.append({"id": vid, "label": label})
        if len(clean) >= MAX_CUSTOM_VOICES:
            break
    return clean


def build_voice_catalog(custom: Optional[Iterable[dict[str, str]]] = None) -> list[tuple[str, str, str]]:
    """Catálogo completo `(voice_id, etiqueta_corta, descripción)` = integradas + personalizadas."""
    catalog: list[tuple[str, str, str]] = list(AVAILABLE_VOICES)
    for entry in sanitize_custom_voices(list(custom or [])):
        catalog.append((entry["id"], entry["label"], f"{entry['label']} ({entry['id']} · personalizada)"))
    return catalog


def fetch_edge_voices(text_filter: str = "") -> list[dict[str, str]]:
    """Descarga el catálogo real de `edge_tts.list_voices()` (llamar siempre desde un hilo de fondo).

    `text_filter` filtra por subcadena (ej. `es-`) en ShortName, Locale, Gender o FriendlyName.
    """

    async def _list() -> Any:
        return await edge_tts.list_voices()

    raw = asyncio.run(_list())
    needle = (text_filter or "").strip().lower()
    voices: list[dict[str, str]] = []
    for v in raw or []:
        if not isinstance(v, dict):
            continue
        short = str(v.get("ShortName") or "").strip()
        if not is_valid_voice_id(short):
            continue
        item = {
            "ShortName": short,
            "Locale": str(v.get("Locale") or ""),
            "Gender": str(v.get("Gender") or ""),
            "FriendlyName": str(v.get("FriendlyName") or short),
        }
        haystack = " ".join(item.values()).lower()
        if needle and needle not in haystack:
            continue
        voices.append(item)
    voices.sort(key=lambda d: d["ShortName"])
    return voices


class VoiceEngine:
    """Gestiona síntesis Edge TTS con caché SHA-256 (16 MP3), ducking y corte inmediato."""

    def __init__(
        self,
        audio_engine: AudioEngine,
        *,
        voice_name: Optional[str] = None,
        rate: str = "+4%",
        duck_volume: float = 20.0,
        cache_dir: Optional[Path] = None,
    ) -> None:
        self.audio = audio_engine
        self.cache_dir: Path = Path(cache_dir) if cache_dir else VOICE_CACHE_DIR
        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._voice_name: str = self.normalize_voice(voice_name or settings.edge_tts_voice)
        self._rate: str = rate.strip() or "+4%"
        self._duck_volume: float = max(DUCK_VOLUME_MIN, min(DUCK_VOLUME_MAX, float(duck_volume)))
        self._muted: bool = False
        self._speak_seq: int = 0
        self._custom_voices: list[dict[str, str]] = []

    def set_custom_voices(self, custom: object) -> None:
        with self._lock:
            self._custom_voices = sanitize_custom_voices(custom)

    # ------------------------------------------------------------------
    # Propiedades configurables en vivo
    # ------------------------------------------------------------------

    @staticmethod
    def normalize_voice(raw_voice: str) -> str:
        cleaned = (raw_voice or DEFAULT_VOICE_ID).strip()
        return _VOICE_ALIASES.get(cleaned.lower(), cleaned)

    @property
    def voice_name(self) -> str:
        with self._lock:
            return self._voice_name

    @property
    def short_dj_name(self) -> str:
        voice = self.voice_name
        with self._lock:
            custom = list(self._custom_voices)
        for vid, short, _ in build_voice_catalog(custom):
            if vid.lower() == voice.lower():
                return f"DJ {short}"
        return "DJ AI"

    def set_voice(self, voice_name: str) -> str:
        norm = self.normalize_voice(voice_name)
        with self._lock:
            self._voice_name = norm
        return norm

    @property
    def rate(self) -> str:
        with self._lock:
            return self._rate

    def set_rate(self, rate: str) -> str:
        cleaned = rate.strip() or "+4%"
        with self._lock:
            self._rate = cleaned
        return cleaned

    @property
    def duck_volume(self) -> float:
        with self._lock:
            return self._duck_volume

    def set_duck_volume(self, value: float) -> float:
        clamped = max(DUCK_VOLUME_MIN, min(DUCK_VOLUME_MAX, float(value)))
        with self._lock:
            self._duck_volume = clamped
        return clamped

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    def set_muted(self, muted: bool) -> bool:
        with self._lock:
            self._muted = bool(muted)
        if self._muted:
            self.stop_speaking()
        return self._muted

    # ------------------------------------------------------------------
    # Síntesis Edge TTS con caché SHA-256 (hasta 16 MP3 en disco)
    # ------------------------------------------------------------------

    def _cache_path_for(self, voice: str, rate: str, text: str) -> Path:
        digest = hashlib.sha256(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.mp3"

    def _prune_cache_unlocked(self) -> None:
        """Poda interna asumiendo `self._cache_lock` adquirido."""
        if not self.cache_dir.is_dir():
            return
        entries: list[tuple[float, Path]] = []
        for path in self.cache_dir.glob("*.mp3"):
            try:
                entries.append((path.stat().st_mtime, path))
            except OSError:
                continue
        entries.sort(key=lambda item: item[0], reverse=True)
        for _, stale in entries[MAX_CACHED_MP3:]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass

    def _prune_cache(self) -> None:
        """Conserva únicamente los últimos `MAX_CACHED_MP3` (16) archivos MP3 más recientes."""
        with self._cache_lock:
            self._prune_cache_unlocked()

    def synthesize(
        self,
        text: str,
        *,
        voice_name: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        """Sintetiza el texto o devuelve al instante el MP3 cacheado por SHA-256."""
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned:
            raise VoiceEngineError("Guion vacío para síntesis de voz.")

        with self._lock:
            current_voice = self._voice_name
            current_rate = self._rate
        chosen_voice = self.normalize_voice(voice_name or current_voice)
        chosen_rate = (rate or current_rate).strip() or "+4%"
        target = self._cache_path_for(chosen_voice, chosen_rate, cleaned)

        with self._cache_lock:
            try:
                if target.is_file() and target.stat().st_size > 256:
                    try:
                        os.utime(target, None)  # Marca como usado recientemente (LRU)
                    except OSError as exc:
                        logger.debug("No se pudo actualizar mtime de caché de voz %s: %s", target.name, exc)
                    return target
            except OSError as exc:
                logger.debug("Error verificando caché de voz %s: %s", target.name, exc)

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            communicate = edge_tts.Communicate(
                text=cleaned,
                voice=chosen_voice,
                rate=chosen_rate,
                pitch="+0Hz",
                volume="+0%",
                connect_timeout=10,
                receive_timeout=45,
                max_retries=2,
            )
            buf = bytearray()
            for chunk in communicate.stream_sync():
                if chunk.get("type") == "audio":
                    data = chunk.get("data")
                    if data:
                        buf.extend(data)
        except Exception as exc:
            logger.warning("Fallo en Edge TTS (%s): %s", chosen_voice, exc)
            raise VoiceEngineError(f"Error en Edge TTS ({chosen_voice}): {exc}") from exc

        if not buf:
            raise VoiceEngineError(f"Edge TTS devolvió audio vacío para {chosen_voice}.")

        with self._cache_lock:
            try:
                atomic_write_bytes(target, bytes(buf))
            except PermissionError:
                # Si el mismo hash estuviera abierto simultáneamente, devolvemos el archivo existente si es válido
                if target.is_file() and target.stat().st_size > 256:
                    return target
                raise
            self._prune_cache_unlocked()
        return target

    # ------------------------------------------------------------------
    # Reproducción con ducking gradual, corte instantáneo y Test Voz
    # ------------------------------------------------------------------

    def speak_file(self, mp3_path: Path, *, force: bool = False) -> None:
        """Reproduce un MP3 con ducking gradual (`100% -> duck_volume -> 100%`)."""
        if self.muted and not force:
            return
        self.audio.duck_and_speak(
            mp3_path,
            duck_level=self.duck_volume,
            fade_down_seconds=0.40,
            fade_up_seconds=0.50,
            delete_after=False,  # Gestionado por caché LRU SHA-256 de máx. 16 MP3
        )

    def speak_text(self, text: str, *, force: bool = False) -> Optional[Path]:
        if self.muted and not force:
            return None
        with self._lock:
            seq = self._speak_seq
        path = self.synthesize(text)
        with self._lock:
            cancelled = (seq != self._speak_seq) or (self._muted and not force)
        if cancelled:
            return None
        self.speak_file(path, force=force)
        return path

    def test_voice(self) -> Path:
        """Sintetiza (o lee de caché) y reproduce una frase de prueba con la voz activa."""
        self.stop_speaking()
        voice = self.voice_name
        if voice.lower().startswith("pt-br"):
            sample = "Olá! Aqui é a sua DJ no TidalFast. Som em alta fidelidade e ritmo pronto pra começar!"
        else:
            sample = "¡Hola! Soy tu DJ en TidalFast. Audio en alta fidelidad listo para mezclar tu música favorita."
        path = self.synthesize(sample)
        self.speak_file(path, force=True)
        return path

    def stop_speaking(self) -> None:
        """Corta de inmediato cualquier locución en curso y restaura el volumen de la música."""
        with self._lock:
            self._speak_seq += 1
        self.audio.stop_voice()
