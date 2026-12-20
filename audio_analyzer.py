"""Analizador de audio en segundo plano (opcional) con caché JSON acotada.

Características:
- Importa `tidalfast_dsp` de forma opcional; si el `.pyd` compilado no está presente,
  degrada limpiamente a no-op sin bloquear ni lanzar excepciones hacia la reproducción.
- Decodifica en un único hilo de baja prioridad una muestra mono PCM `f32le` (30–45 s a
  22050 Hz) usando una instancia temporal y aislada de `libmpv` (`video=False`, `vid="no"`,
  `vo="null"`, `ytdl=False`), garantizando `mpv.terminate()` y borrado del archivo temporal
  en `finally` incluso ante cancelación o timeout.
- Para pistas >= 60 s analiza además una ventana corta final (~20 s) para calcular
  `outro_cue_sec` real sobre el silencio/cola del tema en lugar de la intro.
- Persiste resultados por `track_id` en `audio_analysis_cache.json` (máx. 500 entradas /
  <= 1 MB, escritura atómica), excluido de Git y builds limpios.
"""

from __future__ import annotations

import array
import ctypes
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from config import BASE_DIR, atomic_write_text

try:
    import tidalfast_dsp as _tidalfast_dsp
except ImportError:
    _tidalfast_dsp = None

logger = logging.getLogger(__name__)

DEFAULT_ANALYSIS_CACHE_FILE: Path = BASE_DIR / "audio_analysis_cache.json"
CACHE_SCHEMA_VERSION: int = 1
MAX_CACHE_ENTRIES: int = 500
MAX_CACHE_BYTES: int = 1024 * 1024  # 1 MiB

SAMPLE_RATE: int = 22050
INTRO_SAMPLE_SECONDS: float = 40.0
TAIL_SAMPLE_SECONDS: float = 20.0
MIN_TRACK_DUR_FOR_TAIL_SEC: float = 60.0
MIN_OUTRO_TAIL_SEC: float = 1.5
MIN_OUTRO_CUE_SEC: float = 30.0
OUTRO_EOF_MARGIN_SEC: float = 2.0
PROFILE_BUCKETS: int = 16
DECODE_TIMEOUT_SEC: float = 20.0


def is_dsp_available(module: Any = _tidalfast_dsp) -> bool:
    """Indica si el módulo nativo `tidalfast_dsp` está disponible y expone `analyze_pcm`."""
    return module is not None and callable(getattr(module, "analyze_pcm", None))


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def validate_outro_cue_sec(cue_sec: Any, duration_sec: Any) -> Optional[float]:
    """Valida que `outro_cue_sec` sea finito, razonable y estrictamente anterior al EOF."""
    dur = _finite_float(duration_sec, 0.0)
    if cue_sec is None or dur < MIN_TRACK_DUR_FOR_TAIL_SEC:
        return None
    cue = _finite_float(cue_sec, -1.0)
    lower = max(MIN_OUTRO_CUE_SEC, dur * 0.5)
    upper = dur - OUTRO_EOF_MARGIN_SEC
    if cue < lower or cue >= upper:
        return None
    return round(cue, 3)


def _lower_current_thread_priority() -> None:
    """Reduce suavemente la prioridad del hilo worker en Windows para no competir con audio."""
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        thread_priority_below_normal = -1
        handle = kernel32.GetCurrentThread()
        kernel32.SetThreadPriority(handle, thread_priority_below_normal)
    except Exception:
        pass


@dataclass(frozen=True, slots=True)
class TrackAudioAnalysis:
    """Resultado persistible del análisis DSP de una pista."""

    track_id: str
    bpm: float = 0.0
    bpm_confidence: float = 0.0
    energy_mean: float = 0.0
    energy_profile: tuple[float, ...] = ()
    intro_start_sec: float = 0.0
    outro_tail_sec: float = 0.0
    outro_cue_sec: Optional[float] = None
    analyzed_duration_sec: float = 0.0
    total_duration_sec: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "bpm": round(_finite_float(self.bpm), 2),
            "bpm_confidence": round(max(0.0, min(1.0, _finite_float(self.bpm_confidence))), 4),
            "energy_mean": round(max(0.0, min(1.0, _finite_float(self.energy_mean))), 4),
            "energy_profile": [
                round(max(0.0, min(1.0, _finite_float(v))), 4) for v in self.energy_profile[:PROFILE_BUCKETS]
            ],
            "intro_start_sec": round(max(0.0, _finite_float(self.intro_start_sec)), 3),
            "outro_tail_sec": round(max(0.0, _finite_float(self.outro_tail_sec)), 3),
            "outro_cue_sec": (
                round(max(0.0, _finite_float(self.outro_cue_sec)), 3)
                if self.outro_cue_sec is not None and math.isfinite(_finite_float(self.outro_cue_sec, math.nan))
                else None
            ),
            "analyzed_duration_sec": round(max(0.0, _finite_float(self.analyzed_duration_sec)), 3),
            "total_duration_sec": round(max(0.0, _finite_float(self.total_duration_sec)), 3),
            "updated_at": round(_finite_float(self.updated_at), 3),
        }

    @classmethod
    def from_dict(cls, track_id: str, raw: Any) -> Optional[TrackAudioAnalysis]:
        if not isinstance(raw, dict):
            return None
        tid = str(track_id or "").strip()
        if not tid:
            return None
        raw_profile = raw.get("energy_profile")
        profile: tuple[float, ...] = ()
        if isinstance(raw_profile, (list, tuple)):
            profile = tuple(max(0.0, min(1.0, _finite_float(v))) for v in raw_profile[:PROFILE_BUCKETS])
        total_dur = max(0.0, _finite_float(raw.get("total_duration_sec")))
        raw_cue = raw.get("outro_cue_sec")
        cue_val = validate_outro_cue_sec(raw_cue, total_dur) if raw_cue is not None else None
        return cls(
            track_id=tid,
            bpm=max(0.0, _finite_float(raw.get("bpm"))),
            bpm_confidence=max(0.0, min(1.0, _finite_float(raw.get("bpm_confidence")))),
            energy_mean=max(0.0, min(1.0, _finite_float(raw.get("energy_mean")))),
            energy_profile=profile,
            intro_start_sec=max(0.0, _finite_float(raw.get("intro_start_sec"))),
            outro_tail_sec=max(0.0, _finite_float(raw.get("outro_tail_sec"))),
            outro_cue_sec=cue_val,
            analyzed_duration_sec=max(0.0, _finite_float(raw.get("analyzed_duration_sec"))),
            total_duration_sec=total_dur,
            updated_at=_finite_float(raw.get("updated_at")),
        )

    def to_prompt_hint(self) -> dict[str, float]:
        """Devuelve métricas compactas (`bpm`, `energy_mean`) seguras para prompts del DJ."""
        hint: dict[str, float] = {}
        bpm = _finite_float(self.bpm)
        conf = _finite_float(self.bpm_confidence)
        energy = _finite_float(self.energy_mean)
        if 70.0 <= bpm <= 180.0 and conf >= 0.2:
            hint["bpm"] = round(bpm, 1)
            hint["bpm_confidence"] = round(max(0.0, min(1.0, conf)), 2)
        if 0.0 < energy <= 1.0:
            hint["energy_mean"] = round(energy, 2)
        return hint


def _read_f32le_file(path: Path, max_samples: int) -> list[float]:
    """Lee hasta `max_samples` muestras mono `f32le` desde disco sin requerir NumPy."""
    if not path.is_file() or max_samples <= 0:
        return []
    max_bytes = max_samples * 4
    with path.open("rb") as fh:
        raw = fh.read(max_bytes)
    usable = (len(raw) // 4) * 4
    if usable <= 0:
        return []
    samples = array.array("f")
    samples.frombytes(raw[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    return list(samples)


def decode_pcm_with_libmpv(
    source: str,
    *,
    is_dash: bool = False,
    manifest_xml: Optional[str] = None,
    start_seconds: float = 0.0,
    duration_seconds: float = INTRO_SAMPLE_SECONDS,
    sample_rate: int = SAMPLE_RATE,
    cancel_event: Optional[threading.Event] = None,
    timeout_sec: float = DECODE_TIMEOUT_SEC,
) -> list[float]:
    """Decodifica un tramo corto a mono `f32le` usando una instancia temporal aislada de `libmpv`."""
    if not source and not (is_dash and manifest_xml):
        return []
    if cancel_event is not None and cancel_event.is_set():
        return []

    from audio_engine import _import_mpv

    mpv = _import_mpv()
    dur = max(1.0, min(45.0, _finite_float(duration_seconds, INTRO_SAMPLE_SECONDS)))
    sr = max(8000, min(48000, int(sample_rate or SAMPLE_RATE)))
    max_samples = int(math.ceil(dur * sr)) + sr  # pequeño margen por frontera de frame

    pcm_fd, raw_pcm_path = tempfile.mkstemp(prefix="tidalfast_pcm_", suffix=".raw")
    os.close(pcm_fd)
    pcm_path = Path(raw_pcm_path)
    mpd_path: Optional[Path] = None
    player: Any = None
    done_event = threading.Event()

    try:
        playback_target = source
        if is_dash and manifest_xml:
            mpd_fd, raw_mpd_path = tempfile.mkstemp(prefix="tidalfast_anl_", suffix=".mpd")
            mpd_path = Path(raw_mpd_path)
            with os.fdopen(mpd_fd, "w", encoding="utf-8") as fh:
                fh.write(manifest_xml)
            playback_target = str(mpd_path)

        player = mpv.MPV(
            video=False,
            vid="no",
            vo="null",
            ytdl=False,
            osc=False,
            osd_level=0,
            audio_display="no",
            input_default_bindings=False,
            input_vo_keyboard=False,
            terminal=False,
            ao="pcm",
            ao_pcm_waveheader=False,
            ao_pcm_file=str(pcm_path),
            audio_format="float",
            audio_samplerate=sr,
            audio_channels="mono",
            untimed=True,
            demuxer_lavf_o='protocol_whitelist="file,http,https,tcp,tls,crypto,data,pipe",allowed_extensions=ALL',
            start=f"+{start_seconds:.2f}" if start_seconds > 0.5 else "none",
            length=f"{dur:.2f}",
        )

        @player.event_callback("end-file")
        def _on_end_file(_event: Any) -> None:
            done_event.set()

        player.play(playback_target)

        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        target_bytes = int(math.ceil(dur * sr)) * 4
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                break
            if done_event.is_set():
                break
            try:
                if pcm_path.is_file() and pcm_path.stat().st_size >= target_bytes:
                    break
            except OSError:
                pass
            time.sleep(0.05)

        if cancel_event is not None and cancel_event.is_set():
            return []
        try:
            player.stop()
        except Exception:
            pass
        return _read_f32le_file(pcm_path, max_samples)
    except Exception as exc:
        logger.debug("No se pudo decodificar PCM para análisis (%s): %s", type(exc).__name__, exc)
        return []
    finally:
        if player is not None:
            try:
                player.terminate()
            except Exception:
                pass
        try:
            pcm_path.unlink(missing_ok=True)
        except OSError:
            pass
        if mpd_path is not None:
            try:
                mpd_path.unlink(missing_ok=True)
            except OSError:
                pass


class AudioAnalysisCache:
    """Caché JSON en disco acotada (`<= 500` entradas y `<= 1 MB`) con escritura atómica."""

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        max_entries: int = MAX_CACHE_ENTRIES,
        max_bytes: int = MAX_CACHE_BYTES,
    ) -> None:
        self.path = Path(path) if path is not None else DEFAULT_ANALYSIS_CACHE_FILE
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(512, int(max_bytes))
        self._lock = threading.Lock()
        self._entries: dict[str, TrackAudioAnalysis] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Caché de análisis ignorada (%s): %s", self.path.name, exc)
            return
        if not isinstance(raw, dict):
            return
        raw_items = raw.get("entries")
        if not isinstance(raw_items, dict):
            return
        loaded: dict[str, TrackAudioAnalysis] = {}
        for tid, payload in raw_items.items():
            parsed = TrackAudioAnalysis.from_dict(str(tid), payload)
            if parsed is not None:
                loaded[parsed.track_id] = parsed
        with self._lock:
            self._entries = loaded
            self._prune_unlocked()

    def _serialize_unlocked(self) -> str:
        payload = {
            "version": CACHE_SCHEMA_VERSION,
            "entries": {tid: entry.to_dict() for tid, entry in self._entries.items()},
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def _prune_unlocked(self) -> str:
        if len(self._entries) > self.max_entries:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1].updated_at, reverse=True)
            self._entries = dict(ordered[: self.max_entries])

        serialized = self._serialize_unlocked()
        while len(serialized.encode("utf-8")) > self.max_bytes and self._entries:
            oldest_key = min(self._entries.items(), key=lambda kv: kv[1].updated_at)[0]
            self._entries.pop(oldest_key, None)
            serialized = self._serialize_unlocked()
        return serialized

    def get(self, track_id: int | str) -> Optional[TrackAudioAnalysis]:
        tid = str(track_id or "").strip()
        if not tid:
            return None
        with self._lock:
            return self._entries.get(tid)

    def put(self, analysis: TrackAudioAnalysis) -> None:
        tid = str(analysis.track_id or "").strip()
        if not tid:
            return
        with self._lock:
            self._entries[tid] = analysis
            serialized = self._prune_unlocked()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, serialized)
        except OSError as exc:
            logger.debug("No se pudo persistir caché de análisis (%s): %s", self.path.name, exc)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class AudioAnalyzer:
    """Orquestador en segundo plano (1 único hilo de baja prioridad) para análisis DSP."""

    def __init__(
        self,
        stream_resolver: Optional[Callable[[int], Any]] = None,
        *,
        cache: Optional[AudioAnalysisCache] = None,
        cache_path: Optional[Path] = None,
        dsp_module: Any = _tidalfast_dsp,
        pcm_decoder: Optional[Callable[..., list[float]]] = None,
    ) -> None:
        self._stream_resolver = stream_resolver
        self._dsp = dsp_module
        self._pcm_decoder = pcm_decoder if pcm_decoder is not None else decode_pcm_with_libmpv
        self.cache = cache if cache is not None else AudioAnalysisCache(path=cache_path)

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._closed = False
        self._pending: Optional[tuple[int, float]] = None
        self._active_cancel: Optional[threading.Event] = None
        self._worker: Optional[threading.Thread] = None

    @property
    def is_available(self) -> bool:
        return is_dsp_available(self._dsp)

    def get_cached(self, track_id: int | str) -> Optional[TrackAudioAnalysis]:
        return self.cache.get(track_id)

    def get_prompt_hint(self, track_id: Optional[int | str]) -> dict[str, float]:
        if track_id is None:
            return {}
        entry = self.cache.get(track_id)
        return entry.to_prompt_hint() if entry is not None else {}

    def get_outro_cue_sec(self, track_id: int | str, duration_sec: float) -> Optional[float]:
        entry = self.cache.get(track_id)
        if entry is None or entry.outro_cue_sec is None:
            return None
        return validate_outro_cue_sec(entry.outro_cue_sec, duration_sec)

    def schedule(self, track_id: int, duration_sec: float = 0.0) -> bool:
        """Agenda el análisis de la próxima pista; retorna `False` si DSP no está disponible."""
        if not self.is_available or self._stream_resolver is None:
            return False
        tid_int = int(track_id or 0)
        if tid_int <= 0:
            return False
        if self.cache.get(tid_int) is not None:
            return False

        dur = max(0.0, _finite_float(duration_sec))
        with self._lock:
            if self._closed:
                return False
            self._pending = (tid_int, dur)
            if self._active_cancel is not None:
                self._active_cancel.set()
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop,
                    name="TidalFast-AudioAnalyzer",
                    daemon=True,
                )
                self._worker.start()
            self._wakeup.set()
        return True

    def cancel(self) -> None:
        """Cancela cualquier análisis pendiente o en curso."""
        with self._lock:
            self._pending = None
            if self._active_cancel is not None:
                self._active_cancel.set()

    def close(self) -> None:
        """Detiene limpiamente el hilo worker en segundo plano."""
        with self._lock:
            self._closed = True
            self._pending = None
            if self._active_cancel is not None:
                self._active_cancel.set()
            worker = self._worker
            self._wakeup.set()
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)

    def analyze_samples(
        self,
        track_id: int | str,
        intro_samples: list[float],
        *,
        sample_rate: int = SAMPLE_RATE,
        total_duration_sec: float = 0.0,
        tail_samples: Optional[list[float]] = None,
    ) -> Optional[TrackAudioAnalysis]:
        """Ejecuta `tidalfast_dsp.analyze_pcm` sobre muestras ya decodificadas y cachea."""
        if not self.is_available or not intro_samples:
            return None
        dur = max(0.0, _finite_float(total_duration_sec))
        intro_res = self._dsp.analyze_pcm(intro_samples, sample_rate, dur, PROFILE_BUCKETS)

        outro_tail_sec = max(0.0, _finite_float(getattr(intro_res, "outro_tail_sec", 0.0)))
        outro_cue_sec: Optional[float] = None
        if tail_samples and dur >= MIN_TRACK_DUR_FOR_TAIL_SEC:
            tail_res = self._dsp.analyze_pcm(tail_samples, sample_rate, dur, PROFILE_BUCKETS)
            outro_tail_sec = max(0.0, _finite_float(getattr(tail_res, "outro_tail_sec", 0.0)))
            if outro_tail_sec >= MIN_OUTRO_TAIL_SEC:
                outro_cue_sec = validate_outro_cue_sec(dur - outro_tail_sec, dur)

        raw_prof = getattr(intro_res, "energy_profile", ()) or ()
        entry = TrackAudioAnalysis(
            track_id=str(track_id),
            bpm=max(0.0, _finite_float(getattr(intro_res, "bpm", 0.0))),
            bpm_confidence=max(0.0, min(1.0, _finite_float(getattr(intro_res, "bpm_confidence", 0.0)))),
            energy_mean=max(0.0, min(1.0, _finite_float(getattr(intro_res, "energy_mean", 0.0)))),
            energy_profile=tuple(max(0.0, min(1.0, _finite_float(v))) for v in raw_prof),
            intro_start_sec=max(0.0, _finite_float(getattr(intro_res, "intro_start_sec", 0.0))),
            outro_tail_sec=outro_tail_sec,
            outro_cue_sec=outro_cue_sec,
            analyzed_duration_sec=max(0.0, _finite_float(getattr(intro_res, "analyzed_duration_sec", 0.0))),
            total_duration_sec=dur or max(0.0, _finite_float(getattr(intro_res, "total_duration_sec", 0.0))),
            updated_at=time.time(),
        )
        self.cache.put(entry)
        return entry

    def _worker_loop(self) -> None:
        _lower_current_thread_priority()
        while True:
            self._wakeup.wait(timeout=1.0)
            with self._lock:
                self._wakeup.clear()
                if self._closed:
                    return
                job = self._pending
                self._pending = None
                if job is None:
                    continue
                cancel_ev = threading.Event()
                self._active_cancel = cancel_ev
            try:
                self._run_job(job[0], job[1], cancel_ev)
            except Exception as exc:
                logger.debug("Error en análisis de audio en fondo (%s): %s", job[0], exc)
            finally:
                with self._lock:
                    if self._active_cancel is cancel_ev:
                        self._active_cancel = None

    def _run_job(self, track_id: int, duration_sec: float, cancel_ev: threading.Event) -> None:
        if cancel_ev.is_set() or not self.is_available or self._stream_resolver is None:
            return
        if self.cache.get(track_id) is not None:
            return

        stream_info = self._stream_resolver(track_id)
        if stream_info is None or cancel_ev.is_set():
            return

        meta_dur = 0.0
        meta = getattr(stream_info, "metadata", None)
        if meta is not None:
            meta_dur = _finite_float(getattr(meta, "duration", 0.0))
        eff_dur = max(duration_sec, meta_dur)

        url = str(getattr(stream_info, "url", "") or "")
        is_dash = bool(getattr(stream_info, "is_dash", False))
        manifest_xml = getattr(stream_info, "manifest_xml", None)

        intro_len = min(INTRO_SAMPLE_SECONDS, eff_dur) if eff_dur > 0.0 else INTRO_SAMPLE_SECONDS
        intro_samples = self._pcm_decoder(
            url,
            is_dash=is_dash,
            manifest_xml=manifest_xml,
            start_seconds=0.0,
            duration_seconds=intro_len,
            sample_rate=SAMPLE_RATE,
            cancel_event=cancel_ev,
        )
        if not intro_samples or cancel_ev.is_set():
            return

        tail_samples: Optional[list[float]] = None
        if eff_dur >= MIN_TRACK_DUR_FOR_TAIL_SEC and not cancel_ev.is_set():
            tail_start = max(0.0, eff_dur - TAIL_SAMPLE_SECONDS)
            tail_samples = self._pcm_decoder(
                url,
                is_dash=is_dash,
                manifest_xml=manifest_xml,
                start_seconds=tail_start,
                duration_seconds=TAIL_SAMPLE_SECONDS,
                sample_rate=SAMPLE_RATE,
                cancel_event=cancel_ev,
            )
            if cancel_ev.is_set():
                return

        self.analyze_samples(
            track_id,
            intro_samples,
            sample_rate=SAMPLE_RATE,
            total_duration_sec=eff_dur,
            tail_samples=tail_samples,
        )
