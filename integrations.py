r"""Integraciones opt-in y offline-safe: Discord Rich Presence IPC y Scrobbling.

- **Discord Rich Presence:** cliente ligero por named pipe en Windows
  (`\\.\pipe\discord-ipc-0`..`9`) sin dependencias externas.
- **Scrobbling (ListenBrainz / Last.fm):** envía `now playing` al iniciar y
  envía `scrobble` una sola vez por reproducción al cumplir la regla estándar
  (>= min(50% de duración, 240 s), con duración >= 30 s).
- **Seguridad:** jamás registra tokens, API keys, secrets ni firmas en los logs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import queue
import struct
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

import requests

logger = logging.getLogger(__name__)

# Opcodes del protocolo Discord IPC
DISCORD_OP_HANDSHAKE = 0
DISCORD_OP_FRAME = 1
DISCORD_OP_CLOSE = 2

LISTENBRAINZ_SUBMIT_URL = "https://api.listenbrainz.org/1/submit-listens"
LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"

MIN_SCROBBLE_DURATION_SEC = 30.0
MAX_SCROBBLE_WAIT_SEC = 240.0
MAX_RETRY_QUEUE = 50
HTTP_TIMEOUT_SEC = 5.0
DISCORD_BACKOFF_INITIAL_SEC = 15.0
DISCORD_BACKOFF_MAX_SEC = 60.0

_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "your_discord_client_id_here",
        "your_listenbrainz_token_here",
        "your_lastfm_api_key_here",
        "your_lastfm_api_secret_here",
        "your_lastfm_session_key_here",
    }
)


def _clean_secret(value: str) -> str:
    clean = (value or "").strip()
    return "" if clean.lower() in _PLACEHOLDER_VALUES else clean


def scrobble_threshold_sec(duration_sec: float) -> Optional[float]:
    """Calcula el umbral estándar de scrobble (`None` si la pista dura < 30 s)."""
    dur = float(duration_sec or 0.0)
    if dur < MIN_SCROBBLE_DURATION_SEC:
        return None
    return min(dur * 0.5, MAX_SCROBBLE_WAIT_SEC)


def encode_discord_frame(opcode: int, payload: dict[str, Any]) -> bytes:
    """Codifica un frame binario de Discord IPC (`<II` opcode, length + JSON UTF-8)."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return struct.pack("<II", int(opcode), len(body)) + body


def build_lastfm_signature(params: dict[str, str], api_secret: str) -> str:
    """Calcula la firma MD5 `api_sig` requerida por Last.fm (sin incluir `format`)."""
    chunks = [f"{k}{params[k]}" for k in sorted(params) if k != "format"]
    raw = ("".join(chunks) + api_secret).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class ActiveTrack:
    artist: str
    title: str
    album: str = ""
    duration_sec: float = 0.0
    started_at: int = 0
    play_id: str = ""


def _peek_pipe_available(pipe: Any) -> Optional[int]:
    """Devuelve bytes disponibles en un named pipe de Windows sin bloquear, o `None` si no aplica."""
    if platform.system() != "Windows":
        return None
    fileno_fn = getattr(pipe, "fileno", None)
    if not callable(fileno_fn):
        return None
    try:
        import ctypes
        import msvcrt

        fd = fileno_fn()
        handle = msvcrt.get_osfhandle(fd)
        avail = ctypes.c_uint32(0)
        ok = ctypes.windll.kernel32.PeekNamedPipe(
            ctypes.c_void_p(handle),
            None,
            0,
            None,
            ctypes.byref(avail),
            None,
        )
        if not ok:
            return -1
        return int(avail.value)
    except Exception:
        return None


def _read_exact(pipe: Any, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = pipe.read(count - len(buf))
        if not chunk:
            return b""
        buf.extend(chunk)
    return bytes(buf)


def _read_discord_frame(pipe: Any, *, wait_sec: float = 0.0, max_bytes: int = 65536) -> Optional[tuple[int, dict[str, Any]]]:
    """Lee un frame de respuesta de Discord IPC sin bloquear indefinidamente."""
    read_fn = getattr(pipe, "read", None)
    if not callable(read_fn):
        return None

    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        avail = _peek_pipe_available(pipe)
        if avail is not None:
            if avail < 0:
                raise OSError("Discord pipe closed")
            if avail < 8:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
                continue
        break

    header = _read_exact(pipe, 8)
    if len(header) != 8:
        return None
    opcode, length = struct.unpack("<II", header)
    if length < 0 or length > max_bytes:
        raise ValueError(f"Invalid Discord IPC frame length: {length}")
    body_bytes = _read_exact(pipe, length) if length > 0 else b"{}"
    if length > 0 and len(body_bytes) != length:
        return None
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
        return opcode, payload if isinstance(payload, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return opcode, {}


class DiscordIPCClient:
    """Cliente IPC ligero de Discord Rich Presence (Windows named pipe)."""

    def __init__(
        self,
        *,
        client_id_getter: Callable[[], str],
        pipe_opener: Optional[Callable[[str], Any]] = None,
        platform_name: Optional[str] = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client_id_getter = client_id_getter
        self._pipe_opener = pipe_opener
        self._platform_name = platform_name if platform_name is not None else platform.system()
        self._time = time_fn

        self._pipe: Any = None
        self._connected_client_id: str = ""
        self._next_retry_at: float = 0.0
        self._backoff_sec: float = DISCORD_BACKOFF_INITIAL_SEC
        self._warned_offline: bool = False

    def _open_pipe(self) -> Any:
        if self._pipe_opener is not None:
            for idx in range(10):
                pipe = self._pipe_opener(rf"\\.\pipe\discord-ipc-{idx}")
                if pipe is not None:
                    return pipe
            return None

        if self._platform_name != "Windows":
            return None
        for idx in range(10):
            path = rf"\\.\pipe\discord-ipc-{idx}"
            try:
                return open(path, "r+b", buffering=0)
            except OSError:
                continue
        return None

    def _send_frame(self, opcode: int, payload: dict[str, Any]) -> bool:
        if self._pipe is None:
            return False
        data = encode_discord_frame(opcode, payload)
        try:
            self._pipe.write(data)
            self._pipe.flush()
            return True
        except OSError:
            self.disconnect()
            return False

    def _drain_replies(self, *, wait_sec: float = 0.02, max_frames: int = 4) -> Optional[tuple[int, dict[str, Any]]]:
        """Drena respuestas pendientes de Discord IPC para evitar saturar el buffer del pipe."""
        if self._pipe is None:
            return None
        last: Optional[tuple[int, dict[str, Any]]] = None
        for idx in range(max_frames):
            try:
                frame = _read_discord_frame(self._pipe, wait_sec=(wait_sec if idx == 0 else 0.0))
            except (OSError, ValueError, struct.error):
                self.disconnect()
                return None
            if frame is None:
                break
            last = frame
            if frame[0] == DISCORD_OP_CLOSE:
                self.disconnect()
                return frame
        return last

    def _ensure_connected(self, client_id: str) -> bool:
        if self._pipe is not None and self._connected_client_id == client_id:
            return True
        if self._pipe is not None:
            self.disconnect()

        now = self._time()
        if now < self._next_retry_at:
            return False

        pipe = self._open_pipe()
        if pipe is None:
            self._next_retry_at = now + self._backoff_sec
            self._backoff_sec = min(DISCORD_BACKOFF_MAX_SEC, self._backoff_sec * 2.0)
            if not self._warned_offline:
                self._warned_offline = True
                logger.info("Discord IPC no disponible; se reintentará en segundo plano.")
            return False

        self._pipe = pipe
        self._connected_client_id = client_id
        if not self._send_frame(DISCORD_OP_HANDSHAKE, {"v": 1, "client_id": client_id}):
            self._next_retry_at = now + self._backoff_sec
            self._backoff_sec = min(DISCORD_BACKOFF_MAX_SEC, self._backoff_sec * 2.0)
            return False

        try:
            reply = _read_discord_frame(self._pipe, wait_sec=0.25)
        except (OSError, ValueError, struct.error):
            self.disconnect()
            self._next_retry_at = now + self._backoff_sec
            self._backoff_sec = min(DISCORD_BACKOFF_MAX_SEC, self._backoff_sec * 2.0)
            return False

        if reply is not None:
            op, data = reply
            if op == DISCORD_OP_CLOSE or str(data.get("evt") or "").upper() == "ERROR":
                self.disconnect()
                self._next_retry_at = now + self._backoff_sec
                self._backoff_sec = min(DISCORD_BACKOFF_MAX_SEC, self._backoff_sec * 2.0)
                if not self._warned_offline:
                    self._warned_offline = True
                    logger.warning("Discord IPC rechazó el handshake; verifica DISCORD_CLIENT_ID.")
                return False

        self._backoff_sec = DISCORD_BACKOFF_INITIAL_SEC
        self._next_retry_at = 0.0
        self._warned_offline = False
        return True

    def set_activity(
        self,
        *,
        artist: str,
        title: str,
        album: str = "",
        duration_sec: float = 0.0,
        position_sec: float = 0.0,
        is_playing: bool = True,
    ) -> bool:
        client_id = _clean_secret(self._client_id_getter())
        if not client_id:
            return False
        if not self._ensure_connected(client_id):
            return False

        activity: dict[str, Any] = {
            "details": (title or "")[:128] or "TidalFast DJ",
            "state": (artist or "")[:128] or "TIDAL",
        }
        if album:
            activity["assets"] = {"large_text": album[:128]}
        if is_playing:
            now_unix = int(time.time())
            start_ts = max(0, now_unix - max(0, int(position_sec)))
            timestamps: dict[str, int] = {"start": start_ts}
            if duration_sec and duration_sec > 0:
                timestamps["end"] = start_ts + int(round(duration_sec))
            activity["timestamps"] = timestamps

        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": activity},
            "nonce": str(uuid.uuid4()),
        }
        ok = self._send_frame(DISCORD_OP_FRAME, payload)
        if ok:
            self._drain_replies()
        return ok

    def clear_activity(self) -> bool:
        if self._pipe is None:
            return False
        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": None},
            "nonce": str(uuid.uuid4()),
        }
        ok = self._send_frame(DISCORD_OP_FRAME, payload)
        if ok:
            self._drain_replies()
        return ok

    def disconnect(self) -> None:
        pipe = self._pipe
        self._pipe = None
        self._connected_client_id = ""
        if pipe is not None:
            try:
                pipe.write(encode_discord_frame(DISCORD_OP_CLOSE, {}))
            except OSError:
                pass
            try:
                pipe.close()
            except OSError:
                pass


class IntegrationsManager:
    """Orquesta Discord Rich Presence y Scrobbling (ListenBrainz / Last.fm)."""

    def __init__(
        self,
        *,
        discord_enabled: bool = False,
        listenbrainz_enabled: bool = False,
        lastfm_enabled: bool = False,
        credentials_getter: Optional[Callable[[], dict[str, str]]] = None,
        http_post: Optional[Callable[..., Any]] = None,
        discord_client: Optional[DiscordIPCClient] = None,
        start_worker: bool = True,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._discord_enabled = bool(discord_enabled)
        self._listenbrainz_enabled = bool(listenbrainz_enabled)
        self._lastfm_enabled = bool(lastfm_enabled)
        self._credentials_getter = credentials_getter or (lambda: {})
        self._http_post = http_post if http_post is not None else requests.post
        self._time = time_fn

        self._discord = discord_client or DiscordIPCClient(
            client_id_getter=lambda: self._get_cred("discord_client_id")
        )

        self._active_track: Optional[ActiveTrack] = None
        self._is_playing: bool = False
        self._accumulated_sec: float = 0.0
        self._last_tick_mono: Optional[float] = None
        self._scrobbled_play_ids: deque[str] = deque(maxlen=64)
        self._retry_queue: deque[tuple[str, dict[str, Any]]] = deque(maxlen=MAX_RETRY_QUEUE)
        self._warned_auth: set[str] = set()

        self._events: queue.Queue[Optional[tuple[str, Any]]] = queue.Queue(maxsize=128)
        self._closed = False
        self._worker: Optional[threading.Thread] = None
        if start_worker:
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="TidalFast-Integrations",
                daemon=True,
            )
            self._worker.start()

    def _get_cred(self, key: str) -> str:
        try:
            creds = self._credentials_getter() or {}
            return _clean_secret(str(creds.get(key, "")))
        except Exception:
            return ""

    def set_enabled(
        self,
        *,
        discord_rpc_enabled: Optional[bool] = None,
        scrobble_listenbrainz_enabled: Optional[bool] = None,
        scrobble_lastfm_enabled: Optional[bool] = None,
    ) -> None:
        clear_discord = False
        with self._lock:
            if discord_rpc_enabled is not None:
                new_d = bool(discord_rpc_enabled)
                if self._discord_enabled and not new_d:
                    clear_discord = True
                self._discord_enabled = new_d
            if scrobble_listenbrainz_enabled is not None:
                self._listenbrainz_enabled = bool(scrobble_listenbrainz_enabled)
            if scrobble_lastfm_enabled is not None:
                self._lastfm_enabled = bool(scrobble_lastfm_enabled)
        if clear_discord:
            self._enqueue("discord_clear", None)

    def get_retry_queue_size(self) -> int:
        with self._lock:
            return len(self._retry_queue)

    def _enqueue(self, kind: str, payload: Any) -> None:
        with self._lock:
            if self._closed:
                return
            worker_running = self._worker is not None and self._worker.is_alive()
        if not worker_running:
            self._process_event(kind, payload)
            return
        try:
            self._events.put_nowait((kind, payload))
        except queue.Full:
            logger.debug("Cola de integraciones llena; evento %s descartado.", kind)

    def on_track_started(
        self,
        *,
        artist: str,
        title: str,
        album: str = "",
        duration_sec: float = 0.0,
    ) -> None:
        """Registra inicio de nueva pista, actualiza Discord y envía `now playing`."""
        clean_artist = (artist or "").strip()
        clean_title = (title or "").strip()
        if not clean_artist or not clean_title:
            return

        track = ActiveTrack(
            artist=clean_artist,
            title=clean_title,
            album=(album or "").strip(),
            duration_sec=max(0.0, float(duration_sec or 0.0)),
            started_at=int(time.time()),
            play_id=uuid.uuid4().hex,
        )
        with self._lock:
            self._active_track = track
            self._is_playing = True
            self._accumulated_sec = 0.0
            self._last_tick_mono = self._time()
            send_discord = self._discord_enabled
            send_lb = self._listenbrainz_enabled
            send_lfm = self._lastfm_enabled

        if send_discord:
            self._enqueue("discord_set", (track, 0.0, True))
        if send_lb or send_lfm:
            self._enqueue("now_playing", (track, send_lb, send_lfm))

    def on_playback_progress(self, *, position_sec: float, duration_sec: float, is_playing: bool) -> None:
        """Acumula tiempo reproducido y dispara scrobble al cruzar el umbral estándar."""
        to_scrobble: Optional[ActiveTrack] = None
        discord_update: Optional[tuple[ActiveTrack, float, bool]] = None

        now = self._time()
        with self._lock:
            track = self._active_track
            if track is None:
                return
            if duration_sec and duration_sec > 0 and abs(duration_sec - track.duration_sec) >= 1.0:
                track = ActiveTrack(
                    artist=track.artist,
                    title=track.title,
                    album=track.album,
                    duration_sec=float(duration_sec),
                    started_at=track.started_at,
                    play_id=track.play_id,
                )
                self._active_track = track

            prev_playing = self._is_playing
            if prev_playing and self._last_tick_mono is not None:
                dt = max(0.0, min(5.0, now - self._last_tick_mono))
                self._accumulated_sec += dt
            self._last_tick_mono = now
            self._is_playing = bool(is_playing)

            if prev_playing != self._is_playing and self._discord_enabled:
                discord_update = (track, float(position_sec or 0.0), self._is_playing)

            if (self._listenbrainz_enabled or self._lastfm_enabled) and track.play_id not in self._scrobbled_play_ids:
                threshold = scrobble_threshold_sec(track.duration_sec)
                if threshold is not None and self._accumulated_sec >= threshold:
                    self._scrobbled_play_ids.append(track.play_id)
                    to_scrobble = track
            send_lb = self._listenbrainz_enabled
            send_lfm = self._lastfm_enabled

        if discord_update is not None:
            self._enqueue("discord_set", discord_update)
        if to_scrobble is not None:
            self._enqueue("scrobble", (to_scrobble, send_lb, send_lfm))

    def on_stopped(self) -> None:
        with self._lock:
            self._active_track = None
            self._is_playing = False
            self._accumulated_sec = 0.0
            self._last_tick_mono = None
            send_discord = self._discord_enabled
        if send_discord:
            self._enqueue("discord_clear", None)

    def _worker_loop(self) -> None:
        while True:
            item = self._events.get()
            if item is None:
                break
            kind, payload = item
            try:
                self._process_event(kind, payload)
            except Exception:
                logger.debug("Error procesando evento de integración %s", kind, exc_info=True)

    def _process_event(self, kind: str, payload: Any) -> None:
        if kind == "discord_set":
            track, pos_sec, is_playing = payload
            self._discord.set_activity(
                artist=track.artist,
                title=track.title,
                album=track.album,
                duration_sec=track.duration_sec,
                position_sec=pos_sec,
                is_playing=is_playing,
            )
        elif kind == "discord_clear":
            self._discord.clear_activity()
            self._discord.disconnect()
        elif kind == "now_playing":
            track, send_lb, send_lfm = payload
            if send_lb:
                self._submit_listenbrainz(track, listen_type="playing_now")
            if send_lfm:
                self._submit_lastfm(track, method="track.updateNowPlaying")
        elif kind == "scrobble":
            track, send_lb, send_lfm = payload
            self.flush_retry_queue()
            if send_lb:
                self._submit_listenbrainz(track, listen_type="single")
            if send_lfm:
                self._submit_lastfm(track, method="track.scrobble")

    def _warn_auth_once(self, service: str, code: str | int) -> None:
        key = f"{service}:{code}"
        with self._lock:
            if key in self._warned_auth:
                return
            self._warned_auth.add(key)
        logger.warning("Scrobbling %s rechazado (%s). Revisa tus credenciales en .env.", service, code)

    def _submit_listenbrainz(self, track: ActiveTrack, *, listen_type: str, enqueue_retry: bool = True) -> str:
        token = self._get_cred("listenbrainz_token")
        if not token:
            return "drop"

        track_meta: dict[str, Any] = {
            "artist_name": track.artist,
            "track_name": track.title,
        }
        if track.album:
            track_meta["release_name"] = track.album
        listen: dict[str, Any] = {"track_metadata": track_meta}
        if listen_type == "single":
            listen["listened_at"] = track.started_at or int(time.time())

        body = {"listen_type": listen_type, "payload": [listen]}
        headers = {"Authorization": f"Token {token}"}
        try:
            resp = self._http_post(
                LISTENBRAINZ_SUBMIT_URL,
                json=body,
                headers=headers,
                timeout=HTTP_TIMEOUT_SEC,
            )
            if 200 <= resp.status_code < 300:
                return "ok"
            if 400 <= resp.status_code < 500:
                self._warn_auth_once("ListenBrainz", f"HTTP {resp.status_code}")
                return "drop"
            logger.debug("ListenBrainz error transitorio HTTP %s", resp.status_code)
        except (requests.RequestException, OSError):
            logger.debug("ListenBrainz inaccesible; error de red.")

        if enqueue_retry and listen_type == "single":
            with self._lock:
                self._retry_queue.append(("listenbrainz", {"track": track}))
        return "retry"

    def _submit_lastfm(self, track: ActiveTrack, *, method: str, enqueue_retry: bool = True) -> str:
        api_key = self._get_cred("lastfm_api_key")
        api_secret = self._get_cred("lastfm_api_secret")
        session_key = self._get_cred("lastfm_session_key")
        if not api_key or not api_secret or not session_key:
            return "drop"

        params: dict[str, str] = {
            "method": method,
            "api_key": api_key,
            "sk": session_key,
            "artist": track.artist,
            "track": track.title,
        }
        if track.album:
            params["album"] = track.album
        if method == "track.scrobble":
            params["timestamp"] = str(track.started_at or int(time.time()))
        params["api_sig"] = build_lastfm_signature(params, api_secret)
        params["format"] = "json"

        try:
            resp = self._http_post(LASTFM_API_URL, data=params, timeout=HTTP_TIMEOUT_SEC)
            if 200 <= resp.status_code < 300:
                json_fn = getattr(resp, "json", None)
                if callable(json_fn):
                    try:
                        data = json_fn()
                    except (ValueError, TypeError):
                        data = None
                    if isinstance(data, dict) and data.get("error") is not None:
                        err_code = data.get("error")
                        self._warn_auth_once("Last.fm", f"API error {err_code}")
                        return "drop"
                return "ok"
            if 400 <= resp.status_code < 500:
                self._warn_auth_once("Last.fm", f"HTTP {resp.status_code}")
                return "drop"
            logger.debug("Last.fm error transitorio HTTP %s", resp.status_code)
        except (requests.RequestException, OSError):
            logger.debug("Last.fm inaccesible; error de red.")

        if enqueue_retry and method == "track.scrobble":
            with self._lock:
                self._retry_queue.append(("lastfm", {"track": track}))
        return "retry"

    def flush_retry_queue(self) -> int:
        """Reintenta scrobbles en cola FIFO acotada. Descarta errores permanentes o servicios deshabilitados."""
        with self._lock:
            pending = list(self._retry_queue)
            self._retry_queue.clear()
            lb_on = self._listenbrainz_enabled
            lfm_on = self._lastfm_enabled
        if not pending:
            return 0
        sent = 0
        remaining: list[tuple[str, dict[str, Any]]] = []
        for service, item in pending:
            track = item["track"]
            if service == "listenbrainz":
                if not lb_on:
                    continue
                outcome = self._submit_listenbrainz(track, listen_type="single", enqueue_retry=False)
            else:
                if not lfm_on:
                    continue
                outcome = self._submit_lastfm(track, method="track.scrobble", enqueue_retry=False)
            if outcome == "ok":
                sent += 1
            elif outcome == "retry":
                remaining.append((service, item))
        if remaining:
            with self._lock:
                for entry in reversed(remaining):
                    self._retry_queue.appendleft(entry)
        return sent

    def close(self) -> None:
        """Detiene el worker de integraciones y cierra el pipe de Discord de forma idempotente."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
            self._worker = None
        if worker is not None:
            try:
                self._events.put_nowait(None)
            except queue.Full:
                pass
            worker.join(timeout=1.0)
        self._discord.disconnect()
