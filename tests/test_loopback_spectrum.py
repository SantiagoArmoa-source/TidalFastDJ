"""Unit tests for the optional WASAPI loopback spectrum wrapper."""

from __future__ import annotations

import math
import unittest
from types import SimpleNamespace

import loopback_spectrum


class TestLoopbackSpectrumWrapper(unittest.TestCase):
    def test_absent_module_falls_back_cleanly(self) -> None:
        reader = loopback_spectrum.LoopbackSpectrumReader(module=None, bands=14)
        self.assertFalse(reader.is_available())
        self.assertFalse(reader.start())
        self.assertFalse(reader.is_running())
        self.assertIsNone(reader.read_bands(14))
        reader.stop()
        reader.stop()
        loopback_spectrum.stop_global_loopback(module=None)

    def test_start_failure_and_exception_fallback(self) -> None:
        false_mod = SimpleNamespace(
            start_loopback=lambda: False,
            read_spectrum=lambda _n: [0.5] * 14,
            stop_loopback=lambda: None,
        )
        reader = loopback_spectrum.LoopbackSpectrumReader(module=false_mod)
        self.assertTrue(reader.is_available())
        self.assertFalse(reader.start())
        self.assertIsNone(reader.read_bands())

        def _boom() -> bool:
            raise RuntimeError("WASAPI exclusive in use")

        err_mod = SimpleNamespace(
            start_loopback=_boom,
            read_spectrum=lambda _n: [0.5] * 14,
            stop_loopback=lambda: None,
        )
        err_reader = loopback_spectrum.LoopbackSpectrumReader(module=err_mod)
        self.assertFalse(err_reader.start())
        self.assertIsNone(err_reader.read_bands())
        err_reader.stop()

    def test_read_sanitizes_values_and_stop_is_idempotent(self) -> None:
        stop_calls = 0

        def _stop() -> None:
            nonlocal stop_calls
            stop_calls += 1

        mod = SimpleNamespace(
            start_loopback=lambda: True,
            read_spectrum=lambda _n: [math.nan, -0.5, 0.25, 1.8, "bad"],
            stop_loopback=_stop,
        )
        reader = loopback_spectrum.LoopbackSpectrumReader(module=mod, bands=6)
        self.assertTrue(reader.start())
        self.assertTrue(reader.start())
        bands = reader.read_bands()
        self.assertEqual(bands, [0.0, 0.0, 0.25, 1.0, 0.0, 0.0])

        reader.stop()
        reader.stop()
        self.assertEqual(stop_calls, 1)
        self.assertFalse(reader.is_running())
        self.assertIsNone(reader.read_bands())

    def test_read_exception_and_none_stop_capture(self) -> None:
        stop_calls = 0

        def _stop() -> None:
            nonlocal stop_calls
            stop_calls += 1

        def _read_fail(_n: int):
            raise OSError("device lost")

        mod = SimpleNamespace(
            start_loopback=lambda: True,
            read_spectrum=_read_fail,
            stop_loopback=_stop,
        )
        reader = loopback_spectrum.LoopbackSpectrumReader(module=mod)
        self.assertTrue(reader.start())
        self.assertIsNone(reader.read_bands())
        self.assertFalse(reader.is_running())
        self.assertEqual(stop_calls, 1)

        none_mod = SimpleNamespace(
            start_loopback=lambda: True,
            read_spectrum=lambda _n: None,
            stop_loopback=lambda: None,
        )
        none_reader = loopback_spectrum.LoopbackSpectrumReader(module=none_mod)
        self.assertTrue(none_reader.start())
        self.assertIsNone(none_reader.read_bands())
        self.assertFalse(none_reader.is_running())

    def test_real_tidalfast_dsp_fft_binding_when_available(self) -> None:
        try:
            import tidalfast_dsp
        except ImportError:
            self.skipTest("tidalfast_dsp .pyd not built in this environment")

        if not callable(getattr(tidalfast_dsp, "compute_spectrum", None)):
            self.skipTest("tidalfast_dsp.compute_spectrum missing")

        sr = 44100
        low = [0.8 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(1024)]
        high = [0.8 * math.sin(2.0 * math.pi * 4000.0 * i / sr) for i in range(1024)]
        low_bands = tidalfast_dsp.compute_spectrum(low, sr, 14)
        high_bands = tidalfast_dsp.compute_spectrum(high, sr, 14)
        self.assertEqual(len(low_bands), 14)
        self.assertEqual(len(high_bands), 14)
        self.assertLess(low_bands.index(max(low_bands)), high_bands.index(max(high_bands)))

        zeros = tidalfast_dsp.compute_spectrum([0.0] * 1024, sr, 14)
        self.assertTrue(all(v == 0.0 for v in zeros))

        safe = tidalfast_dsp.compute_spectrum([math.nan, math.inf, -math.inf, 0.2], sr, 14)
        self.assertEqual(len(safe), 14)
        self.assertTrue(all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in safe))

        tidalfast_dsp.stop_loopback()
        tidalfast_dsp.stop_loopback()


if __name__ == "__main__":
    unittest.main()
