"""Tests de estabilidad e integración headless para release v1.0.0."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtWidgets import QApplication

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False

from skin_manager import SkinManager
from tests.test_qt_ui import _make_noop_callbacks
from voice_engine import VoiceEngine


class VoiceStabilityTests(unittest.TestCase):
    def test_voice_engine_cancel_during_synthesize_skips_playback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_voice_") as tmp:
            mock_audio = MagicMock()
            ve = VoiceEngine(mock_audio, cache_dir=Path(tmp))

            def _fake_synthesize(*_args: object, **_kwargs: object) -> Path:
                ve.stop_speaking()
                return Path(tmp) / "x.mp3"

            ve.synthesize = _fake_synthesize  # type: ignore[method-assign]
            self.assertIsNone(ve.speak_text("hola mundo"))
            mock_audio.duck_and_speak.assert_not_called()

    def test_voice_engine_synthesize_uses_sha256_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_voice_cache_") as tmp:
            mock_audio = MagicMock()
            ve = VoiceEngine(mock_audio, cache_dir=Path(tmp))

            fake_comm = MagicMock()
            fake_comm.stream_sync.return_value = [{"type": "audio", "data": b"ID3" + b"\x00" * 512}]

            with patch("voice_engine.edge_tts.Communicate", return_value=fake_comm) as mock_comm:
                p1 = ve.synthesize("Hola TidalFast")
                p2 = ve.synthesize("Hola TidalFast")
                self.assertEqual(p1, p2)
                self.assertTrue(p1.is_file())
                mock_comm.assert_called_once()


@unittest.skipIf(not HAS_PYSIDE6, "PySide6 no está instalado en el entorno")
class QtV1StabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_qt_cover_cache_close_clears_state_and_rejects_requests(self) -> None:
        from ui_qt.cover_cache_qt import QtCoverArtCache

        with tempfile.TemporaryDirectory(prefix="tf_cover_") as tmp:
            cache = QtCoverArtCache(cache_dir=Path(tmp))
            cache.close()
            self.assertIsNone(cache.request("https://example.com/a.jpg", 64))
            self.assertEqual(dict(cache._pixmaps), {})
            self.assertEqual(cache._inflight, {})

    def test_qt_bridge_signals_and_console_widgets_headless(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        win = TidalFastQtWindow(
            skin_manager=SkinManager(),
            callbacks=_make_noop_callbacks(),
            enable_tray=False,
        )
        try:
            win.set_dj_state("playing", "En vivo")
            win.set_track_info("Daft Punk", "Around the World", "FLAC", "HOUSE")
            win.set_block_playlist(["Daft Punk — Around the World (07:09)"], 0, "HOUSE")
            win.set_stats({"level": 2, "xp": 120, "xp_next": 250, "progress": 0.48, "played_count": 5})
            win.set_playback_state(
                position=10.0,
                duration=180.0,
                is_playing=True,
                is_paused=False,
                volume=85.0,
                dj_volume=90.0,
            )
            self._app.processEvents()
            self.assertEqual(win.dj_console.lbl_lvl.text(), "LVL 2")
            self.assertIn("AROUND THE WORLD", win.dj_console.marquee_label.text())
        finally:
            win.close()

    def test_qt_app_init_and_idempotent_close(self) -> None:
        import main_qt

        mock_prefs = MagicMock()
        mock_prefs.audio_quality = "HI_RES_LOSSLESS"
        mock_prefs.auto_dj = False
        mock_prefs.music_volume = 100.0
        mock_prefs.dj_volume = 100.0
        mock_prefs.audio_device = "auto"
        mock_prefs.wasapi_exclusive = False
        mock_prefs.eq_gains = [0.0] * 10
        mock_prefs.eq_enabled = True
        mock_prefs.voice_name = "pt-BR-FranciscaNeural"
        mock_prefs.voice_rate = "+4%"
        mock_prefs.duck_volume = 20.0
        mock_prefs.dj_muted = False
        mock_prefs.skin_id = "spotifast_dark"
        mock_prefs.custom_bg_image = ""
        mock_prefs.reload_on_quality_change = True
        mock_prefs.window_mode = "full"
        mock_prefs.tracks_per_block = 5

        mock_audio = MagicMock()
        mock_audio.audio_device = "auto"
        mock_audio.wasapi_exclusive = False
        mock_audio.get_status.return_value = {
            "position": 0.0,
            "duration": 0.0,
            "idle": True,
            "paused": False,
            "base_volume": 100.0,
            "voice_volume": 100.0,
        }

        mock_memory = MagicMock()
        mock_memory.get_stats.return_value = {"level": 1, "xp": 0}

        with (
            patch("main_qt.UserPreferences", return_value=mock_prefs),
            patch("main_qt.AudioEngine", return_value=mock_audio),
            patch("main_qt.DJMemory", return_value=mock_memory),
            patch("main_qt.VoiceEngine", return_value=MagicMock(voice_name="pt-BR-FranciscaNeural")),
            patch("main_qt.TidalEngine", side_effect=RuntimeError("offline test")),
            patch("ui_qt.main_window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False),
        ):
            ctrl = main_qt.TidalFastQtApp(self._app)
            self._app.processEvents()
            ctrl._handle_close()
            ctrl._handle_close()
            mock_audio.close.assert_called_once()
            mock_prefs.close.assert_called_once()
            ctrl.ui.close()


class ReleaseV100StabilityTests(unittest.TestCase):
    def test_user_prefs_ignores_bool_and_invalid_values_and_closes_cleanly(self) -> None:
        from user_prefs import UserPreferences

        with tempfile.TemporaryDirectory(prefix="tf_prefs_v1_") as tmp:
            prefs_file = Path(tmp) / "prefs.json"
            prefs = UserPreferences(file_path=prefs_file)
            prefs.update(music_volume=75.0, tracks_per_block=6, immediate=True)
            prefs.update(music_volume=True, tracks_per_block="abc", duck_volume=False, immediate=False)
            self.assertEqual(prefs.music_volume, 75.0)
            self.assertEqual(prefs.tracks_per_block, 6)
            self.assertEqual(prefs.duck_volume, 20.0)
            prefs.close()
            self.assertIsNone(prefs._save_timer)
            self.assertTrue(prefs_file.is_file())

    @unittest.skipIf(not HAS_PYSIDE6, "PySide6 no está instalado en el entorno")
    def test_qt_models_widgets_cover_and_settings_resilience(self) -> None:
        from types import SimpleNamespace
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QWidget

        from ui_qt.cover_cache_qt import QtCoverArtCache
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.models import TrackTableModel
        from ui_qt.settings_view_qt import _blocked_signals
        from ui_qt.widgets_qt import GraphicEqWidget, make_search_icon, make_speaker_icon

        app = QApplication.instance() or QApplication([])
        skin = SkinManager().active_skin

        # 1. TrackTableModel con audio_quality=None
        model = TrackTableModel(skin)
        fake_track = SimpleNamespace(
            title="Song",
            artist="Artist",
            audio_quality=None,
            duration_formatted="03:30",
        )
        model.set_tracks([fake_track])  # type: ignore[list-item]
        self.assertEqual(model.columnCount(), 5)
        for col in range(5):
            idx = model.index(0, col)
            self.assertIsNotNone(model.data(idx, Qt.ItemDataRole.DisplayRole))

        # 2. _EqCanvasWidget padding y QIcon helpers
        eq = GraphicEqWidget(skin, gains=[1.0, 2.0], enabled=True)
        self.assertEqual(len(eq.canvas._gains), 10)
        self.assertFalse(make_search_icon("#ffffff").isNull())
        self.assertFalse(make_speaker_icon("#ffffff", exclusive=True).isNull())

        # 3. QtCoverArtCache._on_decoded_on_ui limpia _inflight
        with tempfile.TemporaryDirectory(prefix="tf_cov_v1_") as tmp:
            cache = QtCoverArtCache(cache_dir=Path(tmp))
            cache._inflight[("https://x/1.jpg", 64)] = []
            cache._on_decoded_on_ui("https://x/1.jpg", 64, "not-an-image")
            self.assertNotIn(("https://x/1.jpg", 64), cache._inflight)
            cache.close()

        # 4. _blocked_signals restaura estado ante excepción y SettingsView tolera snapshot roto
        w = QWidget()
        with self.assertRaises(RuntimeError):
            with _blocked_signals(w):
                self.assertTrue(w.signalsBlocked())
                raise RuntimeError("boom")
        self.assertFalse(w.signalsBlocked())

        cb = _make_noop_callbacks()
        refresh_calls: list[bool] = []
        cb.on_refresh_home = lambda: refresh_calls.append(True)  # type: ignore[misc]
        cb.on_get_settings_snapshot = lambda: {"stats": {"top_artists": ["bad_entry"]}}  # type: ignore[misc]
        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            from PySide6.QtWidgets import QPushButton

            win.set_home_sections([])
            app.processEvents()
            refresh_btn = next(
                (b for b in win.home_container.findChildren(QPushButton) if "Actualizar" in b.text()),
                None,
            )
            self.assertIsNotNone(refresh_btn)
            refresh_btn.click()  # type: ignore[union-attr]
            self.assertEqual(refresh_calls, [True])
            win.settings_view.refresh_from_snapshot()
            app.processEvents()
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
