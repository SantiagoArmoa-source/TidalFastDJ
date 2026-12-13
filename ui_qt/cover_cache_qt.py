"""Caché asíncrono LRU de carátulas en `QPixmap` para PySide6."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage, QPixmap

from config import BASE_DIR, atomic_write_bytes

logger = logging.getLogger(__name__)

COVER_CACHE_DIR: Path = BASE_DIR / "cover_cache"
MAX_MEMORY_PIXMAPS: int = 96
MAX_DISK_FILES: int = 140
PRUNE_EVERY_WRITES: int = 20
MAX_DOWNLOAD_BYTES: int = 10 * 1024 * 1024


class QtCoverArtCache(QObject):
    """Descarga, escala y cachea carátulas en disco + `QPixmap` usando señales Qt thread-safe."""

    cover_ready = Signal(str, int, object)
    _decoded = Signal(str, int, object)

    def __init__(self, *, cache_dir: Optional[Path] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.cache_dir: Path = Path(cache_dir) if cache_dir else COVER_CACHE_DIR
        self._pool: Optional[ThreadPoolExecutor] = None
        self._http: Optional[object] = None
        self._mem_lock = threading.Lock()
        self._prune_lock = threading.Lock()
        self._pending_prune_writes: int = 0
        self._pixmaps: OrderedDict[tuple[str, int], QPixmap] = OrderedDict()
        self._inflight: dict[tuple[str, int], list[Callable[[QPixmap], None]]] = {}
        self._closed: bool = False

        self._decoded.connect(self._on_decoded_on_ui)

    def _ensure_http(self):
        if self._http is None:
            import requests
            from requests.adapters import HTTPAdapter

            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._http = sess
        return self._http

    def _disk_path(self, url: str, size: int) -> Path:
        digest = hashlib.sha256(f"{url}|{size}".encode("utf-8")).hexdigest()[:20]
        return self.cache_dir / f"{digest}_{size}.jpg"

    def _prune_disk(self) -> None:
        with self._prune_lock:
            if not self.cache_dir.is_dir():
                return
            entries: list[tuple[float, Path]] = []
            for path in self.cache_dir.glob("*.jpg"):
                try:
                    entries.append((path.stat().st_mtime, path))
                except OSError:
                    continue
            entries.sort(key=lambda item: item[0], reverse=True)
            for _, stale in entries[MAX_DISK_FILES:]:
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass

    def get_cached_pixmap(self, url: str, size: int) -> Optional[QPixmap]:
        key = (url, size)
        with self._mem_lock:
            pix = self._pixmaps.get(key)
            if pix is not None:
                self._pixmaps.move_to_end(key)
            return pix

    def request(
        self,
        url: Optional[str],
        size: int,
        on_ready: Optional[Callable[[QPixmap], None]] = None,
    ) -> Optional[QPixmap]:
        """Devuelve `QPixmap` inmediato si está en RAM o programa descarga/decodificación en background."""
        if self._closed or not url:
            return None

        cached = self.get_cached_pixmap(url, size)
        if cached is not None:
            if on_ready is not None:
                on_ready(cached)
            return cached

        key = (url, size)
        with self._mem_lock:
            if self._closed:
                return None
            if key in self._inflight:
                if on_ready is not None:
                    self._inflight[key].append(on_ready)
                return None
            self._inflight[key] = [on_ready] if on_ready is not None else []
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="TidalFast-QtCover")
            pool = self._pool

        try:
            pool.submit(self._fetch_worker, url, size)
        except RuntimeError:
            with self._mem_lock:
                self._inflight.pop(key, None)
        return None

    def _fetch_worker(self, url: str, size: int) -> None:
        key = (url, size)
        rgb_image = None
        disk_file = self._disk_path(url, size)

        try:
            from PIL import Image

            if disk_file.is_file() and disk_file.stat().st_size > 128:
                with Image.open(disk_file) as img:
                    rgb_image = img.convert("RGB")
                try:
                    os.utime(disk_file, None)
                except OSError:
                    pass
            else:
                http = self._ensure_http()
                with http.get(url, timeout=6, stream=True) as resp:
                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > MAX_DOWNLOAD_BYTES:
                        raise ValueError(f"Carátula excede límite de {MAX_DOWNLOAD_BYTES} bytes")
                    if resp.ok:
                        buf = bytearray()
                        for chunk in resp.iter_content(chunk_size=32768):
                            if self._closed:
                                return
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) > MAX_DOWNLOAD_BYTES:
                                raise ValueError(f"Carátula excede límite de {MAX_DOWNLOAD_BYTES} bytes")
                        if buf:
                            with Image.open(io.BytesIO(buf)) as src:
                                rgb_image = src.convert("RGB").resize((size, size), Image.Resampling.BILINEAR)
                            out_buf = io.BytesIO()
                            rgb_image.save(out_buf, format="JPEG", quality=82, optimize=True)
                            try:
                                atomic_write_bytes(disk_file, out_buf.getvalue())
                                should_prune = False
                                with self._prune_lock:
                                    self._pending_prune_writes += 1
                                    if self._pending_prune_writes >= PRUNE_EVERY_WRITES:
                                        self._pending_prune_writes = 0
                                        should_prune = True
                                if should_prune:
                                    self._prune_disk()
                            except OSError as exc:
                                logger.debug("No se pudo cachear carátula Qt %s: %s", disk_file, exc)
        except Exception as exc:
            logger.debug("Error cargando carátula Qt %s: %s", url[:60], exc)
            rgb_image = None

        if self._closed or rgb_image is None:
            with self._mem_lock:
                self._inflight.pop(key, None)
            return

        try:
            w, h = rgb_image.size
            raw_bytes = rgb_image.tobytes("raw", "RGB")
            qimg = QImage(raw_bytes, w, h, w * 3, QImage.Format.Format_RGB888).copy()
            self._decoded.emit(url, size, qimg)
        except Exception:
            with self._mem_lock:
                self._inflight.pop(key, None)

    def _on_decoded_on_ui(self, url: str, size: int, qimg: object) -> None:
        key = (url, size)
        if self._closed or not isinstance(qimg, QImage):
            with self._mem_lock:
                self._inflight.pop(key, None)
            return
        pix = QPixmap.fromImage(qimg)
        with self._mem_lock:
            self._pixmaps[key] = pix
            self._pixmaps.move_to_end(key)
            while len(self._pixmaps) > MAX_MEMORY_PIXMAPS:
                self._pixmaps.popitem(last=False)
            callbacks = self._inflight.pop(key, [])

        for cb in callbacks:
            try:
                cb(pix)
            except Exception:
                pass
        self.cover_ready.emit(url, size, pix)

    def clear_memory(self) -> None:
        """Libera los `QPixmap` en RAM (el caché en disco no se toca)."""
        with self._mem_lock:
            self._pixmaps.clear()

    def memory_stats(self) -> tuple[int, int]:
        """Devuelve `(cantidad, bytes_aproximados)` de los pixmaps en memoria."""
        with self._mem_lock:
            count = len(self._pixmaps)
            approx = sum(max(0, p.width()) * max(0, p.height()) * 4 for p in self._pixmaps.values())
        return count, approx

    def close(self) -> None:
        self._closed = True
        try:
            self._decoded.disconnect(self._on_decoded_on_ui)
        except (RuntimeError, TypeError):
            pass
        with self._mem_lock:
            self._inflight.clear()
            self._pixmaps.clear()
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            self._pool = None
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
            self._http = None
        with self._prune_lock:
            has_pending = self._pending_prune_writes > 0
            self._pending_prune_writes = 0
        if has_pending:
            try:
                self._prune_disk()
            except Exception:
                pass
