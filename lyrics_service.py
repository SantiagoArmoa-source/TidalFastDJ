"""Cliente opcional y caché acotada para letras sincronizadas (LRC) vía LRCLIB.

Características:
- Sin API key requerida (`https://lrclib.net/api/get` con fallback opcional a `/api/search`).
- Parser puro Python de etiquetas `[mm:ss]`, `[mm:ss.xx]`, `[mm:ss.xxx]`, múltiples marcas
  en una misma línea y `[offset:+/-ms]`.
- Búsqueda O(log N) de la línea activa por posición de reproducción (`bisect_right`).
- Caché en disco acotada (`lyrics_cache.json`: máx. 200 entradas / <= 1 MB).
- Las respuestas HTTP 404 se cachean solo en memoria y los errores de red/offline nunca
  envenenan la caché en disco.
"""

from __future__ import annotations

import bisect
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from config import APP_VERSION, BASE_DIR, atomic_write_text

logger = logging.getLogger(__name__)

DEFAULT_LYRICS_CACHE_FILE: Path = BASE_DIR / "lyrics_cache.json"
MAX_CACHE_ENTRIES: int = 200
MAX_CACHE_BYTES: int = 1024 * 1024  # 1 MiB
NEGATIVE_TTL_SEC: float = 24 * 3600.0
REQUEST_TIMEOUT_SEC: float = 4.0
LRCLIB_GET_URL: str = "https://lrclib.net/api/get"
LRCLIB_SEARCH_URL: str = "https://lrclib.net/api/search"
USER_AGENT: str = f"TidalFastDJ/{APP_VERSION} (desktop-player)"

_TIME_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET_TAG_RE = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class LyricLine:
    """Línea de letra sincronizada ordenada por `timestamp_sec`."""

    timestamp_sec: float
    text: str


@dataclass(frozen=True, slots=True)
class LyricsResult:
    """Resultado de consulta de letras para una pista."""

    status: str  # "found" | "plain" | "not_found" | "offline"
    lines: tuple[LyricLine, ...] = ()
    plain_text: str = ""
    raw_lrc: str = ""
    source: str = ""


def parse_lrc(lrc_text: str) -> list[LyricLine]:
    """Parsea un texto LRC y devuelve las líneas ordenadas cronológicamente.

    Tolera líneas malformadas, etiquetas de metadatos (`[ar:...]`, `[ti:...]`, etc.),
    múltiples marcas de tiempo en la misma línea y `[offset:+/-ms]`.
    """
    if not isinstance(lrc_text, str) or not lrc_text.strip():
        return []

    offset_sec = 0.0
    parsed: list[tuple[float, int, str]] = []
    seq = 0

    for raw_line in lrc_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        off_match = _OFFSET_TAG_RE.match(line)
        if off_match:
            try:
                offset_sec = int(off_match.group(1)) / 1000.0
            except ValueError:
                pass
            continue

        tags = list(_TIME_TAG_RE.finditer(line))
        if not tags:
            continue

        # El texto suele venir tras la última etiqueta de tiempo consecutiva.
        text_start = tags[-1].end()
        text = line[text_start:].strip()
        if not text:
            continue

        for m in tags:
            try:
                mins = int(m.group(1))
                secs = int(m.group(2))
                if secs >= 60:
                    continue
                frac_raw = m.group(3)
                if frac_raw is None:
                    frac = 0.0
                elif len(frac_raw) == 1:
                    frac = int(frac_raw) / 10.0
                elif len(frac_raw) == 2:
                    frac = int(frac_raw) / 100.0
                else:
                    frac = int(frac_raw[:3]) / 1000.0
                ts = mins * 60.0 + secs + frac
            except ValueError:
                continue
            parsed.append((ts, seq, text))
            seq += 1

    if not parsed:
        return []

    adjusted: list[tuple[float, int, str]] = [
        (max(0.0, ts - offset_sec), order, txt) for ts, order, txt in parsed
    ]
    adjusted.sort(key=lambda item: (item[0], item[1]))
    return [LyricLine(timestamp_sec=ts, text=txt) for ts, _order, txt in adjusted]


def active_lyric_index(lines: list[LyricLine] | tuple[LyricLine, ...], position_sec: float) -> int:
    """Devuelve el índice de la línea activa para `position_sec`, o `-1` si aún no inicia."""
    if not lines:
        return -1
    pos = max(0.0, float(position_sec))
    timestamps = [ln.timestamp_sec for ln in lines]
    idx = bisect.bisect_right(timestamps, pos) - 1
    return idx if idx >= 0 else -1


def _normalize_key(artist: str, title: str, album: str = "", duration_sec: float = 0.0) -> str:
    dur_bucket = int(round(max(0.0, float(duration_sec or 0.0)) / 2.0)) * 2
    return "|".join(
        (
            (artist or "").strip().lower(),
            (title or "").strip().lower(),
            (album or "").strip().lower(),
            str(dur_bucket),
        )
    )


class LyricsService:
    """Servicio asíncrono y cacheado de letras sincronizadas (LRCLIB)."""

    def __init__(
        self,
        *,
        cache_path: Optional[Path] = None,
        max_entries: int = MAX_CACHE_ENTRIES,
        max_bytes: int = MAX_CACHE_BYTES,
        timeout_sec: float = REQUEST_TIMEOUT_SEC,
        http_get: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.cache_path: Path = Path(cache_path) if cache_path is not None else DEFAULT_LYRICS_CACHE_FILE
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(256, int(max_bytes))
        self.timeout_sec = max(0.5, float(timeout_sec))
        self._http_get = http_get if http_get is not None else requests.get

        self._lock = threading.Lock()
        self._disk_cache: dict[str, dict[str, Any]] = {}
        self._negative_cache: dict[str, float] = {}
        self._pool: Optional[ThreadPoolExecutor] = None
        self._closed: bool = False
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("No se pudo leer caché de letras %s: %s", self.cache_path, exc)
            return
        if not isinstance(raw, dict):
            return
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return
        cleaned: dict[str, dict[str, Any]] = {}
        for k, v in entries.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            raw_lrc = v.get("raw_lrc", "")
            plain_text = v.get("plain_text", "")
            if not isinstance(raw_lrc, str) or not isinstance(plain_text, str):
                continue
            if not raw_lrc.strip() and not plain_text.strip():
                continue
            ts = v.get("ts", 0.0)
            cleaned[k] = {
                "raw_lrc": raw_lrc,
                "plain_text": plain_text,
                "ts": float(ts) if isinstance(ts, (int, float)) else 0.0,
            }
        with self._lock:
            self._disk_cache = cleaned
            self._prune_unlocked()

    def _serialize_unlocked(self) -> str:
        return json.dumps({"version": 1, "entries": self._disk_cache}, ensure_ascii=False)

    def _prune_unlocked(self) -> None:
        while len(self._disk_cache) > self.max_entries:
            oldest_key = min(self._disk_cache, key=lambda k: float(self._disk_cache[k].get("ts", 0.0)))
            self._disk_cache.pop(oldest_key, None)

        while self._disk_cache:
            encoded = self._serialize_unlocked().encode("utf-8")
            if len(encoded) <= self.max_bytes:
                break
            oldest_key = min(self._disk_cache, key=lambda k: float(self._disk_cache[k].get("ts", 0.0)))
            self._disk_cache.pop(oldest_key, None)

    def _save_cache(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._prune_unlocked()
            payload = self._serialize_unlocked()
        try:
            atomic_write_text(self.cache_path, payload)
        except OSError as exc:
            logger.debug("No se pudo guardar caché de letras %s: %s", self.cache_path, exc)

    def _from_cache_entry(self, entry: dict[str, Any]) -> LyricsResult:
        raw_lrc = str(entry.get("raw_lrc") or "")
        plain_text = str(entry.get("plain_text") or "")
        if raw_lrc.strip():
            lines = tuple(parse_lrc(raw_lrc))
            if lines:
                return LyricsResult(
                    status="found",
                    lines=lines,
                    plain_text=plain_text,
                    raw_lrc=raw_lrc,
                    source="cache",
                )
        if plain_text.strip():
            return LyricsResult(status="plain", plain_text=plain_text, source="cache")
        return LyricsResult(status="not_found", source="cache")

    def _store_positive(self, key: str, raw_lrc: str, plain_text: str) -> None:
        if not raw_lrc.strip() and not plain_text.strip():
            return
        entry_bytes = len(raw_lrc.encode("utf-8")) + len(plain_text.encode("utf-8"))
        if entry_bytes >= self.max_bytes:
            return
        with self._lock:
            self._negative_cache.pop(key, None)
            self._disk_cache[key] = {
                "raw_lrc": raw_lrc,
                "plain_text": plain_text,
                "ts": time.time(),
            }
            self._prune_unlocked()
        self._save_cache()

    def _store_negative_memory(self, key: str) -> None:
        with self._lock:
            if len(self._negative_cache) >= self.max_entries:
                oldest = min(self._negative_cache, key=lambda k: self._negative_cache[k])
                self._negative_cache.pop(oldest, None)
            self._negative_cache[key] = time.time() + NEGATIVE_TTL_SEC

    def fetch_lyrics(
        self,
        *,
        artist: str,
        title: str,
        album: str = "",
        duration_sec: float = 0.0,
    ) -> LyricsResult:
        """Obtiene letras desde caché o LRCLIB de forma síncrona (pensado para hilo de fondo)."""
        clean_artist = (artist or "").strip()
        clean_title = (title or "").strip()
        clean_album = (album or "").strip()
        if not clean_artist or not clean_title:
            return LyricsResult(status="not_found")

        key = _normalize_key(clean_artist, clean_title, clean_album, duration_sec)
        now = time.time()
        with self._lock:
            cached = self._disk_cache.get(key)
            if cached is not None:
                cached["ts"] = now
                return self._from_cache_entry(cached)
            neg_exp = self._negative_cache.get(key)
            if neg_exp is not None and neg_exp > now:
                return LyricsResult(status="not_found", source="cache_neg")
            if neg_exp is not None:
                self._negative_cache.pop(key, None)

        headers = {"User-Agent": USER_AGENT}
        params: dict[str, Any] = {
            "artist_name": clean_artist,
            "track_name": clean_title,
        }
        if clean_album:
            params["album_name"] = clean_album
        if duration_sec and duration_sec > 0:
            params["duration"] = int(round(duration_sec))

        try:
            resp = self._http_get(LRCLIB_GET_URL, params=params, headers=headers, timeout=self.timeout_sec)
            if resp.status_code == 200:
                payload = resp.json()
                result = self._parse_lrclib_payload(payload, key)
                if result is not None:
                    return result
            elif resp.status_code != 404:
                logger.debug("LRCLIB respondió HTTP %s para '%s - %s'", resp.status_code, clean_artist, clean_title)
                return LyricsResult(status="offline")

            # Fallback ligero a búsqueda cuando /api/get devuelve 404.
            search_resp = self._http_get(
                LRCLIB_SEARCH_URL,
                params={"artist_name": clean_artist, "track_name": clean_title},
                headers=headers,
                timeout=self.timeout_sec,
            )
            if search_resp.status_code == 200:
                items = search_resp.json()
                if isinstance(items, list):
                    for item in items:
                        result = self._parse_lrclib_payload(item, key)
                        if result is not None and result.status == "found":
                            return result
                    for item in items:
                        result = self._parse_lrclib_payload(item, key)
                        if result is not None:
                            return result
            elif search_resp.status_code != 404:
                return LyricsResult(status="offline")

            self._store_negative_memory(key)
            return LyricsResult(status="not_found", source="lrclib")
        except (requests.RequestException, ValueError, OSError) as exc:
            logger.debug("No se pudieron obtener letras (offline/error): %s", exc)
            return LyricsResult(status="offline")

    def _parse_lrclib_payload(self, payload: Any, cache_key: str) -> Optional[LyricsResult]:
        if not isinstance(payload, dict):
            return None
        raw_lrc = payload.get("syncedLyrics") or ""
        plain_text = payload.get("plainLyrics") or ""
        if not isinstance(raw_lrc, str):
            raw_lrc = ""
        if not isinstance(plain_text, str):
            plain_text = ""

        if raw_lrc.strip():
            lines = tuple(parse_lrc(raw_lrc))
            if lines:
                self._store_positive(cache_key, raw_lrc, plain_text)
                return LyricsResult(
                    status="found",
                    lines=lines,
                    plain_text=plain_text,
                    raw_lrc=raw_lrc,
                    source="lrclib",
                )
        if plain_text.strip():
            self._store_positive(cache_key, "", plain_text)
            return LyricsResult(status="plain", plain_text=plain_text, source="lrclib")
        return None

    def fetch_async(
        self,
        *,
        artist: str,
        title: str,
        album: str = "",
        duration_sec: float = 0.0,
        callback: Callable[[LyricsResult], None],
    ) -> None:
        """Ejecuta `fetch_lyrics` en segundo plano e invoca `callback` al terminar."""
        with self._lock:
            if self._closed:
                return
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TidalFast-Lyrics")
            pool = self._pool

        def _worker() -> None:
            res = self.fetch_lyrics(
                artist=artist,
                title=title,
                album=album,
                duration_sec=duration_sec,
            )
            with self._lock:
                if self._closed:
                    return
            try:
                callback(res)
            except Exception:
                logger.debug("Error en callback de letras", exc_info=True)

        try:
            pool.submit(_worker)
        except RuntimeError:
            pass

    def close(self) -> None:
        """Detiene el ejecutor en segundo plano de forma segura e idempotente."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pool = self._pool
            self._pool = None
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
