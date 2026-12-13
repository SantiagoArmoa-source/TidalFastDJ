"""Precargador en RAM (~10 s) de la siguiente pista con puente HTTP en memoria (0 disco).

Responsabilidades:
- Resuelve en segundo plano el stream de la próxima pista de la cola sin mutar la cola.
- Descarga únicamente en RAM los primeros ~10 segundos de audio (tope estricto de 20 MB,
  cero archivos en disco) con cancelación inmediata vía `threading.Event`.
- Sirve los bytes precargados al instante a `libmpv` mediante un servidor HTTP local
  exclusivo de loopback (`127.0.0.1`) y continúa el resto del archivo desde la URL
  remota de TIDAL de forma transparente (soporta `Range` y seeking sin saltos).
- Invalida y libera la memoria de inmediato al cambiar de pista, cola, calidad, limpiar
  caché o cerrar la aplicación.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from config import LazyModule
from tidal_engine import StreamInfo, TrackMetadata

requests = LazyModule("requests")

_PRELOAD_HTTP_LOCK = threading.Lock()
_PRELOAD_HTTP_SESSION: Any = None


def _get_http_session() -> Any:
    global _PRELOAD_HTTP_SESSION
    if _PRELOAD_HTTP_SESSION is None:
        with _PRELOAD_HTTP_LOCK:
            if _PRELOAD_HTTP_SESSION is None:
                from requests.adapters import HTTPAdapter

                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                _PRELOAD_HTTP_SESSION = sess
    return _PRELOAD_HTTP_SESSION


def _http_get(url: str, **kwargs: Any) -> Any:
    """Usa el pool HTTP persistente salvo que `requests.get` esté parcheado en tests."""
    fn = getattr(requests, "get", None)
    if fn is not None and getattr(fn, "__module__", "") != "requests.api":
        return fn(url, **kwargs)
    return _get_http_session().get(url, **kwargs)

logger = logging.getLogger(__name__)

TARGET_PRELOAD_SECONDS: float = 10.0
MAX_PRELOAD_BYTES: int = 20 * 1024 * 1024  # Tope estricto de 20 MB en RAM
DEFAULT_CHUNK_SIZE: int = 64 * 1024
EXPIRY_SAFETY_MARGIN_SECONDS: float = 30.0
PRELOAD_TTL_SECONDS: float = 240.0


def estimate_preload_bytes(stream_info: StreamInfo, seconds: float = TARGET_PRELOAD_SECONDS) -> int:
    """Estima cuántos bytes corresponden a `seconds` segundos de audio, acotados a `MAX_PRELOAD_BYTES`."""
    secs = max(2.0, min(15.0, float(seconds)))
    q = (stream_info.audio_quality or "").upper()
    if stream_info.bit_depth and stream_info.sample_rate:
        # FLAC suele comprimir ~55-65% del PCM estéreo sin comprimir
        raw_pcm_bps = (int(stream_info.bit_depth) / 8.0) * int(stream_info.sample_rate) * 2.0
        est = int(raw_pcm_bps * 0.65 * secs)
    elif "HI_RES" in q:
        est = int(450_000 * secs)  # ~4.5 MB para 10s
    elif "LOSSLESS" in q:
        est = int(180_000 * secs)  # ~1.8 MB para 10s
    elif "HIGH" in q:
        est = int(44_000 * secs)   # ~440 KB para 10s
    else:
        est = int(16_000 * secs)   # ~160 KB para 10s
    return max(128 * 1024, min(MAX_PRELOAD_BYTES, est))


def _parse_content_range_total(header_val: Optional[str]) -> Optional[int]:
    if not header_val or "/" not in header_val:
        return None
    tail = header_val.rsplit("/", 1)[-1].strip()
    if tail.isdigit():
        return int(tail)
    return None


def _parse_range_header(range_header: Optional[str], total_size: Optional[int]) -> Optional[tuple[int, Optional[int]]]:
    """Parsea `Range: bytes=start-end` devolviendo `(start, end_inclusive)` o None."""
    if not range_header or not range_header.lower().startswith("bytes="):
        return None
    spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    try:
        if start_s == "":
            if total_size is None or not end_s:
                return None
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, total_size - suffix)
            return start, total_size - 1
        start = int(start_s)
        if start < 0:
            return None
        end = int(end_s) if end_s else None
        if end is not None and end < start:
            return None
        if total_size is not None and end is not None:
            end = min(end, total_size - 1)
        return start, end
    except ValueError:
        return None


@dataclass(slots=True)
class PreloadedTrackBuffer:
    """Buffer en RAM de los primeros ~10 s de una pista ya resuelta en TIDAL."""

    track_id: int
    title: str
    artist: str
    quality: str
    stream_info: StreamInfo
    buffer: bytes
    content_type: str
    total_size: Optional[int]
    preloaded_at: float

    @property
    def size_bytes(self) -> int:
        return len(self.buffer)

    def is_expired(self, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else now
        exp = getattr(self.stream_info, "expires_at", None)
        if isinstance(exp, (int, float)) and ts >= (float(exp) - EXPIRY_SAFETY_MARGIN_SECONDS):
            return True
        return (ts - self.preloaded_at) >= PRELOAD_TTL_SECONDS


class InMemoryStreamBridge:
    """Servidor HTTP local (`127.0.0.1`) que sirve el prefijo en RAM y continúa por streaming."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_token: Optional[str] = None
        self._active_entry: Optional[PreloadedTrackBuffer] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._closed: bool = False

    def _ensure_started(self) -> int:
        with self._lock:
            if self._closed:
                raise RuntimeError("InMemoryStreamBridge cerrado.")
            if self._server is not None:
                return int(self._server.server_address[1])

            bridge = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def do_HEAD(self) -> None:
                    self._serve(head_only=True)

                def do_GET(self) -> None:
                    self._serve(head_only=False)

                def _serve(self, *, head_only: bool) -> None:
                    parsed = urlparse(self.path)
                    parts = [p for p in parsed.path.split("/") if p]
                    if len(parts) != 2 or parts[0] != "preload":
                        self.send_error(404)
                        return
                    token = parts[1]
                    entry = bridge._get_entry(token)
                    if entry is None:
                        self.send_error(404)
                        return

                    total = entry.total_size
                    buf = entry.buffer
                    buf_len = len(buf)
                    range_req = _parse_range_header(self.headers.get("Range"), total)

                    if range_req is not None:
                        start, end = range_req
                        if total is not None and start >= total:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        if end is None and total is not None:
                            end = total - 1
                        self.send_response(206)
                        self.send_header("Content-Type", entry.content_type or "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        if total is not None and end is not None:
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(max(0, end - start + 1)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                    else:
                        start = 0
                        end = (total - 1) if total is not None else None
                        self.send_response(200)
                        self.send_header("Content-Type", entry.content_type or "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        if total is not None:
                            self.send_header("Content-Length", str(total))
                        self.send_header("Connection", "close")
                        self.end_headers()

                    if head_only:
                        return

                    pos = start
                    try:
                        # 1. Servir inmediatamente desde RAM la porción precargada
                        if pos < buf_len:
                            mem_end = buf_len if end is None else min(buf_len, end + 1)
                            mv = memoryview(buf)
                            while pos < mem_end and not bridge._is_stale(token):
                                chunk_end = min(mem_end, pos + DEFAULT_CHUNK_SIZE)
                                self.wfile.write(mv[pos:chunk_end])
                                pos = chunk_end
                            self.wfile.flush()

                        # 2. Si el archivo ya terminó en RAM o se alcanzó el fin solicitado, terminar
                        if end is not None and pos > end:
                            return
                        if total is not None and pos >= total:
                            return
                        if bridge._is_stale(token):
                            return

                        # 3. Continuar de forma transparente desde la URL remota de TIDAL
                        upstream_range = f"bytes={pos}-{end}" if end is not None else f"bytes={pos}-"
                        with _http_get(
                            entry.stream_info.url,
                            headers={"Range": upstream_range},
                            stream=True,
                            timeout=(8, 25),
                        ) as resp:
                            if resp.status_code not in (200, 206):
                                return
                            for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                                if bridge._is_stale(token):
                                    return
                                if not chunk:
                                    continue
                                if end is not None:
                                    remaining = (end - pos) + 1
                                    if remaining <= 0:
                                        return
                                    if len(chunk) > remaining:
                                        chunk = chunk[:remaining]
                                self.wfile.write(chunk)
                                pos += len(chunk)
                                if end is not None and pos > end:
                                    return
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return
                    except Exception as exc:
                        logger.debug("Error continuando stream desde puente RAM: %s", exc)

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            server.daemon_threads = True
            server.allow_reuse_address = True
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="TidalFast-RamStreamBridge",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            return int(server.server_address[1])

    def _get_entry(self, token: str) -> Optional[PreloadedTrackBuffer]:
        with self._lock:
            if self._active_token == token:
                return self._active_entry
            return None

    def _is_stale(self, token: str) -> bool:
        with self._lock:
            return self._closed or self._active_token != token

    def register(self, entry: PreloadedTrackBuffer) -> str:
        """Registra un buffer en RAM como stream activo y devuelve su URL loopback."""
        port = self._ensure_started()
        token = secrets.token_urlsafe(12)
        with self._lock:
            self._active_token = token
            self._active_entry = entry
        return f"http://127.0.0.1:{port}/preload/{token}"

    def clear_active(self) -> None:
        """Invalida el stream activo y libera su referencia de RAM."""
        with self._lock:
            self._active_token = None
            self._active_entry = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_token = None
            self._active_entry = None
            server = self._server
            self._server = None
            self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass


class NextTrackPreloader:
    """Precarga cancelable en segundo plano de ~10 s de la siguiente pista (solo RAM)."""

    def __init__(
        self,
        *,
        stream_resolver: Callable[[int], StreamInfo],
        quality_getter: Callable[[], str],
        delay_seconds: float = 2.0,
        target_seconds: float = TARGET_PRELOAD_SECONDS,
        max_bytes: int = MAX_PRELOAD_BYTES,
    ) -> None:
        self._resolve_stream = stream_resolver
        self._get_quality = quality_getter
        self._delay_seconds = max(0.0, float(delay_seconds))
        self._target_seconds = max(2.0, min(15.0, float(target_seconds)))
        self._max_bytes = max(64 * 1024, min(MAX_PRELOAD_BYTES, int(max_bytes)))

        self._lock = threading.Lock()
        self._generation: int = 0
        self._cancel_event = threading.Event()
        self._entry: Optional[PreloadedTrackBuffer] = None
        self._loading_track_id: Optional[int] = None
        self._loading_title: str = ""
        self._closed: bool = False

    def schedule(self, track: Optional[TrackMetadata]) -> None:
        """Programa la precarga en RAM de `track`, cancelando cualquier precarga previa."""
        if track is None:
            self.cancel_and_clear()
            return

        desired_quality = (self._get_quality() or "").strip().upper()
        with self._lock:
            if self._closed:
                return
            # Si ya tenemos esta misma pista precargada con la misma calidad y sin expirar, conservarla
            if (
                self._entry is not None
                and self._entry.track_id == track.track_id
                and self._entry.quality == desired_quality
                and not self._entry.is_expired()
            ):
                return
            # Si ya se está cargando esta misma pista, no reiniciar
            if self._loading_track_id == track.track_id:
                return

            self._cancel_event.set()
            self._generation += 1
            gen = self._generation
            cancel_ev = threading.Event()
            self._cancel_event = cancel_ev
            self._entry = None
            self._loading_track_id = track.track_id
            self._loading_title = track.title

        threading.Thread(
            target=self._worker,
            args=(track, desired_quality, gen, cancel_ev),
            name="TidalFast-NextTrackPreload",
            daemon=True,
        ).start()

    def _is_cancelled(self, gen: int, cancel_ev: threading.Event) -> bool:
        if cancel_ev.is_set():
            return True
        with self._lock:
            return self._closed or self._generation != gen

    def _worker(
        self,
        track: TrackMetadata,
        expected_quality: str,
        gen: int,
        cancel_ev: threading.Event,
    ) -> None:
        try:
            if self._delay_seconds > 0.0 and cancel_ev.wait(self._delay_seconds):
                return
            if self._is_cancelled(gen, cancel_ev):
                return

            stream_info = self._resolve_stream(track.track_id)
            if self._is_cancelled(gen, cancel_ev):
                return

            # Solo precargamos bytes HTTP directos en RAM (DASH conserva StreamInfo en memoria con 0 disco)
            buf_bytes = b""
            content_type = "application/octet-stream"
            total_size: Optional[int] = None

            if not stream_info.is_dash and stream_info.url.startswith(("http://", "https://")):
                target_bytes = min(
                    self._max_bytes,
                    estimate_preload_bytes(stream_info, self._target_seconds),
                )
                buf_bytes, content_type, total_size = self._download_prefix_ram(
                    stream_info.url,
                    target_bytes=target_bytes,
                    gen=gen,
                    cancel_ev=cancel_ev,
                )
                if self._is_cancelled(gen, cancel_ev):
                    return

            if self._is_cancelled(gen, cancel_ev):
                return

            entry = PreloadedTrackBuffer(
                track_id=track.track_id,
                title=track.title,
                artist=track.artist,
                quality=expected_quality,
                stream_info=stream_info,
                buffer=buf_bytes,
                content_type=content_type,
                total_size=total_size,
                preloaded_at=time.time(),
            )
            with self._lock:
                if self._closed or self._generation != gen or cancel_ev.is_set():
                    return
                self._entry = entry
                self._loading_track_id = None
                self._loading_title = ""
            logger.debug(
                "Precarga RAM lista: %s — %s (%d bytes)",
                track.artist,
                track.title,
                len(buf_bytes),
            )
        except Exception as exc:
            logger.debug("Precarga silenciosa omitida para '%s': %s", track.title, exc)
            with self._lock:
                if self._generation == gen:
                    self._loading_track_id = None
                    self._loading_title = ""

    def _download_prefix_ram(
        self,
        url: str,
        *,
        target_bytes: int,
        gen: int,
        cancel_ev: threading.Event,
    ) -> tuple[bytes, str, Optional[int]]:
        """Descarga hasta `target_bytes` únicamente en RAM, abortando al instante si se cancela."""
        limit = max(64 * 1024, min(self._max_bytes, int(target_bytes)))
        headers = {"Range": f"bytes=0-{limit - 1}"}
        data = bytearray()
        content_type = "application/octet-stream"
        total_size: Optional[int] = None

        with _http_get(url, headers=headers, stream=True, timeout=(5, 12)) as resp:
            if resp.status_code not in (200, 206):
                raise RuntimeError(f"HTTP {resp.status_code} en precarga RAM")
            content_type = resp.headers.get("Content-Type", content_type)
            total_size = _parse_content_range_total(resp.headers.get("Content-Range"))
            if total_size is None and resp.status_code == 200:
                cl = resp.headers.get("Content-Length", "").strip()
                if cl.isdigit():
                    total_size = int(cl)

            for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                if self._is_cancelled(gen, cancel_ev):
                    return b"", content_type, total_size
                if not chunk:
                    continue
                remaining = limit - len(data)
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    data.extend(chunk[:remaining])
                    break
                data.extend(chunk)
                if len(data) >= limit:
                    break

        return bytes(data), content_type, total_size

    def consume(self, track_id: int, quality: Optional[str] = None) -> Optional[PreloadedTrackBuffer]:
        """Consume y devuelve el buffer en RAM si coincide `track_id`, calidad y vigencia."""
        desired_q = ((quality if quality is not None else self._get_quality()) or "").strip().upper()
        with self._lock:
            entry = self._entry
            if entry is None:
                return None
            if entry.track_id != track_id:
                return None
            if desired_q and entry.quality and entry.quality != desired_q:
                self._entry = None
                return None
            if entry.is_expired():
                self._entry = None
                return None
            self._entry = None
            return entry

    def cancel_and_clear(self) -> int:
        """Cancela cualquier precarga en curso y libera inmediatamente el buffer de RAM."""
        with self._lock:
            freed = len(self._entry.buffer) if self._entry is not None else 0
            self._cancel_event.set()
            self._generation += 1
            self._cancel_event = threading.Event()
            self._entry = None
            self._loading_track_id = None
            self._loading_title = ""
            return freed

    def get_stats(self) -> dict[str, Any]:
        """Devuelve estado y uso actual del buffer volátil de precarga en RAM."""
        with self._lock:
            if self._entry is not None and not self._entry.is_expired():
                return {
                    "state": "ready",
                    "size_bytes": len(self._entry.buffer),
                    "track_id": self._entry.track_id,
                    "title": self._entry.title,
                    "artist": self._entry.artist,
                }
            if self._loading_track_id is not None:
                return {
                    "state": "loading",
                    "size_bytes": 0,
                    "track_id": self._loading_track_id,
                    "title": self._loading_title,
                    "artist": "",
                }
            return {
                "state": "idle",
                "size_bytes": 0,
                "track_id": None,
                "title": "",
                "artist": "",
            }

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_and_clear()
