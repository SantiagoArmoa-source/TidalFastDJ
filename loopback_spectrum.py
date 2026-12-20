"""Optional Python wrapper for real-time WASAPI loopback FFT spectrum reading.

Degrades gracefully to `None` / no-op when `tidalfast_dsp` is absent, running on a
non-Windows platform, or when WASAPI loopback initialization fails (for example,
when `libmpv` holds the output endpoint in WASAPI Exclusive mode).
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

try:
    import tidalfast_dsp as _tidalfast_dsp
except ImportError:
    _tidalfast_dsp = None

logger = logging.getLogger(__name__)

DEFAULT_BANDS: int = 14
MAX_BANDS: int = 32


class LoopbackSpectrumReader:
    """Thread-safe lifecycle wrapper around optional `tidalfast_dsp` loopback helpers."""

    def __init__(self, module: Any = _tidalfast_dsp, *, bands: int = DEFAULT_BANDS) -> None:
        self._module = module
        self._bands = max(1, min(MAX_BANDS, int(bands)))
        self._lock = threading.Lock()
        self._running = False
        self._failed = False
        self._warned_once = False

    def is_available(self) -> bool:
        """Returns True if the loaded module exposes loopback functions."""
        mod = self._module
        return (
            mod is not None
            and callable(getattr(mod, "start_loopback", None))
            and callable(getattr(mod, "read_spectrum", None))
            and callable(getattr(mod, "stop_loopback", None))
        )

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> bool:
        """Starts loopback capture once; returns False cleanly on unavailable/error."""
        with self._lock:
            if self._running:
                return True
            if self._failed or not self.is_available():
                return False
            start_fn = getattr(self._module, "start_loopback")
            try:
                ok = bool(start_fn())
            except Exception as exc:
                if not self._warned_once:
                    self._warned_once = True
                    logger.warning("WASAPI loopback start failed; falling back to simulated visualizer: %s", exc)
                self._failed = True
                self._running = False
                return False
            if not ok:
                if not self._warned_once:
                    self._warned_once = True
                    logger.info("WASAPI loopback unavailable (e.g. exclusive audio device); using simulated visualizer.")
                self._failed = True
                self._running = False
                return False
            self._running = True
            return True

    def read_bands(self, bands: Optional[int] = None) -> Optional[list[float]]:
        """Reads normalized `0.0..1.0` spectrum bands, or `None` when inactive/unavailable."""
        count = max(1, min(MAX_BANDS, int(bands if bands is not None else self._bands)))
        with self._lock:
            if not self._running or not self.is_available():
                return None
            read_fn = getattr(self._module, "read_spectrum")
        try:
            raw = read_fn(count)
        except Exception as exc:
            logger.debug("WASAPI loopback read_spectrum failed; stopping capture: %s", exc)
            self.stop()
            return None
        if raw is None:
            with self._lock:
                self._running = False
            return None
        out: list[float] = []
        for val in raw[:count]:
            try:
                num = float(val)
            except (TypeError, ValueError):
                num = 0.0
            if num != num or num < 0.0:
                num = 0.0
            elif num > 1.0:
                num = 1.0
            out.append(num)
        if len(out) < count:
            out.extend([0.0] * (count - len(out)))
        return out

    def reset_failure(self) -> None:
        """Clears latched failure state (e.g. after switching audio output device or mode)."""
        with self._lock:
            self._failed = False
            self._warned_once = False

    def stop(self) -> None:
        """Idempotently stops loopback capture."""
        with self._lock:
            was_running = self._running
            self._running = False
            stop_fn = getattr(self._module, "stop_loopback", None) if self._module is not None else None
        if callable(stop_fn) and was_running:
            try:
                stop_fn()
            except Exception as exc:
                logger.debug("Error stopping WASAPI loopback: %s", exc)


def stop_global_loopback(module: Any = _tidalfast_dsp) -> None:
    """Idempotent helper to ensure module-level loopback capture is stopped at shutdown."""
    if module is None:
        return
    stop_fn = getattr(module, "stop_loopback", None)
    if callable(stop_fn):
        try:
            stop_fn()
        except Exception as exc:
            logger.debug("Error stopping global WASAPI loopback: %s", exc)
