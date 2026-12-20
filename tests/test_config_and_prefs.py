from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import main_qt as app_main
import user_prefs


class ConfigAndPrefsTests(unittest.TestCase):
    def test_atomic_write_concurrent_no_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "concurrent.json"

            def worker(idx: int) -> None:
                payload = json.dumps({"worker": idx, "items": list(range(40))})
                config.atomic_write_text(target, payload)

            with ThreadPoolExecutor(max_workers=10) as pool:
                futs = [pool.submit(worker, i) for i in range(40)]
                for f in futs:
                    f.result()

            parsed = json.loads(target.read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)
            self.assertIn("worker", parsed)

    def test_save_env_setting_sanitizes_newlines_and_invalid_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            old_env = config.ENV_FILE
            old_val = os.environ.get("TEST_TIDALFAST_ENV_KEY")
            try:
                config.ENV_FILE = env_path
                config.save_env_setting("TEST_TIDALFAST_ENV_KEY", "abc\r\nINJECT=1")
                config.save_env_setting("BAD KEY=1", "ignored")
                content = env_path.read_text(encoding="utf-8")
                self.assertIn("TEST_TIDALFAST_ENV_KEY=abcINJECT=1\n", content)
                self.assertNotIn("BAD KEY", content)
                self.assertNotIn("\r", content)
            finally:
                config.ENV_FILE = old_env
                if old_val is None:
                    os.environ.pop("TEST_TIDALFAST_ENV_KEY", None)
                else:
                    os.environ["TEST_TIDALFAST_ENV_KEY"] = old_val

    def test_configure_logging_creates_rotating_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            root_logger = logging.getLogger()
            old_handlers = list(root_logger.handlers)
            old_level = root_logger.level
            try:
                log_file = app_main.configure_logging(log_dir=log_dir)
                logging.getLogger("tidalfast.test").info("mensaje de prueba rotativo")
                for h in root_logger.handlers:
                    h.flush()
                self.assertTrue(log_file.is_file())
                text = log_file.read_text(encoding="utf-8")
                self.assertIn("mensaje de prueba rotativo", text)
            finally:
                for h in list(root_logger.handlers):
                    root_logger.removeHandler(h)
                    try:
                        h.close()
                    except Exception:
                        pass
                root_logger.setLevel(old_level)
                for h in old_handlers:
                    root_logger.addHandler(h)

    def test_user_prefs_duck_range_concurrency_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            prefs.update(immediate=True, duck_volume=5.0)
            self.assertEqual(prefs.duck_volume, 5.0)
            prefs.update(immediate=True, duck_volume=60.0)
            self.assertEqual(prefs.duck_volume, 60.0)
            prefs.update(immediate=True, duck_volume=1.0)
            self.assertEqual(prefs.duck_volume, 5.0)
            prefs.update(immediate=True, duck_volume=99.0)
            self.assertEqual(prefs.duck_volume, 60.0)

            def updater(idx: int) -> None:
                prefs.update(immediate=False, music_volume=float(idx % 100))
                if idx % 3 == 0:
                    prefs.save_now()

            with ThreadPoolExecutor(max_workers=8) as pool:
                for f in [pool.submit(updater, i) for i in range(36)]:
                    f.result()
            prefs.save_now()

            reloaded = user_prefs.UserPreferences(file_path=pfile)
            self.assertEqual(reloaded.duck_volume, 60.0)
            self.assertGreaterEqual(reloaded.music_volume, 0.0)
            self.assertLessEqual(reloaded.music_volume, 100.0)

    def test_user_prefs_invalid_quality_and_voice_rate_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs_bad.json"
            pfile.write_text(
                json.dumps({"audio_quality": "INVALIDO", "voice_rate": "rapido"}),
                encoding="utf-8",
            )
            prefs = user_prefs.UserPreferences(file_path=pfile)
            self.assertIn(prefs.audio_quality, user_prefs.VALID_AUDIO_QUALITIES)
            self.assertEqual(prefs.voice_rate, "+4%")

            # En update(), valores inválidos se ignoran y los válidos se aplican
            prefs.update(immediate=True, audio_quality="ULTRA_FAKE", voice_rate="+95%")
            self.assertIn(prefs.audio_quality, user_prefs.VALID_AUDIO_QUALITIES)
            self.assertEqual(prefs.voice_rate, "+4%")

            prefs.update(immediate=True, audio_quality="lossless", voice_rate="+10%")
            self.assertEqual(prefs.audio_quality, "LOSSLESS")
            self.assertEqual(prefs.voice_rate, "+10%")

    def test_gemini_model_normalization_on_load_config_and_save(self) -> None:
        old_val = os.environ.get("GEMINI_MODEL")
        old_env = config.ENV_FILE
        try:
            for raw in ("", "   ", "auto", " AUTO ", "Auto (recommended)", "Auto (recomendado)"):
                os.environ["GEMINI_MODEL"] = raw
                self.assertEqual(config.load_config().gemini_model, "auto")
                self.assertEqual(config.normalize_gemini_model(raw), "auto")

            os.environ["GEMINI_MODEL"] = "  gemini-2.5-pro  "
            self.assertEqual(config.load_config().gemini_model, "gemini-2.5-pro")

            with tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                config.ENV_FILE = env_path
                config.save_env_setting("GEMINI_MODEL", "Auto (recommended)")
                self.assertEqual(os.environ["GEMINI_MODEL"], "auto")
                self.assertIn("GEMINI_MODEL=auto\n", env_path.read_text(encoding="utf-8"))
        finally:
            config.ENV_FILE = old_env
            if old_val is None:
                os.environ.pop("GEMINI_MODEL", None)
            else:
                os.environ["GEMINI_MODEL"] = old_val

    def test_user_prefs_update_whitelist_and_type_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            try:
                orig_lock = prefs._lock
                orig_closed = prefs._closed
                orig_file_path = prefs.file_path
                orig_skin_id = prefs.skin_id
                orig_voice_name = prefs.voice_name
                orig_audio_device = prefs.audio_device

                prefs.update(
                    immediate=True,
                    _lock="hack",
                    _closed=True,
                    file_path=Path(tmp) / "other.json",
                    _secret=123,
                    unknown_key="x",
                    skin_id=123,
                    voice_name="",
                    audio_device=False,
                )

                self.assertIs(prefs._lock, orig_lock)
                self.assertEqual(prefs._closed, orig_closed)
                self.assertEqual(prefs.file_path, orig_file_path)
                self.assertFalse(hasattr(prefs, "_secret"))
                self.assertFalse(hasattr(prefs, "unknown_key"))
                self.assertEqual(prefs.skin_id, orig_skin_id)
                self.assertEqual(prefs.voice_name, orig_voice_name)
                self.assertEqual(prefs.audio_device, orig_audio_device)

                prefs.update(
                    immediate=True,
                    skin_id=" cyber_amber ",
                    voice_name=" es-AR-ElenaNeural ",
                    audio_device=" wasapi/out ",
                )
                self.assertEqual(prefs.skin_id, "cyber_amber")
                self.assertEqual(prefs.voice_name, "es-AR-ElenaNeural")
                self.assertEqual(prefs.audio_device, "wasapi/out")
            finally:
                prefs.close()

    def test_user_prefs_sync_likes_to_tidal_default_false_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertFalse(prefs.sync_likes_to_tidal)
                prefs.update(immediate=True, sync_likes_to_tidal="not_a_bool")
                self.assertFalse(prefs.sync_likes_to_tidal)
                prefs.update(immediate=True, sync_likes_to_tidal=True)
                self.assertTrue(prefs.sync_likes_to_tidal)
            finally:
                prefs.close()

            reloaded = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertTrue(reloaded.sync_likes_to_tidal)
            finally:
                reloaded.close()

    def test_user_prefs_persona_and_speech_frequency_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertEqual(prefs.dj_persona, "warm_fm")
                self.assertEqual(prefs.dj_speech_frequency, "per_block")
                prefs.update(immediate=True, dj_persona="invalid_persona", dj_speech_frequency="never_ever")
                self.assertEqual(prefs.dj_persona, "warm_fm")
                self.assertEqual(prefs.dj_speech_frequency, "per_block")

                prefs.update(immediate=True, dj_persona="music_nerd", dj_speech_frequency="every_2_tracks")
                self.assertEqual(prefs.dj_persona, "music_nerd")
                self.assertEqual(prefs.dj_speech_frequency, "every_2_tracks")
            finally:
                prefs.close()

            reloaded = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertEqual(reloaded.dj_persona, "music_nerd")
                self.assertEqual(reloaded.dj_speech_frequency, "every_2_tracks")
            finally:
                reloaded.close()

    def test_user_prefs_replaygain_transition_fade_and_device_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs_phase2.json"
            # Archivo legacy sin campos de Fase 2 -> carga con defaults seguros
            pfile.write_text(json.dumps({"audio_device": "auto", "eq_enabled": True}), encoding="utf-8")
            prefs = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertEqual(prefs.replaygain_mode, "off")
                self.assertEqual(prefs.transition_fade_ms, 0)
                self.assertEqual(prefs.device_profiles, {})

                # Valores inválidos se ignoran
                prefs.update(
                    immediate=True,
                    replaygain_mode="loudness_max",
                    transition_fade_ms=333,
                )
                self.assertEqual(prefs.replaygain_mode, "off")
                self.assertEqual(prefs.transition_fade_ms, 0)
                prefs.update(immediate=True, transition_fade_ms=True)
                self.assertEqual(prefs.transition_fade_ms, 0)

                # Valores válidos persisten y device_profiles guarda/clampa correctamente
                prefs.update(immediate=True, replaygain_mode="ALBUM", transition_fade_ms=500)
                self.assertEqual(prefs.replaygain_mode, "album")
                self.assertEqual(prefs.transition_fade_ms, 500)

                prefs.save_device_profile(
                    "wasapi/{dac-1}",
                    eq_enabled=False,
                    eq_gains=[20.0, -20.0, 1.5, 0, 0, 0, 0, 0, 0, 0],
                    wasapi_exclusive=True,
                    replaygain_mode="track",
                    immediate=True,
                )
                prof = prefs.get_device_profile("wasapi/{dac-1}")
                self.assertIsNotNone(prof)
                assert prof is not None
                self.assertFalse(prof["eq_enabled"])
                self.assertTrue(prof["wasapi_exclusive"])
                self.assertEqual(prof["replaygain_mode"], "track")
                self.assertEqual(prof["eq_gains"][0], 12.0)
                self.assertEqual(prof["eq_gains"][1], -12.0)
                self.assertIsNone(prefs.get_device_profile("wasapi/{missing}"))
            finally:
                prefs.close()

            reloaded = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertEqual(reloaded.replaygain_mode, "album")
                self.assertEqual(reloaded.transition_fade_ms, 500)
                prof2 = reloaded.get_device_profile("wasapi/{dac-1}")
                self.assertIsNotNone(prof2)
                assert prof2 is not None
                self.assertTrue(prof2["wasapi_exclusive"])
                self.assertEqual(prof2["replaygain_mode"], "track")
            finally:
                reloaded.close()

            # Resiliencia ante JSON malformado en device_profiles
            bad_file = Path(tmp) / "prefs_corrupt_profiles.json"
            bad_file.write_text(
                json.dumps(
                    {
                        "replaygain_mode": 123,
                        "transition_fade_ms": 9999,
                        "device_profiles": {
                            "   ": {"eq_enabled": True},
                            "bad_entry": "not-a-dict",
                            "partial_ok": {
                                "eq_enabled": "yes",
                                "eq_gains": [True, 1, 2, 3, 4, 5, 6, 7, 8, 9],
                                "wasapi_exclusive": True,
                                "replaygain_mode": "invalid",
                            },
                            "good_entry": {
                                "eq_enabled": True,
                                "eq_gains": [0.0] * 10,
                                "wasapi_exclusive": False,
                                "replaygain_mode": "track",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            bad_prefs = user_prefs.UserPreferences(file_path=bad_file)
            try:
                self.assertEqual(bad_prefs.replaygain_mode, "off")
                self.assertEqual(bad_prefs.transition_fade_ms, 0)
                self.assertEqual(sorted(bad_prefs.device_profiles.keys()), ["good_entry", "partial_ok"])
                self.assertEqual(bad_prefs.get_device_profile("partial_ok"), {"wasapi_exclusive": True})
            finally:
                bad_prefs.close()

            # device_profiles no-dict (ej. lista) no debe romper la carga
            list_file = Path(tmp) / "prefs_list_profiles.json"
            list_file.write_text(json.dumps({"device_profiles": [1, 2, 3]}), encoding="utf-8")
            list_prefs = user_prefs.UserPreferences(file_path=list_file)
            try:
                self.assertEqual(list_prefs.device_profiles, {})
            finally:
                list_prefs.close()

    def test_user_prefs_visualizer_defaults_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs_vis.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertTrue(prefs.visualizer_live_fft)
                self.assertFalse(prefs.visualizer_gpu_shader)

                # Valores no booleanos se ignoran
                prefs.update(immediate=True, visualizer_live_fft="no", visualizer_gpu_shader=1)
                self.assertTrue(prefs.visualizer_live_fft)
                self.assertFalse(prefs.visualizer_gpu_shader)

                # Valores válidos persisten
                prefs.update(immediate=True, visualizer_live_fft=False, visualizer_gpu_shader=True)
                self.assertFalse(prefs.visualizer_live_fft)
                self.assertTrue(prefs.visualizer_gpu_shader)
            finally:
                prefs.close()

            reloaded = user_prefs.UserPreferences(file_path=pfile)
            try:
                self.assertFalse(reloaded.visualizer_live_fft)
                self.assertTrue(reloaded.visualizer_gpu_shader)
            finally:
                reloaded.close()


if __name__ == "__main__":
    unittest.main()
