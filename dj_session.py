"""Orquestador de Sesión por Bloques del DJ AI (TidalFast DJ).

Implementa:
- Estados: `idle`, `thinking`, `speaking`, `playing`, `paused`, `error`.
- Lock de transición para evitar que dos cambios de bloque se pisen.
- Prefetch en segundo plano al llegar a las últimas 2 canciones del bloque (IA + resolución
  en 3 pasadas en TIDAL + audio TTS). Se invalida si el usuario salta ≥2 temas o da Dislike.
- Monitor continuo (~2.5 s):
  * Detecta automáticamente escuchas completadas (≥72% -> +15 XP) y skips tempranos (<26 s -> +4 XP).
  * Dispara el siguiente bloque automáticamente al llegar al fin natural (EOF) del último tema.
  * Refresca el perfil musical del usuario cada 5 sets (mínimo cada 30 min).
- Soporte completo de transporte del bloque (Prev, Play/Pause, Stop, Next, salto por índice),
  Like (♥ +XP), Dislike (✖ NOPE), Cambiar Vibe (detecta vibe rechazada <75 s),
  Fijar Vibe (LOCK), Pedido Libre y Hablar Ahora.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from audio_analyzer import AudioAnalyzer
from audio_engine import AudioEngine
from dj_brain import (
    DEFAULT_DJ_PERSONA,
    DEFAULT_DJ_SPEECH_FREQUENCY,
    DJBrain,
    normalize_dj_persona,
    normalize_dj_speech_frequency,
)
from dj_memory import DJMemory, primary_artist_name
from i18n import tr
from tidal_engine import PlaylistSummary, StreamInfo, TidalEngine, TidalEngineError, TrackMetadata
from track_preloader import InMemoryStreamBridge, NextTrackPreloader
from voice_engine import VoiceEngine

logger = logging.getLogger(__name__)

MONITOR_INTERVAL_SECONDS: float = 2.5
COMPLETION_RATIO_THRESHOLD: float = 0.72
EARLY_SKIP_SECONDS: float = 26.0
REJECTED_VIBE_WINDOW_SECONDS: float = 75.0
PROFILE_REFRESH_EVERY_SETS: int = 5
PROFILE_REFRESH_MIN_TTL_SECONDS: float = 1800.0

SLEEP_TIMER_PRESETS_SECONDS: dict[str, Optional[float]] = {
    "off": None,
    "15m": 15 * 60.0,
    "30m": 30 * 60.0,
    "60m": 60 * 60.0,
    "end_of_block": None,
}


@dataclass(slots=True)
class CuratedBlock:
    """Bloque completo listo para reproducirse en orden."""

    vibe_title: str
    vibe_tag: str
    pillar: str
    script: str
    tracks: list[TrackMetadata]
    voice_path: Optional[Path]
    mode: str
    started_at: float = field(default_factory=time.time)
    genre_family: str = ""


class DJSession:
    """Orquestador central de sesiones continuas del AI DJ sobre TIDAL y AudioEngine."""

    def __init__(
        self,
        tidal: TidalEngine,
        audio: AudioEngine,
        memory: DJMemory,
        brain: Optional[DJBrain],
        voice: VoiceEngine,
        *,
        tracks_per_block: int = 5,
        auto_dj: bool = True,
        sync_likes_to_tidal: bool = False,
        dj_persona: str = DEFAULT_DJ_PERSONA,
        dj_speech_frequency: str = DEFAULT_DJ_SPEECH_FREQUENCY,
        transition_fade_ms: int = 0,
        audio_analyzer: Optional[AudioAnalyzer] = None,
        on_state_change: Optional[Callable[[str, str], None]] = None,
        on_block_change: Optional[Callable[[CuratedBlock, int], None]] = None,
        on_track_change: Optional[Callable[[StreamInfo, int, int], None]] = None,
        on_stats_change: Optional[Callable[[dict[str, Any]], None]] = None,
        on_script_change: Optional[Callable[[str], None]] = None,
        on_auto_dj_change: Optional[Callable[[bool], None]] = None,
        on_queue_change: Optional[Callable[[list[TrackMetadata]], None]] = None,
        on_sleep_timer_change: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.tidal = tidal
        self.audio = audio
        self.memory = memory
        self.brain = brain
        self.voice = voice

        self.on_state_change = on_state_change
        self.on_block_change = on_block_change
        self.on_track_change = on_track_change
        self.on_stats_change = on_stats_change
        self.on_script_change = on_script_change
        self.on_auto_dj_change = on_auto_dj_change
        self.on_queue_change = on_queue_change
        self.on_sleep_timer_change = on_sleep_timer_change

        self._lock = threading.RLock()
        self._transition_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._prefetch_done = threading.Event()
        self._prefetch_done.set()

        self._state: str = "idle"
        self._status_message: str = "Presiona START DJ o elige música en 🔍 EXP"
        self._tracks_per_block: int = max(3, min(8, int(tracks_per_block)))
        self._auto_dj: bool = bool(auto_dj and brain is not None)
        self._dj_persona: str = normalize_dj_persona(dj_persona)
        self._dj_speech_frequency: str = normalize_dj_speech_frequency(dj_speech_frequency)
        self._transition_fade_ms: int = self._normalize_transition_fade_ms(transition_fade_ms)
        self._tracks_since_speech: int = 0
        self._vibe_locked: bool = False
        self._active_prompt: str = ""
        self._manual_seed_context: str = ""

        # Perfil de gustos cacheado y refrescado cada 5 sets (mín. cada 30 min)
        self._taste_profile: dict[str, list[str]] = {}
        self._sets_since_profile_refresh: int = PROFILE_REFRESH_EVERY_SETS
        self._last_profile_refresh_mono: float = 0.0

        # Bloque activo y prefetch
        self._current_block: Optional[CuratedBlock] = None
        self._current_index: int = -1
        self._current_stream: Optional[StreamInfo] = None
        self._track_completed_credited: bool = False
        self._outro_cue_triggered_key: Optional[tuple[int, int, int]] = None
        self._skips_in_block: int = 0
        self._block_generation: int = 0
        self._play_request_seq: int = 0
        self._prefetched_for_gen: int = -1
        self._prefetching: bool = False
        self._prefetched_block: Optional[CuratedBlock] = None
        self._prefetch_retry_after: float = 0.0
        self._auto_advance_triggered_gen: int = -1
        self._manual_queue: deque[TrackMetadata] = deque()
        self._sync_likes_to_tidal: bool = bool(sync_likes_to_tidal)

        # Temporizador de apagado con fade-out suave
        self._sleep_mode: str = "off"
        self._sleep_deadline_mono: Optional[float] = None
        self._sleep_fade_seconds: float = 4.0
        self._sleep_timer: Optional[threading.Timer] = None
        self._sleep_timer_gen: int = 0
        self._sleep_cancel_event = threading.Event()
        self._sleep_fading: bool = False

        self._monitor_thread: Optional[threading.Thread] = None
        self._running: bool = False

        # Precargador en RAM (~10 s) de la siguiente pista (0 escritura en disco)
        self._stream_bridge = InMemoryStreamBridge()
        self._preloader = NextTrackPreloader(
            stream_resolver=self.tidal.get_track_stream,
            quality_getter=lambda: str(getattr(self.tidal, "preferred_quality_name", "HI_RES_LOSSLESS")),
        )
        # Analizador DSP opcional en segundo plano (degrada a no-op si falta tidalfast_dsp)
        self._audio_analyzer = (
            audio_analyzer
            if audio_analyzer is not None
            else AudioAnalyzer(stream_resolver=self.tidal.get_track_stream)
        )

    # ------------------------------------------------------------------
    # Propiedades y configuración en vivo
    # ------------------------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def vibe_locked(self) -> bool:
        with self._lock:
            return self._vibe_locked

    @property
    def tracks_per_block(self) -> int:
        with self._lock:
            return self._tracks_per_block

    def set_tracks_per_block(self, count: int) -> int:
        clamped = max(3, min(8, int(count)))
        with self._lock:
            self._tracks_per_block = clamped
        return clamped

    @property
    def dj_persona(self) -> str:
        with self._lock:
            return self._dj_persona

    def set_dj_persona(self, persona: str) -> str:
        with self._lock:
            self._dj_persona = normalize_dj_persona(persona)
            return self._dj_persona

    @property
    def dj_speech_frequency(self) -> str:
        with self._lock:
            return self._dj_speech_frequency

    def set_dj_speech_frequency(self, frequency: str) -> str:
        with self._lock:
            self._dj_speech_frequency = normalize_dj_speech_frequency(frequency)
            self._tracks_since_speech = 0
            return self._dj_speech_frequency

    @staticmethod
    def _normalize_transition_fade_ms(fade_ms: Any) -> int:
        if isinstance(fade_ms, bool):
            return 0
        try:
            val = int(fade_ms)
        except (TypeError, ValueError):
            return 0
        return val if val in (0, 250, 500, 1000) else 0

    @property
    def transition_fade_ms(self) -> int:
        with self._lock:
            return self._transition_fade_ms

    def set_transition_fade_ms(self, fade_ms: int) -> int:
        norm = self._normalize_transition_fade_ms(fade_ms)
        with self._lock:
            self._transition_fade_ms = norm
            return self._transition_fade_ms

    def _play_music_with_optional_fade(
        self,
        source: str,
        *,
        is_dash: bool = False,
        manifest_xml: Optional[str] = None,
        fade_transition: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        fade_ms = self.transition_fade_ms if fade_transition else 0

        def _do_play() -> None:
            self.audio.play_music(source, is_dash=is_dash, manifest_xml=manifest_xml)

        if fade_ms > 0:
            self.audio.fade_out_for_transition(fade_ms, on_faded=_do_play, cancel_check=cancel_check)
        else:
            _do_play()

    @property
    def auto_dj(self) -> bool:
        with self._lock:
            return self._auto_dj

    def set_auto_dj(self, enabled: bool) -> bool:
        """Activa o desactiva el modo DJ AI (OFF = Modo Reproductor Puro sin IA ni voz)."""
        target = bool(enabled)
        if target and self.brain is None:
            self._set_state("error", tr("session.missing_gemini_auto_dj"))
            return False
        with self._lock:
            self._auto_dj = target
        if not target:
            self.voice.stop_speaking()
            self.invalidate_prefetch()
            self._set_state(
                "playing" if self.audio.is_playing else "idle",
                tr("session.pure_player_mode"),
            )
        else:
            self._set_state(
                "playing" if self.audio.is_playing else "idle",
                tr("session.auto_dj_enabled"),
            )
        if self.on_auto_dj_change is not None:
            try:
                self.on_auto_dj_change(target)
            except Exception:
                pass
        return target

    def toggle_auto_dj(self) -> bool:
        return self.set_auto_dj(not self.auto_dj)

    def toggle_vibe_lock(self) -> bool:
        with self._lock:
            self._vibe_locked = not self._vibe_locked
            locked = self._vibe_locked
        self.invalidate_prefetch()
        msg = tr("session.vibe_locked") if locked else tr("session.vibe_unlocked")
        self._set_state(self._state, msg)
        return locked

    def set_audio_quality(self, quality_name: str, *, reload_current: bool = True) -> str:
        """Cambia la calidad de audio de TIDAL en caliente sin cortar la sesión.

        Si `reload_current=True` y hay una pista activa, recarga el stream con la nueva
        calidad conservando el segundo exacto de reproducción y el estado play/pausa.
        """
        resolved = self.tidal.set_preferred_quality(quality_name, persist=True)
        short_map = {
            "HI_RES_LOSSLESS": "MAX (Hi-Res)",
            "LOSSLESS": "CD (Lossless)",
            "HIGH": f"{tr('quality.HIGH.short')} (320k)",
            "LOW": f"{tr('quality.LOW.short')} (96k)",
        }
        nice_name = short_map.get(resolved, resolved)

        with self._lock:
            block = self._current_block
            idx = self._current_index
            cur_stream = self._current_stream

        self.clear_preload_cache()
        st = self.audio.get_status()
        if not reload_current or cur_stream is None or st["idle"]:
            self._set_state(self._state, tr("session.quality_next_track", quality=nice_name))
            return resolved

        if not self._transition_lock.acquire(timeout=3.0):
            self._set_state(self._state, tr("session.quality_next_track", quality=nice_name))
            return resolved
        try:
            pos = max(0.0, float(st["position"]))
            was_paused = bool(st["paused"])
            track_id = cur_stream.metadata.track_id
            prev_state = "paused" if was_paused else "playing"

            self._set_state(prev_state, tr("session.quality_switching", quality=nice_name))
            new_stream = self.tidal.get_track_stream(track_id)

            self.audio.play_music(
                new_stream.url,
                is_dash=new_stream.is_dash,
                manifest_xml=new_stream.manifest_xml,
                start_seconds=pos,
                start_paused=was_paused,
            )
            with self._lock:
                self._current_stream = new_stream

            if block is not None and 0 <= idx < len(block.tracks):
                self._emit_block_and_track(block, new_stream, idx)
            elif self.on_track_change is not None:
                try:
                    self.on_track_change(new_stream, max(0, idx), 1)
                except Exception:
                    pass

            self._set_state(prev_state, tr("session.quality_applied", quality=nice_name))
            self._schedule_next_track_preload()
        except Exception as exc:
            logger.warning("No se pudo recargar la pista en %s: %s", resolved, exc)
            self._set_state(self._state, tr("session.quality_apply_next", quality=nice_name))
        finally:
            self._transition_lock.release()
        return resolved

    @property
    def current_block(self) -> Optional[CuratedBlock]:
        with self._lock:
            return self._current_block

    @property
    def current_index(self) -> int:
        with self._lock:
            return self._current_index

    def get_playback_snapshot(self) -> dict[str, Any]:
        """Lectura unificada de estado (`is_playing, volume, track`)."""
        st = self.audio.get_status()
        with self._lock:
            stream = self._current_stream
        track_dict: Optional[dict[str, Any]] = None
        if stream is not None:
            m = stream.metadata
            track_dict = {
                "id": str(m.track_id),
                "name": m.title,
                "artist": m.artist,
                "album": m.album,
                "cover": m.cover_url,
                "duration_ms": int((st["duration"] or m.duration) * 1000),
                "progress_ms": int(st["position"] * 1000),
            }
        return {
            "is_playing": not st["idle"] and not st["paused"],
            "volume": st["base_volume"],
            "voice_volume": st["voice_volume"],
            "track": track_dict,
        }

    # ------------------------------------------------------------------
    # Ciclo de vida del monitor continuo (~2.5 s)
    # ------------------------------------------------------------------

    def start_monitor(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()

        self.audio.register_track_end_callback(self._on_audio_eof)
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="TidalFast-SessionMonitor",
            daemon=True,
        )
        self._monitor_thread.start()

    def shutdown(self, *, transition_timeout: float = 1.5) -> None:
        self.cancel_sleep_timer()
        with self._lock:
            self._running = False
            self._stop_event.set()
            self._play_request_seq += 1
        self.audio.unregister_track_end_callback(self._on_audio_eof)
        self.voice.stop_speaking()
        self._preloader.close()
        self._stream_bridge.close()
        self._audio_analyzer.close()
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=2.0)
        self._monitor_thread = None
        if self._transition_lock.acquire(timeout=max(0.1, float(transition_timeout))):
            self._transition_lock.release()

    # ------------------------------------------------------------------
    # Acciones principales de sesión (protegidas con `_transition_lock`)
    # ------------------------------------------------------------------

    def start_dj(self) -> None:
        """Inicia una nueva sesión AI DJ (saludo acorde a la franja horaria)."""
        if self.brain is None:
            self._set_state("error", tr("session.missing_gemini_explore"))
            return
        if not self.auto_dj:
            self.set_auto_dj(True)
        self.start_monitor()
        with self._lock:
            self._active_prompt = ""
            self._manual_seed_context = ""
        self.invalidate_prefetch()
        self._run_block_transition(mode="inicio")

    def change_vibe(self) -> None:
        """Cambia radicalmente de vibra (o renueva dentro de la misma si LOCK está activo)."""
        if self.brain is None:
            self._set_state("error", tr("session.missing_gemini_explore"))
            return
        if not self.auto_dj:
            self.set_auto_dj(True)
        self.start_monitor()
        self.voice.stop_speaking()

        # Detectar si el usuario rechaza la vibra actual (< 75 s desde el inicio del set)
        with self._lock:
            block = self._current_block
            locked = self._vibe_locked
        if block is not None and not locked:
            elapsed = time.time() - block.started_at
            if elapsed < REJECTED_VIBE_WINDOW_SECONDS:
                self.memory.record_rejected_vibe(block.vibe_tag, block.pillar)
                self._emit_stats()

        if not locked:
            with self._lock:
                self._active_prompt = ""
                self._manual_seed_context = ""

        self.invalidate_prefetch()
        target_mode = "vibe_fijada" if locked else "cambiar_vibe"
        self._run_block_transition(mode=target_mode)

    def submit_prompt(self, prompt: str) -> None:
        """Atiende un pedido libre del usuario al 100% y continúa en esa línea."""
        cleaned = prompt.strip()
        if not cleaned:
            return
        if self.brain is None:
            self._set_state("error", tr("session.missing_gemini_prompt"))
            return
        if not self.auto_dj:
            self.set_auto_dj(True)
        self.start_monitor()
        self.voice.stop_speaking()
        with self._lock:
            self._active_prompt = cleaned
            self._manual_seed_context = ""
        self.invalidate_prefetch()
        self._run_block_transition(mode="pedido_manual", user_prompt=cleaned)

    def stop_session(self) -> None:
        """Detiene música, corta voz al instante y vuelve a estado `idle`."""
        self.voice.stop_speaking()
        self.invalidate_prefetch()
        self.clear_preload_cache()
        with self._lock:
            self._play_request_seq += 1
            stop_seq = self._play_request_seq
            self._block_generation += 1
            self._current_block = None
            self._current_index = -1
            self._current_stream = None
            self._active_prompt = ""
            self._manual_seed_context = ""
            fade_ms = self._transition_fade_ms

        def _do_stop() -> None:
            try:
                self.audio.stop_music()
            except Exception:
                pass

        try:
            if fade_ms > 0:
                self.audio.fade_out_for_transition(
                    fade_ms,
                    on_faded=_do_stop,
                    cancel_check=lambda: self._stop_event.is_set() or self._play_request_seq != stop_seq,
                )
            else:
                _do_stop()
        except Exception:
            pass
        self._set_state("idle", tr("session.stopped"))

    def pause_playback(self) -> None:
        """Pausa la reproducción sincronizando el estado de la sesión."""
        st = self.audio.get_status()
        if not st["idle"] and not st["paused"]:
            self.audio.pause()
            self._set_state("paused", tr("session.paused"))

    def resume_playback(self) -> None:
        """Reanuda la reproducción sincronizando el estado de la sesión."""
        self._cancel_active_sleep_fade()
        st = self.audio.get_status()
        if st["idle"]:
            with self._lock:
                block = self._current_block
                idx = self._current_index
                auto_dj = self._auto_dj
            if block is None:
                if auto_dj:
                    self.start_dj()
                else:
                    self._set_state("idle", tr("session.choose_media"))
            elif 0 <= idx < len(block.tracks):
                self._play_index_in_current_block(idx)
            return
        if st["paused"]:
            self.audio.resume()
            with self._lock:
                block = self._current_block
            tag = block.vibe_tag if block else "PLAYING"
            self._set_state("playing", tr("session.now_playing_tag", tag=tag))

    def play_pause(self) -> None:
        st = self.audio.get_status()
        if st["idle"]:
            self._cancel_active_sleep_fade()
            with self._lock:
                block = self._current_block
                idx = self._current_index
                auto_dj = self._auto_dj
            if block is None:
                if auto_dj:
                    self.start_dj()
                else:
                    self._set_state("idle", tr("session.choose_media"))
            elif 0 <= idx < len(block.tracks):
                self._play_index_in_current_block(idx)
            return
        paused = self.audio.toggle_pause()
        if paused:
            self._set_state("paused", tr("session.paused"))
        else:
            self._cancel_active_sleep_fade()
            with self._lock:
                block = self._current_block
            tag = block.vibe_tag if block else "PLAYING"
            self._set_state("playing", tr("session.now_playing_tag", tag=tag))

    def next_track(self, *, is_dislike: bool = False) -> None:
        """Avanza priorizando la cola manual antes del bloque activo o el siguiente bloque IA."""
        self.voice.stop_speaking()
        self._evaluate_manual_skip(is_dislike=is_dislike)

        if self._drain_manual_queue_if_any(fade_transition=True):
            return

        with self._lock:
            block = self._current_block
            idx = self._current_index

        if block is None:
            if self.auto_dj:
                self.start_dj()
            return

        if idx + 1 < len(block.tracks):
            self._play_index_in_current_block(idx + 1, fade_transition=True)
        elif self._trigger_end_of_block_sleep_if_armed():
            return
        elif not self.auto_dj:
            # En Modo Reproductor Puro (sin DJ), vuelve al primer tema de la playlist cargada
            if block.tracks:
                self._play_index_in_current_block(0, fade_transition=True)
        else:
            next_mode = "vibe_fijada" if self.vibe_locked else "continuidad"
            self._run_block_transition(mode=next_mode, use_prefetch=True)

    def prev_track(self) -> None:
        """Vuelve al inicio del tema (>4 s) o al tema anterior del bloque."""
        st = self.audio.get_status()
        if st["position"] > 4.0:
            self.audio.seek(0.0)
            return
        with self._lock:
            block = self._current_block
            idx = self._current_index
        if block is not None and idx > 0:
            self.voice.stop_speaking()
            self._play_index_in_current_block(idx - 1)

    def jump_to_block_index(self, index: int) -> None:
        """Salta directamente a la pista `index` de la playlist del bloque actual."""
        with self._lock:
            block = self._current_block
        if block is None or not 0 <= index < len(block.tracks):
            return
        self.voice.stop_speaking()
        self._play_index_in_current_block(index, fade_transition=True)

    # ------------------------------------------------------------------
    # Cola manual prioritaria (Play Next / Add to Queue)
    # ------------------------------------------------------------------

    def enqueue_next(self, track: TrackMetadata) -> list[TrackMetadata]:
        """Inserta una pista al inicio de la cola manual prioritaria."""
        with self._lock:
            self._manual_queue.appendleft(track)
            snapshot = list(self._manual_queue)
        self._schedule_next_track_preload()
        self._emit_queue_change(snapshot)
        return snapshot

    def enqueue_end(self, track: TrackMetadata) -> list[TrackMetadata]:
        """Agrega una pista al final de la cola manual prioritaria."""
        with self._lock:
            self._manual_queue.append(track)
            snapshot = list(self._manual_queue)
        self._schedule_next_track_preload()
        self._emit_queue_change(snapshot)
        return snapshot

    def get_manual_queue(self) -> list[TrackMetadata]:
        """Devuelve una copia ordenada de la cola manual actual."""
        with self._lock:
            return list(self._manual_queue)

    def remove_from_queue(self, index: int) -> Optional[TrackMetadata]:
        """Elimina y devuelve la pista en `index` de la cola manual."""
        removed: Optional[TrackMetadata] = None
        with self._lock:
            if 0 <= index < len(self._manual_queue):
                items = list(self._manual_queue)
                removed = items.pop(index)
                self._manual_queue = deque(items)
            snapshot = list(self._manual_queue)
        if removed is not None:
            self._schedule_next_track_preload()
            self._emit_queue_change(snapshot)
        return removed

    def clear_manual_queue(self) -> int:
        """Vacía la cola manual y devuelve la cantidad de pistas eliminadas."""
        with self._lock:
            count = len(self._manual_queue)
            self._manual_queue.clear()
        if count:
            self._schedule_next_track_preload()
            self._emit_queue_change([])
        return count

    def _drain_manual_queue_if_any(self, *, fade_transition: bool = False) -> bool:
        """Reproduce la siguiente pista en cola manual sin mutar el bloque activo."""
        while True:
            with self._lock:
                if not self._manual_queue:
                    return False
                queued_track = self._manual_queue.popleft()
                snapshot = list(self._manual_queue)
                block = self._current_block
                idx = self._current_index
                expected_gen = self._block_generation
                self._play_request_seq += 1
                req_seq = self._play_request_seq

            self._emit_queue_change(snapshot)
            self._set_state("thinking", tr("session.queue_loading", artist=queued_track.artist, title=queued_track.title))
            try:
                stream_info = self._resolve_and_play_track(
                    queued_track.track_id,
                    fade_transition=fade_transition,
                    cancel_check=lambda g=expected_gen, s=req_seq: (
                        self._stop_event.is_set()
                        or self._play_request_seq != s
                        or self._block_generation != g
                    ),
                )
            except Exception as exc:
                logger.warning("Saltando pista en cola no reproducible '%s': %s", queued_track.title, exc)
                continue

            with self._lock:
                if (
                    self._stop_event.is_set()
                    or self._play_request_seq != req_seq
                    or self._block_generation != expected_gen
                ):
                    return True
                self._current_stream = stream_info
                self._track_completed_credited = False
                block = self._current_block
                idx = self._current_index

            self.memory.record_track_played(queued_track.track_id, queued_track.title, queued_track.artist)
            if self.on_track_change is not None:
                try:
                    total = len(block.tracks) if block is not None else 1
                    display_idx = max(0, idx)
                    self.on_track_change(stream_info, display_idx, total)
                except Exception as exc:
                    logger.debug("Error en on_track_change (cola): %s", exc)
            self._set_state("playing", tr("session.queue_playing", artist=queued_track.artist, title=queued_track.title))
            self._schedule_next_track_preload()
            return True

    # ------------------------------------------------------------------
    # Temporizador de apagado (Sleep Timer) con fade-out suave
    # ------------------------------------------------------------------

    def get_sleep_timer_state(self) -> dict[str, Any]:
        with self._lock:
            mode = self._sleep_mode
            deadline = self._sleep_deadline_mono
            fading = self._sleep_fading
        remaining: Optional[float] = None
        if deadline is not None:
            remaining = max(0.0, deadline - time.monotonic())
        return {
            "mode": mode,
            "active": mode != "off",
            "fading": fading,
            "remaining_seconds": remaining,
        }

    def set_sleep_timer(
        self,
        mode: str,
        *,
        duration_seconds: Optional[float] = None,
        fade_seconds: float = 4.0,
    ) -> None:
        """Activa o desactiva el sleep timer (`off`, `15m`, `30m`, `60m`, `end_of_block`)."""
        norm = (mode or "off").strip().lower()
        if norm not in SLEEP_TIMER_PRESETS_SECONDS:
            raise ValueError(f"Preset de sleep timer inválido: {mode!r}")
        if norm == "off":
            self.cancel_sleep_timer()
            return

        fade_val = max(0.0, float(fade_seconds))
        target_dur = duration_seconds if duration_seconds is not None else SLEEP_TIMER_PRESETS_SECONDS[norm]

        with self._lock:
            if self._sleep_timer is not None:
                self._sleep_timer.cancel()
                self._sleep_timer = None
            self._sleep_cancel_event.set()
            self._sleep_timer_gen += 1
            gen = self._sleep_timer_gen
            cancel_ev = threading.Event()
            self._sleep_cancel_event = cancel_ev
            self._sleep_mode = norm
            self._sleep_fade_seconds = fade_val
            self._sleep_fading = False
            if target_dur is not None:
                wait_sec = max(0.0, float(target_dur))
                self._sleep_deadline_mono = time.monotonic() + wait_sec
                timer = threading.Timer(
                    wait_sec,
                    self._execute_sleep_timer_expiration,
                    args=(gen, cancel_ev, fade_val),
                )
                timer.daemon = True
                self._sleep_timer = timer
            else:
                self._sleep_deadline_mono = None
                timer = None

        self._emit_sleep_timer_state()
        if timer is not None:
            timer.start()

    def cancel_sleep_timer(self) -> None:
        """Cancela cualquier timer pendiente o fade-out en curso."""
        with self._lock:
            timer = self._sleep_timer
            self._sleep_timer = None
            self._sleep_cancel_event.set()
            self._sleep_timer_gen += 1
            self._sleep_mode = "off"
            self._sleep_deadline_mono = None
            self._sleep_fading = False
        if timer is not None:
            timer.cancel()
        self._emit_sleep_timer_state()

    def _cancel_active_sleep_fade(self) -> None:
        """Aborta únicamente si hay un fade-out de sleep timer activo (al reanudar manualmente)."""
        with self._lock:
            if not self._sleep_fading:
                return
            self._sleep_cancel_event.set()
            self._sleep_timer_gen += 1
            self._sleep_timer = None
            self._sleep_mode = "off"
            self._sleep_deadline_mono = None
            self._sleep_fading = False
        self._emit_sleep_timer_state()

    def _trigger_end_of_block_sleep_if_armed(self) -> bool:
        with self._lock:
            if self._sleep_mode != "end_of_block":
                return False
            gen = self._sleep_timer_gen
            cancel_ev = self._sleep_cancel_event
            fade_sec = self._sleep_fade_seconds
        self._execute_sleep_timer_expiration(gen, cancel_ev, fade_sec)
        return True

    def _execute_sleep_timer_expiration(
        self,
        expected_gen: int,
        cancel_ev: threading.Event,
        fade_seconds: float,
    ) -> None:
        with self._lock:
            if (
                expected_gen != self._sleep_timer_gen
                or self._stop_event.is_set()
                or cancel_ev.is_set()
            ):
                return
            self._sleep_fading = True
            self._sleep_timer = None
        self._emit_sleep_timer_state()

        # Safeguard 1: detener cualquier locución del DJ antes de iniciar el fade-out
        did_pause = False
        try:
            self.voice.stop_speaking()
            did_pause = self.audio.fade_out_and_pause(
                fade_seconds,
                cancel_check=lambda: self._stop_event.is_set() or cancel_ev.is_set(),
            )
        finally:
            with self._lock:
                if expected_gen == self._sleep_timer_gen:
                    self._sleep_fading = False
                    self._sleep_mode = "off"
                    self._sleep_deadline_mono = None
                    self._sleep_timer = None
            self._emit_sleep_timer_state()
        if did_pause and not self._stop_event.is_set() and not cancel_ev.is_set():
            self._set_state("paused", tr("session.sleep_ended"))

    # ------------------------------------------------------------------
    # Feedback explícito (♥ +XP y ✖ NOPE), sync TIDAL e intervención
    # ------------------------------------------------------------------

    def set_sync_likes_to_tidal(self, enabled: bool) -> None:
        with self._lock:
            self._sync_likes_to_tidal = bool(enabled)

    @property
    def sync_likes_to_tidal(self) -> bool:
        with self._lock:
            return self._sync_likes_to_tidal

    def like_current_track(self) -> None:
        with self._lock:
            stream = self._current_stream
            block = self._current_block
            should_sync = self._sync_likes_to_tidal
        if stream is None:
            return
        meta = stream.metadata
        self.memory.record_like(
            meta.track_id,
            meta.title,
            meta.artist,
            vibe_tag=block.vibe_tag if block else "",
            pillar=block.pillar if block else "",
        )
        self._emit_stats()
        self._set_state(self._state, f"♥ +30 XP · {meta.artist} — {meta.title}")

        if should_sync:
            track_id = meta.track_id
            artist = meta.artist
            title = meta.title

            def _sync_worker() -> None:
                try:
                    self.tidal.add_favorite_track(track_id)
                except TidalEngineError as exc:
                    logger.warning("No se pudo sincronizar ♥ en TIDAL (%s): %s", track_id, exc)
                    self._set_state(
                        self._state,
                        tr("session.like_sync_failed", artist=artist, title=title),
                    )
                except Exception as exc:
                    logger.warning("Error inesperado sincronizando ♥ en TIDAL (%s): %s", track_id, exc)
                    self._set_state(
                        self._state,
                        tr("session.like_sync_failed", artist=artist, title=title),
                    )

            threading.Thread(
                target=_sync_worker,
                name=f"TidalFast-SyncLike-{track_id}",
                daemon=True,
            ).start()

    def save_current_block_as_playlist(self) -> PlaylistSummary:
        """Crea una playlist real en TIDAL con las pistas del bloque activo."""
        with self._lock:
            block = self._current_block
        if block is None or not block.tracks:
            raise TidalEngineError(tr("session.err_no_active_block"))
        title = (block.vibe_title or "TidalFast DJ Block").strip()
        desc = f"TidalFast AI DJ · {block.vibe_tag}".strip()
        track_ids = [t.track_id for t in block.tracks]
        return self.tidal.create_playlist_from_tracks(title, desc, track_ids)

    def dislike_current_track(self) -> None:
        with self._lock:
            stream = self._current_stream
            block = self._current_block
        if stream is None:
            return
        meta = stream.metadata
        self.memory.record_dislike(
            meta.track_id,
            meta.title,
            meta.artist,
            vibe_tag=block.vibe_tag if block else "",
            pillar=block.pillar if block else "",
        )
        self.invalidate_prefetch()
        self._emit_stats()
        self._set_state(self._state, tr("session.dislike_skipping", artist=meta.artist))
        self.next_track(is_dislike=True)

    def speak_now(self) -> None:
        """Intervención espontánea inmediata ('Hablar ahora' / tecla D)."""
        if self.brain is None:
            self._set_state("error", tr("session.missing_gemini_voice"))
            return
        with self._lock:
            stream = self._current_stream
            block = self._current_block
            prompt = self._active_prompt or self._manual_seed_context
            persona = self._dj_persona
            next_meta = self._peek_next_track_unlocked()
        cur_label = (
            f"{stream.metadata.artist} - {stream.metadata.title}" if stream is not None else ""
        )
        next_label = f"{next_meta.artist} - {next_meta.title}" if next_meta is not None else ""
        album_name = str(getattr(stream.metadata, "album", "") or "") if stream is not None else ""
        track_year = getattr(stream.metadata, "year", None) if stream is not None else None
        vibe_title = block.vibe_title if block is not None else tr("session.default_vibe_title")
        self._set_state("thinking", tr("session.dj_preparing_comment", dj=self.voice.short_dj_name))
        try:
            script = self.brain.generate_live_intervention(
                current_track=cur_label,
                vibe_title=vibe_title,
                next_track=next_label,
                album=album_name,
                year=track_year,
                user_prompt=prompt,
                voice_name=self.voice.voice_name,
                persona=persona,
            )
            self._emit_script(script)
            mp3_path = self.voice.synthesize(script)
            self._set_state("speaking", tr("session.dj_on_air", dj=self.voice.short_dj_name))
            self.voice.speak_file(mp3_path, force=True)
            tag = block.vibe_tag if block else "LIVE"
            self._set_state("playing" if self.audio.is_playing else "idle", tr("session.dj_in_booth", tag=tag))
        except Exception as exc:
            logger.error("Error en speak_now: %s", exc)
            self._set_state("error", tr("session.voice_error", error=exc))

    def play_manual_track(
        self,
        track: TrackMetadata,
        *,
        playlist_tracks: Optional[list[TrackMetadata]] = None,
        source_title: str = "Explorador",
    ) -> None:
        """Reproduce una pista (y carga toda su lista/álbum/favoritos en la PLAYLIST)."""
        self.start_monitor()
        self.voice.stop_speaking()
        with self._lock:
            self._play_request_seq += 1
            req_seq = self._play_request_seq
        self.clear_preload_cache()
        self._set_state("thinking", tr("session.loading_track", artist=track.artist, title=track.title))
        stream_info = self.tidal.get_track_stream(track.track_id)

        queue_tracks = list(playlist_tracks) if playlist_tracks else [stream_info.metadata]
        start_idx = 0
        for i, item in enumerate(queue_tracks):
            if item.track_id == track.track_id:
                queue_tracks[i] = stream_info.metadata
                start_idx = i
                break
        else:
            queue_tracks.insert(0, stream_info.metadata)
            start_idx = 0

        pure_mode = not self.auto_dj
        tag = "PLAYER" if pure_mode else tr("session.explore_tag")
        script_msg = (
            tr("session.manual_script_pure", source=source_title, count=len(queue_tracks))
            if pure_mode
            else tr("session.manual_script_dj", source=source_title, count=len(queue_tracks), dj=self.voice.short_dj_name)
        )
        manual_block = CuratedBlock(
            vibe_title=source_title,
            vibe_tag=tag,
            pillar="pedido_usuario",
            script=script_msg,
            tracks=queue_tracks,
            voice_path=None,
            mode="pedido_manual",
        )
        seed_labels = [f"{track.artist} - {track.title}"]
        seen_seed_artists = {primary_artist_name(track.artist).lower()}
        for item in queue_tracks[start_idx + 1 :] + queue_tracks[:start_idx]:
            if len(seed_labels) >= 4:
                break
            p_art = primary_artist_name(item.artist).lower()
            if p_art and p_art not in seen_seed_artists:
                seen_seed_artists.add(p_art)
                seed_labels.append(f"{item.artist} - {item.title}")

        with self._lock:
            if self._stop_event.is_set() or self._play_request_seq != req_seq:
                return
            self._current_block = manual_block
            self._current_index = start_idx
            self._current_stream = stream_info
            self._track_completed_credited = False
            self._skips_in_block = 0
            self._block_generation += 1
            self._prefetched_block = None
            self._prefetched_for_gen = -1
            self._prefetch_retry_after = 0.0
            self._auto_advance_triggered_gen = -1
            self._active_prompt = ""
            self._manual_seed_context = (
                "Mantener estrictamente el mismo género, subgénero y estética musical de: "
                + ", ".join(seed_labels)
            )

        self._play_music_with_optional_fade(
            stream_info.url,
            is_dash=stream_info.is_dash,
            manifest_xml=stream_info.manifest_xml,
            fade_transition=True,
            cancel_check=lambda s=req_seq: self._stop_event.is_set() or self._play_request_seq != s,
        )
        with self._lock:
            if self._stop_event.is_set() or self._play_request_seq != req_seq:
                return
        self.memory.record_track_played(track.track_id, track.title, track.artist)
        self._emit_block_and_track(manual_block, stream_info, start_idx)
        self._emit_script(manual_block.script)
        self._set_state("playing", tr("session.now_playing_tag", tag=source_title))
        self._schedule_next_track_preload()

    # ------------------------------------------------------------------
    # Precarga en RAM de la siguiente pista (0 escritura en disco)
    # ------------------------------------------------------------------

    def get_preload_stats(self) -> dict[str, Any]:
        """Devuelve estado y bytes en RAM del buffer de precarga de la siguiente pista."""
        return self._preloader.get_stats()

    def clear_preload_cache(self) -> int:
        """Cancela cualquier precarga en curso y libera inmediatamente el buffer RAM."""
        self._stream_bridge.clear_active()
        return self._preloader.cancel_and_clear()

    def _peek_next_track_unlocked(self) -> Optional[TrackMetadata]:
        """Identifica la próxima pista a reproducir sin mutar la cola."""
        if self._manual_queue:
            return self._manual_queue[0]
        block = self._current_block
        idx = self._current_index
        if block is None or not block.tracks:
            return None
        if 0 <= idx + 1 < len(block.tracks):
            return block.tracks[idx + 1]
        if not self._auto_dj and len(block.tracks) > 1:
            return block.tracks[0]
        if self._prefetched_block is not None and self._prefetched_block.tracks:
            return self._prefetched_block.tracks[0]
        return None

    def _schedule_next_track_preload(self) -> None:
        if self._stop_event.is_set():
            return
        with self._lock:
            next_track = self._peek_next_track_unlocked()
        self._preloader.schedule(next_track)
        if next_track is not None:
            self._audio_analyzer.schedule(
                int(getattr(next_track, "track_id", 0) or 0),
                float(getattr(next_track, "duration", 0.0) or 0.0),
            )

    def _resolve_and_play_track(
        self,
        track_id: int,
        *,
        fade_transition: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> StreamInfo:
        """Reproduce usando el buffer RAM precargado (directo o DASH) o fallback normal."""
        quality = str(getattr(self.tidal, "preferred_quality_name", ""))
        preloaded = self._preloader.consume(track_id, quality=quality)
        if preloaded is not None:
            try:
                if preloaded.dash_segments and preloaded.stream_info.is_dash:
                    rewritten_xml = self._stream_bridge.register_dash(preloaded)
                    if rewritten_xml:
                        self._play_music_with_optional_fade(
                            preloaded.stream_info.url,
                            is_dash=True,
                            manifest_xml=rewritten_xml,
                            fade_transition=fade_transition,
                            cancel_check=cancel_check,
                        )
                        return preloaded.stream_info
                if preloaded.buffer and not preloaded.stream_info.is_dash:
                    loopback_url = self._stream_bridge.register(preloaded)
                    self._play_music_with_optional_fade(
                        loopback_url,
                        is_dash=False,
                        manifest_xml=None,
                        fade_transition=fade_transition,
                        cancel_check=cancel_check,
                    )
                    return preloaded.stream_info
                preloaded.clear_payload()
                self._stream_bridge.clear_active()
                self._play_music_with_optional_fade(
                    preloaded.stream_info.url,
                    is_dash=preloaded.stream_info.is_dash,
                    manifest_xml=preloaded.stream_info.manifest_xml,
                    fade_transition=fade_transition,
                    cancel_check=cancel_check,
                )
                return preloaded.stream_info
            except Exception as exc:
                logger.debug("Fallback a streaming normal tras aviso en buffer RAM: %s", exc)
                preloaded.clear_payload()
                self._stream_bridge.clear_active()

        self._stream_bridge.clear_active()
        stream_info = self.tidal.get_track_stream(track_id)
        self._play_music_with_optional_fade(
            stream_info.url,
            is_dash=stream_info.is_dash,
            manifest_xml=stream_info.manifest_xml,
            fade_transition=fade_transition,
            cancel_check=cancel_check,
        )
        return stream_info

    # ------------------------------------------------------------------
    # Generación de bloques, prefetch y resolución 3-pasadas
    # ------------------------------------------------------------------

    def invalidate_prefetch(self) -> None:
        with self._lock:
            self._prefetched_block = None
            self._prefetched_for_gen = -1
            self._prefetch_retry_after = 0.0
        self._preloader.cancel_and_clear()

    def _ensure_taste_profile(self, *, force: bool = False) -> dict[str, list[str]]:
        now_mono = time.monotonic()
        with self._lock:
            elapsed = now_mono - self._last_profile_refresh_mono
            need_refresh = (
                force
                or not self._taste_profile
                or (
                    self._sets_since_profile_refresh >= PROFILE_REFRESH_EVERY_SETS
                    and elapsed >= PROFILE_REFRESH_MIN_TTL_SECONDS
                )
            )
        if need_refresh:
            try:
                profile = self.tidal.get_taste_profile()
                with self._lock:
                    self._taste_profile = profile
                    self._sets_since_profile_refresh = 0
                    self._last_profile_refresh_mono = time.monotonic()
                logger.info(
                    "Perfil musical TIDAL refrescado (%d artistas, %d tracks, %d etiquetas).",
                    len(profile.get("artists", [])),
                    len(profile.get("tracks", [])),
                    len(profile.get("genres", [])),
                )
            except Exception as exc:
                logger.warning("No se pudo refrescar perfil musical: %s", exc)
        with self._lock:
            return dict(self._taste_profile)

    def _build_curated_block(self, *, mode: str, user_prompt: str = "") -> CuratedBlock:
        """Construye un bloque completo: perfil -> Gemini -> TIDAL 3-pasadas + Edge TTS en paralelo."""
        if self.brain is None:
            raise RuntimeError("DJBrain no inicializado (falta GEMINI_API_KEY).")
        profile = self._ensure_taste_profile()

        with self._lock:
            cur_block = self._current_block
            cur_stream = self._current_stream
            tracks_count = self._tracks_per_block
            effective_prompt = user_prompt or self._active_prompt
            manual_seed = "" if effective_prompt else self._manual_seed_context
            persona = self._dj_persona
            next_meta = self._peek_next_track_unlocked()

        block_artists = (
            [primary_artist_name(t.artist) for t in cur_block.tracks] if cur_block else []
        )
        block_track_ids = [t.track_id for t in cur_block.tracks] if cur_block else []
        block_track_pairs = [(t.artist, t.title) for t in cur_block.tracks] if cur_block else []
        block_track_labels = [f"{t.artist} - {t.title}" for t in cur_block.tracks] if cur_block else []

        recent_artists_set = self.memory.get_recent_artists(extra_block_artists=block_artists)
        recent_artists_ordered = self.memory.get_recent_artists_ordered(
            extra_block_artists=block_artists,
            limit=55,
        )
        excluded_ids = self.memory.get_excluded_track_ids(extra_ids=block_track_ids)
        excluded_keys = self.memory.get_excluded_track_keys(extra_tracks=block_track_pairs)

        taste_sample = self.tidal.sample_taste_profile(
            profile,
            is_vibe_change=(mode == "cambiar_vibe"),
            recent_artists=recent_artists_set,
            excluded_track_keys=excluded_keys,
        )

        cur_label = (
            f"{cur_stream.metadata.artist} - {cur_stream.metadata.title}"
            if cur_stream is not None
            else ""
        )
        next_label = f"{next_meta.artist} - {next_meta.title}" if next_meta is not None else ""
        cur_audio_hint = (
            self._audio_analyzer.get_prompt_hint(cur_stream.metadata.track_id)
            if cur_stream is not None
            else {}
        )
        next_audio_hint = (
            self._audio_analyzer.get_prompt_hint(next_meta.track_id)
            if next_meta is not None
            else {}
        )

        plan, pillar = self.brain.generate_block(
            mode=mode,
            taste_sample=taste_sample,
            tracks_count=tracks_count,
            user_prompt=effective_prompt,
            manual_seed_context=manual_seed,
            locked_vibe_title=cur_block.vibe_title if cur_block else "",
            locked_vibe_tag=cur_block.vibe_tag if cur_block else "",
            locked_genre_family=cur_block.genre_family if cur_block else "",
            current_block_tracks=block_track_labels[:8],
            blocked_artists=recent_artists_ordered,
            extra_played_labels=block_track_labels,
            current_track_label=cur_label,
            next_track_label=next_label,
            current_track_audio=cur_audio_hint or None,
            next_track_audio=next_audio_hint or None,
            voice_name=self.voice.voice_name,
            persona=persona,
        )

        candidate_pairs = [(c.artist, c.title) for c in plan.tracks]

        # Resolución 3-pasadas en TIDAL y síntesis Edge TTS EN PARALELO
        voice_path: Optional[Path] = None
        resolved_tracks = []
        tracks_failed = False
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="TidalFast-Block") as pool:
            tracks_future = pool.submit(
                self.tidal.resolve_block_tracks,
                candidate_pairs,
                target_count=tracks_count,
                excluded_track_ids=excluded_ids,
                excluded_track_keys=excluded_keys,
                recent_artists=recent_artists_set,
            )
            voice_future = pool.submit(self.voice.synthesize, plan.script)

            try:
                resolved_tracks = tracks_future.result()
            except Exception:
                tracks_failed = True
                voice_future.cancel()
                raise
            finally:
                if tracks_failed:
                    try:
                        orphan_voice = voice_future.result()
                    except Exception:
                        orphan_voice = None
                    if orphan_voice is not None:
                        try:
                            Path(orphan_voice).unlink(missing_ok=True)
                        except OSError:
                            pass

            try:
                voice_path = voice_future.result()
            except Exception as exc:
                logger.warning("Error sintetizando voz del bloque (%s); continuará solo música.", exc)
                self._set_state("playing", tr("session.tts_warning", error=exc))

        if not resolved_tracks:
            if voice_path is not None:
                try:
                    Path(voice_path).unlink(missing_ok=True)
                except OSError:
                    pass
            raise RuntimeError(tr("session.err_no_valid_tracks"))

        return CuratedBlock(
            vibe_title=plan.vibe_title,
            vibe_tag=plan.vibe_tag,
            pillar=pillar,
            script=plan.script,
            tracks=resolved_tracks,
            voice_path=voice_path,
            mode=mode,
            genre_family=plan.genre_family,
        )

    def _run_block_transition(
        self,
        *,
        mode: str,
        user_prompt: str = "",
        use_prefetch: bool = False,
    ) -> bool:
        if not self._transition_lock.acquire(blocking=False):
            logger.debug("Transición ignorada porque ya hay otra en curso.")
            return False
        try:
            with self._lock:
                self._play_request_seq += 1
                req_seq = self._play_request_seq

            block: Optional[CuratedBlock] = None
            if use_prefetch:
                with self._lock:
                    block = self._prefetched_block
                    self._prefetched_block = None
                if block is None and not self._prefetch_done.is_set():
                    self._set_state("thinking", tr("session.finalizing_prefetch"))
                    self._prefetch_done.wait(timeout=25.0)
                    with self._lock:
                        block = self._prefetched_block
                        self._prefetched_block = None

            if block is None:
                self._set_state("thinking", tr("session.dj_curating_block", dj=self.voice.short_dj_name, mode=mode))
                block = self._build_curated_block(mode=mode, user_prompt=user_prompt)

            with self._lock:
                if self._stop_event.is_set() or self._play_request_seq != req_seq:
                    logger.debug(
                        "Transición abortada por stop o nueva solicitud (req_seq=%d).",
                        req_seq,
                    )
                    return False

            block.started_at = time.time()
            self._activate_block(block)
            return True
        except Exception as exc:
            logger.error("Error en transición de bloque (%s): %s", mode, exc)
            self._set_state("error", tr("session.dj_error", error=exc))
            return False
        finally:
            self._transition_lock.release()

    def _activate_block(self, block: CuratedBlock) -> None:
        with self._lock:
            self._block_generation += 1
            self._play_request_seq += 1
            gen = self._block_generation
            seq = self._play_request_seq

        # Iniciar el primer tema reproducible del bloque (con fallback si alguno falla en TIDAL o audio)
        stream_info: Optional[StreamInfo] = None
        start_idx = 0
        for idx, candidate in enumerate(block.tracks):
            with self._lock:
                if self._stop_event.is_set() or self._block_generation != gen or self._play_request_seq != seq:
                    return
            try:
                cand_stream = self._resolve_and_play_track(candidate.track_id)
                with self._lock:
                    if self._stop_event.is_set() or self._block_generation != gen or self._play_request_seq != seq:
                        return
                stream_info = cand_stream
                start_idx = idx
                break
            except Exception as exc:
                logger.warning("Saltando pista no reproducible '%s': %s", candidate.title, exc)

        if stream_info is None:
            raise RuntimeError(tr("session.err_no_playable_tracks"))

        first_track = block.tracks[start_idx]
        with self._lock:
            if self._stop_event.is_set() or self._block_generation != gen or self._play_request_seq != seq:
                return
            self._current_block = block
            self._current_index = start_idx
            self._current_stream = stream_info
            self._track_completed_credited = False
            self._skips_in_block = 0
            self._prefetched_block = None
            self._prefetched_for_gen = -1
            self._prefetch_retry_after = 0.0
            self._auto_advance_triggered_gen = -1
            self._sets_since_profile_refresh += 1
            self._tracks_since_speech = 0
            freq = self._dj_speech_frequency

        self.memory.record_set_started(
            vibe_title=block.vibe_title,
            vibe_tag=block.vibe_tag,
            pillar=block.pillar,
        )
        self.memory.record_track_played(first_track.track_id, first_track.title, first_track.artist)
        self._emit_stats()
        self._emit_script(block.script)
        self._emit_block_and_track(block, stream_info, start_idx)
        self._schedule_next_track_preload()

        should_speak_intro = freq != "intro_only" or block.mode == "inicio"
        if should_speak_intro and block.voice_path is not None and not self.voice.muted:
            threading.Thread(
                target=self._speak_block_intro,
                args=(block.voice_path, block.vibe_tag, gen, seq),
                name="TidalFast-BlockIntroVoice",
                daemon=True,
            ).start()
        else:
            self._set_state("playing", f"{block.vibe_title} · {block.vibe_tag}")

    def _speak_block_intro(
        self,
        voice_path: Path,
        vibe_tag: str,
        expected_gen: int,
        expected_seq: int,
    ) -> None:
        if self._stop_event.wait(0.45):
            return
        with self._lock:
            if self._block_generation != expected_gen or self._play_request_seq != expected_seq:
                return
        if self.voice.muted:
            return
        self._set_state("speaking", tr("session.dj_introducing", dj=self.voice.short_dj_name, tag=vibe_tag))
        try:
            self.voice.speak_file(voice_path)
        except Exception as exc:
            logger.warning("Error reproduciendo voz de intro: %s", exc)
            self._set_state("error", tr("session.voice_error", error=exc))
            return
        with self._lock:
            still_current = (
                self._block_generation == expected_gen
                and self._play_request_seq == expected_seq
            )
        if not self._stop_event.is_set() and still_current and self.audio.is_playing:
            self._set_state("playing", tr("session.now_playing_tag", tag=vibe_tag))

    def _speak_track_transition(
        self,
        *,
        current_track: str,
        vibe_title: str,
        vibe_tag: str,
        next_track: str,
        album: str,
        year: Optional[int | str],
        user_prompt: str,
        persona: str,
        expected_gen: int,
        expected_seq: int,
        current_track_audio: Optional[dict[str, float]] = None,
        next_track_audio: Optional[dict[str, float]] = None,
    ) -> None:
        if self._stop_event.wait(0.45):
            return
        with self._lock:
            if self._block_generation != expected_gen or self._play_request_seq != expected_seq:
                return
        if self.voice.muted or self.brain is None:
            return
        try:
            script = self.brain.generate_live_intervention(
                current_track=current_track,
                vibe_title=vibe_title,
                next_track=next_track,
                album=album,
                year=year,
                user_prompt=user_prompt,
                current_track_audio=current_track_audio,
                next_track_audio=next_track_audio,
                voice_name=self.voice.voice_name,
                persona=persona,
            )
            with self._lock:
                if self._stop_event.is_set() or self._block_generation != expected_gen or self._play_request_seq != expected_seq:
                    return
            if self.voice.muted:
                return
            self._emit_script(script)
            mp3_path = self.voice.synthesize(script)
            with self._lock:
                if self._stop_event.is_set() or self._block_generation != expected_gen or self._play_request_seq != expected_seq:
                    return
            if self.voice.muted:
                return
            self._set_state("speaking", tr("session.dj_on_air_tag", dj=self.voice.short_dj_name, tag=vibe_tag))
            self.voice.speak_file(mp3_path)
        except Exception as exc:
            logger.warning("Error en intervención periódica del DJ: %s", exc)
            return
        with self._lock:
            still_current = (
                self._block_generation == expected_gen
                and self._play_request_seq == expected_seq
            )
        if not self._stop_event.is_set() and still_current and self.audio.is_playing:
            self._set_state("playing", tr("session.now_playing_tag", tag=vibe_tag))

    def _play_index_in_current_block(self, index: int, *, fade_transition: bool = False) -> None:
        with self._lock:
            block = self._current_block
            if block is None or not 0 <= index < len(block.tracks):
                return
            expected_gen = self._block_generation
            self._play_request_seq += 1
            req_seq = self._play_request_seq

        for cur_idx in range(index, len(block.tracks)):
            with self._lock:
                if (
                    self._stop_event.is_set()
                    or self._play_request_seq != req_seq
                    or self._block_generation != expected_gen
                ):
                    return
            track = block.tracks[cur_idx]
            self._set_state("thinking", tr("session.loading_track", artist=track.artist, title=track.title))
            try:
                stream_info = self._resolve_and_play_track(
                    track.track_id,
                    fade_transition=fade_transition,
                    cancel_check=lambda g=expected_gen, s=req_seq: (
                        self._stop_event.is_set()
                        or self._play_request_seq != s
                        or self._block_generation != g
                    ),
                )
                with self._lock:
                    if (
                        self._stop_event.is_set()
                        or self._play_request_seq != req_seq
                        or self._block_generation != expected_gen
                    ):
                        return
            except Exception as exc:
                logger.error("Fallo cargando o reproduciendo pista %s: %s", track.title, exc)
                continue

            with self._lock:
                if (
                    self._stop_event.is_set()
                    or self._play_request_seq != req_seq
                    or self._block_generation != expected_gen
                ):
                    return
                self._current_index = cur_idx
                self._current_stream = stream_info
                self._track_completed_credited = False
                self._tracks_since_speech += 1
                speech_freq = self._dj_speech_frequency
                speech_interval = 2 if speech_freq == "every_2_tracks" else (3 if speech_freq == "every_3_tracks" else 0)
                should_speak_transition = (
                    speech_interval > 0
                    and self._tracks_since_speech >= speech_interval
                    and self.brain is not None
                    and not self.voice.muted
                )
                if should_speak_transition:
                    self._tracks_since_speech = 0
                    persona = self._dj_persona
                    next_meta = self._peek_next_track_unlocked()
                    prompt = self._active_prompt or self._manual_seed_context
                else:
                    persona = DEFAULT_DJ_PERSONA
                    next_meta = None
                    prompt = ""

            self.memory.record_track_played(track.track_id, track.title, track.artist)
            self._emit_block_and_track(block, stream_info, cur_idx)
            self._set_state("playing", tr("session.now_playing_tag", tag=block.vibe_tag))
            self._schedule_next_track_preload()
            if should_speak_transition:
                cur_label = f"{track.artist} - {track.title}"
                next_label = f"{next_meta.artist} - {next_meta.title}" if next_meta is not None else ""
                threading.Thread(
                    target=self._speak_track_transition,
                    kwargs={
                        "current_track": cur_label,
                        "vibe_title": block.vibe_title,
                        "vibe_tag": block.vibe_tag,
                        "next_track": next_label,
                        "album": str(getattr(track, "album", "") or ""),
                        "year": getattr(track, "year", None),
                        "user_prompt": prompt,
                        "persona": persona,
                        "expected_gen": expected_gen,
                        "expected_seq": req_seq,
                    },
                    name="TidalFast-TrackTransitionVoice",
                    daemon=True,
                ).start()
            return

        with self._lock:
            still_current = (
                not self._stop_event.is_set()
                and self._play_request_seq == req_seq
                and self._block_generation == expected_gen
            )
        if still_current:
            self._set_state("error", tr("session.err_remaining_unplayable"))

    # ------------------------------------------------------------------
    # Monitor continuo (~2.5 s), skips tempranos, ≥72% y Prefetch
    # ------------------------------------------------------------------

    def _evaluate_manual_skip(self, *, is_dislike: bool = False) -> None:
        with self._lock:
            stream = self._current_stream
            block = self._current_block
            already_completed = self._track_completed_credited
        if stream is None:
            return
        st = self.audio.get_status()
        pos = float(st["position"] or 0.0)

        if not is_dislike and not already_completed and 0.5 < pos < EARLY_SKIP_SECONDS:
            meta = stream.metadata
            self.memory.record_early_skip(
                meta.track_id,
                meta.title,
                meta.artist,
                vibe_tag=block.vibe_tag if block else "",
                pillar=block.pillar if block else "",
            )
            self._emit_stats()

        with self._lock:
            self._skips_in_block += 1
            if self._skips_in_block >= 2:
                self._prefetched_block = None
                self._prefetched_for_gen = -1

    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._monitor_tick()
            except Exception as exc:
                logger.error("Error en monitor de sesión: %s", exc)
            self._stop_event.wait(MONITOR_INTERVAL_SECONDS)

    def _monitor_tick(self) -> None:
        with self._lock:
            block = self._current_block
            idx = self._current_index
            stream = self._current_stream
            gen = self._block_generation
            completed = self._track_completed_credited

        if block is None or stream is None or not self.audio.is_playing:
            return

        st = self.audio.get_status()
        pos = float(st["position"] or 0.0)
        dur = float(st["duration"] or stream.metadata.duration or 0.0)

        # 1. Detectar escucha completada (≥72% de duración)
        if not completed and dur >= 20.0 and (pos / dur) >= COMPLETION_RATIO_THRESHOLD:
            do_credit = False
            with self._lock:
                if (
                    self._current_stream is stream
                    and self._block_generation == gen
                    and not self._track_completed_credited
                ):
                    self._track_completed_credited = True
                    do_credit = True
            if do_credit:
                meta = stream.metadata
                self.memory.record_track_completed(
                    meta.track_id,
                    meta.title,
                    meta.artist,
                    vibe_tag=block.vibe_tag,
                    pillar=block.pillar,
                )
                self._emit_stats()
                logger.info("Tema completado (>=72%%): %s - %s (+15 XP)", meta.artist, meta.title)

        # En Modo Reproductor Puro (AUTO DJ OFF), nunca invocamos a Gemini ni precargamos bloques IA
        if not self.auto_dj or self.brain is None:
            return

        # 2. Disparo opcional de locución en cola usando `outro_cue_sec` cacheado
        self._maybe_trigger_outro_cue(block=block, stream=stream, pos=pos, dur=dur, status=st, gen=gen)

        # 3. Prefetch en segundo plano al llegar a las últimas 2 canciones del bloque
        remaining_tracks_in_block = len(block.tracks) - idx
        if remaining_tracks_in_block <= 2:
            self._maybe_start_prefetch(gen)

    def _maybe_trigger_outro_cue(
        self,
        *,
        block: CuratedBlock,
        stream: StreamInfo,
        pos: float,
        dur: float,
        status: dict[str, Any],
        gen: int,
    ) -> None:
        """Dispara locución de outro cuando existe `outro_cue_sec` válido antes del EOF."""
        if self.voice.muted or bool(status.get("ducking")):
            return
        meta = stream.metadata
        track_id = int(getattr(meta, "track_id", 0) or 0)
        cue_sec = self._audio_analyzer.get_outro_cue_sec(track_id, dur)
        if cue_sec is None or pos < cue_sec or pos >= (dur - 1.0):
            return

        with self._lock:
            if (
                self._stop_event.is_set()
                or self._sleep_fading
                or self._dj_speech_frequency == "intro_only"
                or self._block_generation != gen
                or self._current_stream is not stream
            ):
                return
            req_seq = self._play_request_seq
            trigger_key = (gen, req_seq, track_id)
            if self._outro_cue_triggered_key == trigger_key:
                return
            self._outro_cue_triggered_key = trigger_key
            next_meta = self._peek_next_track_unlocked()
            persona = self._dj_persona
            prompt = self._active_prompt or self._manual_seed_context

        cur_label = f"{meta.artist} - {meta.title}"
        next_label = f"{next_meta.artist} - {next_meta.title}" if next_meta is not None else ""
        cur_audio_hint = self._audio_analyzer.get_prompt_hint(track_id) or None
        next_audio_hint = (
            self._audio_analyzer.get_prompt_hint(next_meta.track_id) if next_meta is not None else None
        ) or None
        threading.Thread(
            target=self._speak_track_transition,
            kwargs={
                "current_track": cur_label,
                "vibe_title": block.vibe_title,
                "vibe_tag": block.vibe_tag,
                "next_track": next_label,
                "album": str(getattr(meta, "album", "") or ""),
                "year": getattr(meta, "year", None),
                "user_prompt": prompt,
                "persona": persona,
                "expected_gen": gen,
                "expected_seq": req_seq,
                "current_track_audio": cur_audio_hint,
                "next_track_audio": next_audio_hint,
            },
            name="TidalFast-OutroCueVoice",
            daemon=True,
        ).start()

    def _maybe_start_prefetch(self, expected_gen: int) -> None:
        now_mono = time.monotonic()
        with self._lock:
            if (
                self._prefetching
                or self._prefetched_for_gen == expected_gen
                or self._prefetched_block is not None
                or now_mono < self._prefetch_retry_after
            ):
                return
            self._prefetching = True
            self._prefetch_done.clear()

        next_mode = "vibe_fijada" if self.vibe_locked else "continuidad"
        logger.info("Iniciando prefetch del siguiente bloque (gen=%d, mode=%s)...", expected_gen, next_mode)

        def _worker() -> None:
            try:
                prefetched = self._build_curated_block(mode=next_mode)
                with self._lock:
                    if self._block_generation == expected_gen:
                        self._prefetched_block = prefetched
                        self._prefetched_for_gen = expected_gen
                        self._prefetch_retry_after = 0.0
                        logger.info(
                            "Prefetch listo: '%s' (%d pistas)",
                            prefetched.vibe_title,
                            len(prefetched.tracks),
                        )
            except Exception as exc:
                logger.warning("Fallo en prefetch del siguiente bloque: %s", exc)
                with self._lock:
                    if self._block_generation == expected_gen:
                        self._prefetch_retry_after = time.monotonic() + 20.0
            finally:
                with self._lock:
                    self._prefetching = False
                self._prefetch_done.set()

        threading.Thread(target=_worker, name=f"TidalFast-Prefetch-{expected_gen}", daemon=True).start()

    def _on_audio_eof(self) -> None:
        """Maneja el fin natural (EOF) priorizando cola manual y sleep timer de fin de bloque."""
        if self._stop_event.is_set():
            return
        if self._drain_manual_queue_if_any():
            return
        with self._lock:
            block = self._current_block
            idx = self._current_index
            gen = self._block_generation
            already_triggered = self._auto_advance_triggered_gen == gen

        if block is None:
            return

        if idx + 1 < len(block.tracks):
            self._play_index_in_current_block(idx + 1)
        elif self._trigger_end_of_block_sleep_if_armed():
            return
        elif not self.auto_dj or self.brain is None:
            self._set_state("idle", tr("session.list_finished"))
        elif not already_triggered:
            with self._lock:
                if self._block_generation != gen or self._auto_advance_triggered_gen == gen:
                    return
                self._auto_advance_triggered_gen = gen
            next_mode = "vibe_fijada" if self.vibe_locked else "continuidad"
            ok = self._run_block_transition(mode=next_mode, use_prefetch=True)
            if not ok:
                with self._lock:
                    if self._block_generation == gen:
                        self._auto_advance_triggered_gen = -1

    # ------------------------------------------------------------------
    # Emisores seguros de eventos hacia la UI
    # ------------------------------------------------------------------

    def _set_state(self, state: str, message: str) -> None:
        with self._lock:
            self._state = state
            self._status_message = message
        if self.on_state_change is not None:
            try:
                self.on_state_change(state, message)
            except Exception as exc:
                logger.debug("Error en on_state_change: %s", exc)

    def _emit_block_and_track(
        self,
        block: CuratedBlock,
        stream_info: StreamInfo,
        index: int,
    ) -> None:
        if self.on_block_change is not None:
            try:
                self.on_block_change(block, index)
            except Exception as exc:
                logger.debug("Error en on_block_change: %s", exc)
        if self.on_track_change is not None:
            try:
                self.on_track_change(stream_info, index, len(block.tracks))
            except Exception as exc:
                logger.debug("Error en on_track_change: %s", exc)

    def _emit_stats(self) -> None:
        if self.on_stats_change is not None:
            try:
                self.on_stats_change(self.memory.get_stats())
            except Exception as exc:
                logger.debug("Error en on_stats_change: %s", exc)

    def _emit_script(self, script: str) -> None:
        if self.on_script_change is not None:
            try:
                self.on_script_change(script)
            except Exception as exc:
                logger.debug("Error en on_script_change: %s", exc)

    def _emit_queue_change(self, items: list[TrackMetadata]) -> None:
        if self.on_queue_change is not None:
            try:
                self.on_queue_change(list(items))
            except Exception as exc:
                logger.debug("Error en on_queue_change: %s", exc)

    def _emit_sleep_timer_state(self) -> None:
        if self.on_sleep_timer_change is not None:
            try:
                self.on_sleep_timer_change(self.get_sleep_timer_state())
            except Exception as exc:
                logger.debug("Error en on_sleep_timer_change: %s", exc)
