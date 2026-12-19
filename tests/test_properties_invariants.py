"""Pruebas basadas en propiedades (Property-Based Testing con Hypothesis) e invariantes de TidalFast DJ.

Ejecutable con:
    QT_QPA_PLATFORM=offscreen python -m unittest tests.test_properties_invariants -v
"""

from __future__ import annotations

import json
import math
import os
import string
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from hypothesis import HealthCheck, given, settings, strategies as st

from cache_manager import CACHE_KEYS, clear_target, default_targets
from dj_brain import (
    DEFAULT_PRIORITY_MODELS,
    DJBrain,
    is_compatible_text_model,
)
from dj_memory import DJMemory
from i18n import TRANSLATIONS
from skin_manager import Skin, SkinManager
from tidal_engine import StreamInfo, TrackMetadata
from track_preloader import MAX_PRELOAD_BYTES, NextTrackPreloader
from user_prefs import UserPreferences
from voice_engine import build_voice_catalog, sanitize_custom_voices


# ---------------------------------------------------------------------------
# 1. Seguridad de skins (path traversal, rutas adversarias)
# ---------------------------------------------------------------------------

_ADVERSARIAL_BG = st.one_of(
    st.builds(lambda n: f"{'../' * n}secret.png", st.integers(1, 15)),
    st.builds(lambda n: f"{'..\\' * n}secret.png", st.integers(1, 15)),
    st.sampled_from([
        "../outside.png",
        "..\\outside.png",
        "sub/../../outside.png",
        "sub\\..\\..\\outside.png",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "bg\x00.png",
        "...",
        "   ",
        "a" * 400 + ".png",
        "\\\\server\\share\\bg.png",
    ]),
    st.text(min_size=0, max_size=120),
)


class SkinSecurityPropertyTests(unittest.TestCase):
    """Rutas adversarias en bg_image jamás escapan de skins_dir ni lanzan excepciones."""

    @settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(bg_image=_ADVERSARIAL_BG)
    def test_resolve_bg_image_path_never_crashes_or_escapes(self, bg_image: str) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_skin_prop_") as tmp:
            root = Path(tmp)
            skins_dir = root / "skins"
            skins_dir.mkdir(parents=True, exist_ok=True)
            # Archivo real fuera de skins_dir que un path-traversal intentaría alcanzar
            (root / "secret.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (root / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            mgr = SkinManager(skins_dir=skins_dir)
            skin = Skin(skin_id="fuzz", name="Fuzz", bg_image=bg_image)
            resolved = mgr.resolve_bg_image_path(skin)
            if resolved is not None:
                real = resolved.resolve()
                allowed_root = skins_dir.resolve()
                self.assertTrue(
                    real == allowed_root or allowed_root in real.parents,
                    f"Path traversal detectado: {real} escapó de {allowed_root} (bg={bg_image!r})",
                )


# ---------------------------------------------------------------------------
# 2. Seguridad de cache_manager (archivos protegidos intactos)
# ---------------------------------------------------------------------------

_PROTECTED_FILES = (
    ".env",
    "session.json",
    "user_prefs.json",
    "dj_memory.json",
    "dj_memory.db",
    "dj_memory.db-wal",
    "dj_memory.db-shm",
    "skins/winamp_classic.json",
)


class CacheSafetyPropertyTests(unittest.TestCase):
    """Limpiar cualquier caché jamás borra ni altera archivos protegidos."""

    @settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        cache_files=st.dictionaries(
            keys=st.sampled_from([
                "cover_cache/a.jpg",
                "cover_cache/sub/b.jpg",
                "voice_cache/v1.mp3",
                "logs/app.log",
                "track_cache.json",
            ]),
            values=st.binary(min_size=1, max_size=256),
            max_size=8,
        ),
        protected_data=st.fixed_dictionaries({
            rel: st.binary(min_size=1, max_size=128) for rel in _PROTECTED_FILES
        }),
    )
    def test_clear_all_caches_preserves_protected_files(
        self, cache_files: dict[str, bytes], protected_data: dict[str, bytes]
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_cache_prop_") as tmp:
            base = Path(tmp)
            for rel, data in {**cache_files, **protected_data}.items():
                p = base / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

            targets = default_targets(base)
            for key in CACHE_KEYS:
                clear_target(targets[key])

            for rel, expected in protected_data.items():
                p = base / rel
                self.assertTrue(p.is_file(), f"Archivo protegido eliminado: {rel}")
                self.assertEqual(p.read_bytes(), expected, f"Archivo protegido alterado: {rel}")


# ---------------------------------------------------------------------------
# 3. Preferencias, EQ y voces personalizadas
# ---------------------------------------------------------------------------

_EQ_ELEM = st.one_of(
    st.floats(min_value=-1e5, max_value=1e5, allow_nan=False, allow_infinity=False),
    st.just(float("nan")),
    st.just(float("inf")),
    st.just(float("-inf")),
    st.booleans(),
    st.none(),
    st.text(max_size=10),
)


class PrefsAndAudioPropertyTests(unittest.TestCase):
    """UserPreferences y catálogo de voces resisten cualquier JSON corrupto o valor extremo."""

    @settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(raw_text=st.text(min_size=0, max_size=200))
    def test_corrupt_json_never_crashes(self, raw_text: str) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_pref_txt_") as tmp:
            p = Path(tmp) / "user_prefs.json"
            p.write_text(raw_text, encoding="utf-8", errors="replace")
            prefs = UserPreferences(file_path=p)
            try:
                self._assert_prefs_invariants(prefs)
            finally:
                prefs.close()
                prefs.close()  # Idempotente

    @settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        eq_gains=st.one_of(st.lists(_EQ_ELEM, min_size=0, max_size=20), st.none(), st.integers(), st.text(max_size=15)),
        opacity=st.one_of(
            st.floats(min_value=-50.0, max_value=50.0, allow_nan=False, allow_infinity=False),
            st.just(float("nan")),
            st.just(float("inf")),
            st.booleans(),
            st.none(),
            st.text(max_size=10),
        ),
        close_to_tray=st.one_of(st.booleans(), st.integers(), st.text(max_size=10), st.none(), st.lists(st.integers(), max_size=3)),
        custom_voices=st.one_of(
            st.none(),
            st.integers(),
            st.lists(st.one_of(st.dictionaries(st.text(max_size=8), st.text(max_size=30), max_size=3), st.text(max_size=20), st.none()), max_size=10),
        ),
    )
    def test_prefs_normalization_invariants(self, eq_gains, opacity, close_to_tray, custom_voices) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_pref_dict_") as tmp:
            p = Path(tmp) / "user_prefs.json"
            payload = {
                "eq_gains": eq_gains,
                "bg_image_opacity": opacity,
                "close_to_tray": close_to_tray,
                "custom_voices": custom_voices,
            }
            p.write_text(json.dumps(payload, default=str), encoding="utf-8")
            prefs = UserPreferences(file_path=p)
            try:
                self._assert_prefs_invariants(prefs)
            finally:
                prefs.close()

    @settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        raw_voices=st.one_of(
            st.none(),
            st.just([]),
            st.lists(
                st.one_of(
                    st.fixed_dictionaries({"id": st.text(max_size=40), "label": st.text(max_size=40)}),
                    st.text(max_size=20),
                    st.none(),
                    st.integers(),
                ),
                max_size=15,
            ),
        )
    )
    def test_voice_catalog_always_has_valid_voice(self, raw_voices) -> None:
        sanitized = sanitize_custom_voices(raw_voices)
        self.assertIsInstance(sanitized, list)
        catalog = build_voice_catalog(sanitized)
        self.assertGreaterEqual(len(catalog), 1)
        for vid, short, desc in catalog:
            self.assertTrue(vid and short and desc)

    @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        bad_val=st.one_of(st.integers(), st.booleans(), st.none(), st.just(""), st.just("   "), st.lists(st.integers(), max_size=2)),
        extra_key=st.sampled_from(["_lock", "_closed", "file_path", "_io_lock", "_secret", "unknown_field"]),
    )
    def test_prefs_update_whitelist_never_mutates_internal_attrs(self, bad_val, extra_key: str) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_pref_wl_") as tmp:
            p = Path(tmp) / "user_prefs.json"
            prefs = UserPreferences(file_path=p)
            try:
                orig_lock = prefs._lock
                orig_closed = prefs._closed
                orig_path = prefs.file_path
                orig_skin = prefs.skin_id
                orig_voice = prefs.voice_name
                orig_dev = prefs.audio_device

                prefs.update(
                    immediate=False,
                    skin_id=bad_val,
                    voice_name=bad_val,
                    audio_device=bad_val,
                    **{extra_key: bad_val},
                )
                self.assertIs(prefs._lock, orig_lock)
                self.assertEqual(prefs._closed, orig_closed)
                self.assertEqual(prefs.file_path, orig_path)
                self.assertEqual(prefs.skin_id, orig_skin)
                self.assertEqual(prefs.voice_name, orig_voice)
                self.assertEqual(prefs.audio_device, orig_dev)
                if extra_key in ("_secret", "unknown_field"):
                    self.assertFalse(hasattr(prefs, extra_key))
            finally:
                prefs.close()

    def _assert_prefs_invariants(self, prefs: UserPreferences) -> None:
        self.assertEqual(len(prefs.eq_gains), 10)
        for g in prefs.eq_gains:
            self.assertIsInstance(g, float)
            self.assertFalse(math.isnan(g) or math.isinf(g))
            self.assertGreaterEqual(g, -12.0)
            self.assertLessEqual(g, 12.0)
        if prefs.bg_image_opacity is not None:
            self.assertIsInstance(prefs.bg_image_opacity, float)
            self.assertFalse(math.isnan(prefs.bg_image_opacity) or math.isinf(prefs.bg_image_opacity))
            self.assertGreaterEqual(prefs.bg_image_opacity, 0.0)
            self.assertLessEqual(prefs.bg_image_opacity, 1.0)
        self.assertIsInstance(prefs.close_to_tray, bool)


# ---------------------------------------------------------------------------
# 4. Filtro y fallback de modelos Gemini/Gemma
# ---------------------------------------------------------------------------

_ZERO_QUOTA_BASES = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-3.1-pro",
    "gemini-2.0-flash",
    "gemini-2-flash",
    "gemini-2.5-pro",
)
_NON_TEXT_TOKENS = (
    "-image",
    "imagen",
    "nano-banana",
    "veo",
    "lyria",
    "tts",
    "live",
    "audio",
    "embedding",
    "omni",
    "genie",
)


class GeminiFilterAndFallbackPropertyTests(unittest.TestCase):
    """Ningún modelo 0/0 o no textual pasa el filtro; secuencias de errores 429/404/500 nunca crashean."""

    @settings(max_examples=50, deadline=None)
    @given(
        prefix=st.sampled_from(["", "models/", "MODELS/"]),
        base=st.sampled_from(_ZERO_QUOTA_BASES),
        suffix=st.sampled_from(["", "-preview", "-001", "-exp", "-lite"]),
    )
    def test_zero_quota_models_always_rejected(self, prefix: str, base: str, suffix: str) -> None:
        self.assertFalse(is_compatible_text_model(f"{prefix}{base}{suffix}"))

    @settings(max_examples=50, deadline=None)
    @given(
        prefix=st.sampled_from(["", "models/"]),
        tok=st.sampled_from(_NON_TEXT_TOKENS),
        extra=st.sampled_from(["", "-preview", "-001", "-2.5"]),
    )
    def test_non_text_models_always_rejected(self, prefix: str, tok: str, extra: str) -> None:
        name = f"{prefix}gemini-3{tok}{extra}" if tok.startswith("-") else f"{prefix}gemini-3-{tok}{extra}"
        self.assertFalse(is_compatible_text_model(name))

    @settings(max_examples=40, deadline=None)
    @given(arbitrary=st.text(min_size=0, max_size=120))
    def test_arbitrary_model_strings_never_crash(self, arbitrary: str) -> None:
        res = is_compatible_text_model(arbitrary)
        self.assertIsInstance(res, bool)

    @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        error_seq=st.lists(st.sampled_from(["429 RESOURCE_EXHAUSTED", "404 NOT_FOUND", "500 INTERNAL"]), min_size=1, max_size=8)
    )
    def test_error_sequences_always_degrade_cleanly_to_offline_fallback(self, error_seq: list[str]) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_brain_prop_") as tmp, DJMemory(Path(tmp) / "dj_memory.json") as mem:
            with patch("dj_brain.genai.Client") as mock_cli_cls:
                idx = {"i": 0}

                def _fail(*_a, **_kw):
                    msg = error_seq[idx["i"] % len(error_seq)]
                    idx["i"] += 1
                    raise RuntimeError(msg)

                mock_cli = MagicMock()
                mock_cli.models.generate_content.side_effect = _fail
                mock_cli_cls.return_value = mock_cli

                brain = DJBrain(mem, api_key="test-key", primary_model="auto")
                plan, _pillar = brain.generate_block(
                    taste_sample={"artists": ["Daft Punk", "Pink Floyd"], "tracks": ["Daft Punk - Instant Crush"]},
                    mode="inicio",
                    tracks_count=4,
                )
                self.assertIsNotNone(plan)
                self.assertTrue(bool(plan.script.strip()))
                self.assertGreaterEqual(len(plan.tracks), 1)
                self.assertIn(brain.active_model, DEFAULT_PRIORITY_MODELS)


# ---------------------------------------------------------------------------
# 5. Paridad total de i18n.py (claves + placeholders)
# ---------------------------------------------------------------------------

def _extract_placeholders(template: str) -> set[str]:
    return {fname for _, fname, _, _ in string.Formatter().parse(template) if fname is not None}


class I18nParityPropertyTests(unittest.TestCase):
    """Paridad total de claves y placeholders entre 'es' y 'en'."""

    def test_exact_key_set_parity(self) -> None:
        es_keys = set(TRANSLATIONS["es"].keys())
        en_keys = set(TRANSLATIONS["en"].keys())
        self.assertEqual(es_keys, en_keys)

    @settings(max_examples=120, deadline=None)
    @given(key=st.sampled_from(sorted(TRANSLATIONS["es"].keys())))
    def test_every_key_non_empty_and_matching_placeholders(self, key: str) -> None:
        es_val = TRANSLATIONS["es"][key]
        en_val = TRANSLATIONS["en"][key]
        self.assertIsInstance(es_val, str)
        self.assertIsInstance(en_val, str)
        self.assertTrue(es_val.strip(), f"Clave vacía en es: {key}")
        self.assertTrue(en_val.strip(), f"Clave vacía en en: {key}")
        self.assertEqual(
            _extract_placeholders(es_val),
            _extract_placeholders(en_val),
            f"Placeholders desalineados en {key}",
        )


# ---------------------------------------------------------------------------
# 6. Precarga en RAM y carátulas (topes, 0 disco, _inflight limpio)
# ---------------------------------------------------------------------------

class PreloaderAndCoverCachePropertyTests(unittest.TestCase):
    """Secuencias aleatorias de precarga garantizan buffer <= tope, 0 disco y _inflight limpio."""

    @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        actions=st.lists(
            st.tuples(
                st.sampled_from(["schedule", "consume", "quality", "cancel"]),
                st.integers(min_value=1, max_value=5),
                st.integers(min_value=0, max_value=128 * 1024),
            ),
            min_size=1,
            max_size=18,
        )
    )
    def test_preloader_random_sequences_respect_cap_and_zero_disk(self, actions) -> None:
        cap = 64 * 1024
        quality = {"q": "LOSSLESS"}
        payload_size = {"n": 16 * 1024}

        def _resolver(tid: int) -> StreamInfo:
            meta = TrackMetadata(track_id=tid, title=f"T{tid}", artist="Art", album="Alb", duration=180, cover_url=None)
            return StreamInfo(
                url=f"https://example.invalid/{tid}.flac",
                is_dash_manifest=False,
                audio_quality=quality["q"],
                codec="flac",
                bit_depth=16,
                sample_rate=44100,
                metadata=meta,
            )

        with tempfile.TemporaryDirectory(prefix="tf_pre_prop_") as tmp:
            before = set(Path(tmp).rglob("*"))
            preloader = NextTrackPreloader(
                stream_resolver=_resolver,
                quality_getter=lambda: quality["q"],
                delay_seconds=0.0,
                max_bytes=cap,
            )
            try:
                with patch.object(
                    preloader,
                    "_download_prefix_ram",
                    side_effect=lambda *_a, **_kw: (b"x" * min(cap, payload_size["n"]), "audio/flac", cap * 4),
                ):
                    for act, tid, size in actions:
                        payload_size["n"] = size
                        if act == "schedule":
                            t = TrackMetadata(track_id=tid, title=f"T{tid}", artist="Art", album="Alb", duration=180, cover_url=None)
                            preloader.schedule(t)
                        elif act == "consume":
                            entry = preloader.consume(tid, quality=quality["q"])
                            if entry is not None:
                                self.assertLessEqual(len(entry.buffer), cap)
                                self.assertLessEqual(len(entry.buffer), MAX_PRELOAD_BYTES)
                        elif act == "quality":
                            quality["q"] = "HI_RES_LOSSLESS" if quality["q"] == "LOSSLESS" else "LOSSLESS"
                        elif act == "cancel":
                            preloader.cancel_and_clear()
                        st_now = preloader.get_stats()
                        self.assertLessEqual(int(st_now.get("size_bytes", 0)), cap)
                self.assertEqual(set(Path(tmp).rglob("*")), before)
            finally:
                preloader.close()

    @settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        bad_payload=st.one_of(st.none(), st.text(max_size=40), st.integers(), st.binary(max_size=40)),
        size=st.integers(min_value=16, max_value=256),
    )
    def test_cover_cache_inflight_always_cleaned_on_invalid_payload(self, bad_payload, size: int) -> None:
        from PySide6.QtWidgets import QApplication
        from ui_qt.cover_cache_qt import QtCoverArtCache

        QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(prefix="tf_cov_prop_") as tmp:
            cache = QtCoverArtCache(cache_dir=Path(tmp))
            try:
                key = ("https://example.invalid/c.jpg", size)
                cache._inflight[key] = []
                cache._on_decoded_on_ui(key[0], key[1], bad_payload)
                self.assertNotIn(key, cache._inflight)
            finally:
                cache.close()


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# FASE 4 — Stateful Machine (Ventana + Volumen), Concurrencia e Integridad
# ---------------------------------------------------------------------------

from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from PySide6.QtCore import QRect, QSize
from PySide6.QtWidgets import QApplication

from dj_memory import _decay_value
from ui.callbacks import DesktopCallbacks
from ui_qt.main_window import MIN_FULL_HEIGHT, WINDOWSHADE_HEIGHT, TidalFastQtWindow
from ui_qt.models import BlockPlaylistModel, CardListModel, SidebarPlaylistModel, TrackTableModel
from ui_qt.theme_qss import QtBackgroundRenderer, build_stylesheet, compute_centered_bg_rect


def _make_noop_cb() -> DesktopCallbacks:
    noop = lambda *a, **kw: None
    return DesktopCallbacks(
        on_start_or_vibe=noop,
        on_change_vibe=noop,
        on_prev_track=noop,
        on_play=noop,
        on_pause=noop,
        on_play_pause=noop,
        on_stop=noop,
        on_next_track=noop,
        on_like=noop,
        on_dislike=noop,
        on_toggle_mute_dj=noop,
        on_toggle_auto_dj=noop,
        on_toggle_lock_vibe=noop,
        on_test_voice=noop,
        on_speak_now=noop,
        on_mood_submit=noop,
        on_seek=noop,
        on_volume_change=noop,
        on_dj_volume_change=noop,
        on_voice_change=noop,
        on_quality_change=noop,
        on_duck_volume_change=noop,
        on_tracks_per_block_change=noop,
        on_voice_rate_change=noop,
        on_playlist_jump=noop,
        on_eq_band_change=noop,
        on_eq_preset=noop,
        on_eq_toggle=noop,
        on_load_home=noop,
        on_load_collection=noop,
        on_search=noop,
        on_open_album=noop,
        on_open_playlist=noop,
        on_open_mix=noop,
        on_open_artist=noop,
        on_play_track_from_list=noop,
        on_minimize_to_tray=noop,
        on_get_settings_snapshot=lambda: {},
        on_close=noop,
    )


class WindowAndVolumeStateMachine(RuleBasedStateMachine):
    """Máquina de estados Hypothesis para FULL <-> MINI <-> Windowshade y sliders MUS/DJ."""

    def __init__(self) -> None:
        super().__init__()
        self._app = QApplication.instance() or QApplication([])
        self._sm = SkinManager()
        self._vol_calls = 0
        self._dj_calls = 0
        cb = _make_noop_cb()
        cb.on_volume_change = self._rec_vol
        cb.on_dj_volume_change = self._rec_dj
        self.win = TidalFastQtWindow(skin_manager=self._sm, callbacks=cb, enable_tray=False)
        self.win.show()
        self._app.processEvents()

    def _rec_vol(self, _v: float) -> None:
        self._vol_calls += 1

    def _rec_dj(self, _v: float) -> None:
        self._dj_calls += 1

    @rule()
    def toggle_full_mini(self) -> None:
        self.win._toggle_full_mini(notify=False)
        self._app.processEvents()

    @rule()
    def toggle_windowshade(self) -> None:
        self.win._toggle_windowshade()
        self._app.processEvents()

    @rule(val=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False))
    def change_mus_volume(self, val: float) -> None:
        before = self._vol_calls
        self.win._on_mus_vol_changed(val)
        # Sin bucle de señales: exactamente 1 notificación al callback
        assert self._vol_calls == before + 1

    @rule(val=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False))
    def change_dj_volume(self, val: float) -> None:
        before = self._dj_calls
        self.win._on_dj_vol_changed(val)
        assert self._dj_calls == before + 1

    @rule(enabled=st.booleans())
    def toggle_close_to_tray(self, enabled: bool) -> None:
        self.win.set_close_to_tray(enabled, notify=False)
        assert self.win.close_to_tray() is enabled

    @invariant()
    def volumes_always_synchronized(self) -> None:
        assert abs(self.win.bb_mus_slider.value() - self.win.dj_console.vol_slider.value()) < 1e-3
        assert abs(self.win.bb_dj_slider.value() - self.win.dj_console.dj_vol_slider.value()) < 1e-3
        assert self.win.bb_mus_lbl.text() == self.win.dj_console.vol_label.text()
        assert self.win.bb_dj_lbl.text() == self.win.dj_console.dj_vol_label.text()
        assert self.win.settings_view.sld_dj_vol.value() == int(round(self.win.dj_volume()))

    @invariant()
    def windowshade_bg_and_geometry_invariants(self) -> None:
        if self.win._mode == "mini" and self.win._windowshade:
            rect = self.win.bg_content_rect()
            assert not rect.isValid() or rect.width() <= 0 or rect.height() <= 0
            assert self.win.bg_render_rect() is None
            assert self.win.maximumHeight() == WINDOWSHADE_HEIGHT
            assert self.win.minimumHeight() == WINDOWSHADE_HEIGHT
        elif self.win._mode == "mini":
            assert self.win.minimumHeight() == 480
            assert self.win.maximumHeight() > WINDOWSHADE_HEIGHT
        else:
            assert self.win.minimumHeight() == MIN_FULL_HEIGHT
            assert self.win.maximumHeight() > WINDOWSHADE_HEIGHT

    def teardown(self) -> None:
        self.win._force_quit = True
        self.win.close()
        self._app.processEvents()


WindowStateMachineTest = WindowAndVolumeStateMachine.TestCase
WindowStateMachineTest.settings = settings(
    max_examples=12,
    stateful_step_count=12,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


class ConcurrencyAndMathInvariantTests(unittest.TestCase):
    """Pruebas de cierre limpio sin carreras, decaimiento 45d sin NaN/Inf y geometría extrema."""

    def test_user_prefs_close_prevents_late_timer_writes(self) -> None:
        import time

        with tempfile.TemporaryDirectory(prefix="tf_prefs_race_") as tmp:
            p = Path(tmp) / "user_prefs.json"
            prefs = UserPreferences(file_path=p)
            prefs.update(volume=77.0, immediate=False)
            prefs.close()
            self.assertIsNone(prefs._save_timer)
            # Guardar marca temporal y contenido tras cierre
            closed_bytes = p.read_bytes()
            # Un update tardío tras close() NO debe re-armar ningún timer
            prefs.update(volume=11.0, immediate=False)
            self.assertIsNone(prefs._save_timer)
            time.sleep(0.42)
            self.assertEqual(p.read_bytes(), closed_bytes)

    def test_window_minimize_and_close_to_tray_vs_force_quit(self) -> None:
        app = QApplication.instance() or QApplication([])
        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=_make_noop_cb(), enable_tray=False)
        try:
            # Simular tray presente para probar close_to_tray
            fake_tray = MagicMock()
            fake_tray.isVisible.return_value = True
            win.tray_icon = fake_tray

            with patch.object(win, "showMinimized") as mock_min:
                win._on_minimize_clicked()
                mock_min.assert_called_once()

            win.set_close_to_tray(True, notify=False)
            win.close()
            self.assertFalse(win._closed)

            win.quit_application()
            self.assertTrue(win._closed)
        finally:
            win._force_quit = True
            win.close()
            app.processEvents()

    def test_shade_lcd_qss_always_opaque_hex(self) -> None:
        sm = SkinManager()
        for sk in sm.list_skins():
            qss = build_stylesheet(sk)
            self.assertIn("#ShadeLcd {", qss)
            self.assertNotIn("rgba", qss.split("#ShadeLcd {")[1].split("}")[0].lower())

    @settings(max_examples=80, deadline=None)
    @given(
        score=st.one_of(
            st.floats(allow_nan=True, allow_infinity=True),
            st.text(max_size=10),
            st.none(),
        ),
        last_ts=st.one_of(
            st.floats(allow_nan=True, allow_infinity=True),
            st.text(max_size=10),
            st.none(),
        ),
        now_ts=st.floats(min_value=-1e12, max_value=1e12, allow_nan=False, allow_infinity=False),
    )
    def test_decay_45_days_never_nan_inf_or_crash(self, score, last_ts, now_ts) -> None:
        res = _decay_value(score, last_ts, now_ts)
        self.assertIsInstance(res, float)
        self.assertFalse(math.isnan(res), f"NaN en _decay_value({score!r}, {last_ts!r}, {now_ts!r})")
        self.assertFalse(math.isinf(res), f"Inf en _decay_value({score!r}, {last_ts!r}, {now_ts!r})")

    @settings(max_examples=60, deadline=None)
    @given(
        cw=st.integers(min_value=-50, max_value=4000),
        ch=st.integers(min_value=-50, max_value=4000),
        pw=st.integers(min_value=-50, max_value=4000),
        ph=st.integers(min_value=-50, max_value=4000),
    )
    def test_bg_centered_rect_extreme_dimensions_never_crash(self, cw: int, ch: int, pw: int, ph: int) -> None:
        rect = compute_centered_bg_rect(QRect(0, 0, cw, ch), QSize(pw, ph))
        self.assertGreaterEqual(rect.width(), 0)
        self.assertGreaterEqual(rect.height(), 0)

    def test_models_reset_balance_and_bg_renderer_zero_size(self) -> None:
        QApplication.instance() or QApplication([])
        sm = SkinManager()
        skin = sm.active_skin
        # QtBackgroundRenderer con dimensiones 0 o negativas devuelve None sin crashear
        bg = QtBackgroundRenderer()
        self.assertIsNone(bg.get_pixmap(sm, 0, 0))
        self.assertIsNone(bg.get_pixmap(sm, -10, 100))

        # Balance beginResetModel / endResetModel en todos los modelos Qt
        for model, call in (
            (TrackTableModel(skin), lambda m: m.set_tracks([])),
            (CardListModel(), lambda m: m.set_items("albums", [])),
            (SidebarPlaylistModel(), lambda m: m.set_playlists([])),
            (BlockPlaylistModel(skin), lambda m: m.set_block_rows(["A - B"], 0)),
        ):
            events: list[str] = []
            model.modelAboutToBeReset.connect(lambda e=events: e.append("begin"))
            model.modelReset.connect(lambda e=events: e.append("end"))
            call(model)
            self.assertEqual(events, ["begin", "end"])

    @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        junk_items=st.lists(
            st.one_of(
                st.none(),
                st.booleans(),
                st.integers(),
                st.text(max_size=12),
                st.dictionaries(st.text(max_size=8), st.one_of(st.none(), st.booleans(), st.text(max_size=8)), max_size=4),
            ),
            min_size=1,
            max_size=6,
        ),
        bad_scalar=st.one_of(st.none(), st.booleans(), st.text(max_size=8), st.lists(st.integers(), max_size=2)),
    )
    def test_dj_memory_load_sanitizes_arbitrary_corrupt_inner_elements(self, junk_items, bad_scalar) -> None:
        import time

        with tempfile.TemporaryDirectory(prefix="tf_mem_prop_") as tmp:
            p = Path(tmp) / "dj_memory.json"
            now = time.time()
            payload = {
                "xp": bad_scalar,
                "played": [{"id": "1", "title": "Valid", "artist": "Artist", "ts": now}, *junk_items],
                "skipped": [{"id": "2", "title": "Skip", "artist": "Artist2", "ts": now}, *junk_items],
                "recent_pillars": ["rotacion_y_afines", *junk_items],
                "artist_scores": {
                    "artist": {"name": "Artist", "score": 4.0, "ts": now},
                    "corrupt": bad_scalar,
                },
                "slot_pillars": {
                    "noche": {"rotacion_y_afines": {"score": 1.5, "ts": now}, "bad": bad_scalar},
                },
            }
            p.write_text(json.dumps(payload, default=str), encoding="utf-8")
            with DJMemory(path=p) as mem:
                self.assertEqual(mem.xp, 0)
                self.assertIn("1", mem.get_excluded_track_ids())
                self.assertIn("2", mem.get_excluded_track_ids())
                self.assertIn("rotacion_y_afines", mem.get_recent_pillars(count=10))
                stats = mem.get_stats()
                self.assertIsInstance(stats, dict)
