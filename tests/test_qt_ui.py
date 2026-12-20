from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtWidgets import QApplication, QComboBox, QGraphicsProxyWidget, QGraphicsView, QLabel, QLineEdit

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False

from PIL import Image

import cache_manager
import dj_brain
import dj_memory
import i18n
from skin_manager import SkinManager
from tidal_engine import AlbumSummary, HomeSection, PlaylistSummary, TrackMetadata
from ui.callbacks import DesktopCallbacks
from user_prefs import UserPreferences
from voice_engine import AVAILABLE_VOICES, build_voice_catalog, is_valid_voice_id


def _make_noop_callbacks() -> DesktopCallbacks:
    return DesktopCallbacks(
        on_start_or_vibe=lambda: None,
        on_change_vibe=lambda: None,
        on_prev_track=lambda: None,
        on_play=lambda: None,
        on_pause=lambda: None,
        on_play_pause=lambda: None,
        on_stop=lambda: None,
        on_next_track=lambda: None,
        on_like=lambda: None,
        on_dislike=lambda: None,
        on_toggle_mute_dj=lambda: None,
        on_toggle_auto_dj=lambda: None,
        on_toggle_lock_vibe=lambda: None,
        on_test_voice=lambda: None,
        on_speak_now=lambda: None,
        on_mood_submit=lambda _s: None,
        on_seek=lambda _f: None,
        on_volume_change=lambda _f: None,
        on_dj_volume_change=lambda _f: None,
        on_voice_change=lambda _s: None,
        on_quality_change=lambda _s, _b: None,
        on_duck_volume_change=lambda _f: None,
        on_tracks_per_block_change=lambda _i: None,
        on_voice_rate_change=lambda _s: None,
        on_playlist_jump=lambda _i: None,
        on_eq_band_change=lambda _i, _f: None,
        on_eq_preset=lambda _t: None,
        on_eq_toggle=lambda _b: None,
        on_load_home=lambda: None,
        on_load_collection=lambda _s: None,
        on_search=lambda _s: None,
        on_open_album=lambda _a: None,
        on_open_playlist=lambda _p: None,
        on_open_mix=lambda _m: None,
        on_open_artist=lambda _ar: None,
        on_play_track_from_list=lambda _t, _l, _s: None,
        on_minimize_to_tray=lambda: None,
        on_get_settings_snapshot=lambda: {},
        on_close=lambda: None,
    )


def _wait_until(app: QApplication, predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


@unittest.skipIf(not HAS_PYSIDE6, "PySide6 no está instalado en el entorno")
class QtUIV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_qss_generation_for_all_four_skins_and_no_graphics_view(self) -> None:
        from ui_qt.main_window import MIN_FULL_HEIGHT, MIN_FULL_WIDTH, TidalFastQtWindow
        from ui_qt.theme_qss import build_stylesheet

        sm = SkinManager()
        skin_ids = [s.skin_id for s in sm.list_skins()]
        for required in ("winamp_classic", "spotifast_dark", "cyber_amber", "black_magenta"):
            self.assertIn(required, skin_ids)

        for skin in sm.list_skins():
            qss = build_stylesheet(skin)
            self.assertIn(skin.window_bg, qss)
            self.assertIn(skin.accent_color, qss)
            self.assertIn("#BottomBar", qss)

        win = TidalFastQtWindow(skin_manager=sm, callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            self.assertEqual(win.minimumWidth(), MIN_FULL_WIDTH)
            self.assertEqual(win.minimumHeight(), MIN_FULL_HEIGHT)
            self.assertEqual(win.findChildren(QGraphicsView), [])
            self.assertEqual(win.findChildren(QGraphicsProxyWidget), [])

            # Limpieza de barra superior e inferior en modo FULL
            self.assertFalse(hasattr(win, "voice_menu_btn"))
            self.assertFalse(hasattr(win, "skin_menu_btn"))
            self.assertFalse(hasattr(win, "bb_quality_btn"))
            self.assertFalse(hasattr(win, "bb_btn_eq"))
            self.assertFalse(hasattr(win, "bb_btn_cfg"))
            self.assertTrue(hasattr(win, "bb_quality"))
            self.assertTrue(hasattr(win, "bb_out_btn"))

            for sid in ("winamp_classic", "spotifast_dark", "cyber_amber", "black_magenta"):
                skin_obj = sm.select_skin(sid)
                win.apply_skin(skin_obj)
                self.assertEqual(win.settings_view._skin.skin_id, sid)
                self.assertEqual(win.dj_console._skin.skin_id, sid)
        finally:
            win.close()

    def test_sidebar_five_aligned_nav_buttons(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.widgets_qt import NAV_BUTTON_HEIGHT, NAV_ICON_SIZE, NavButton

        sm = SkinManager()
        win = TidalFastQtWindow(skin_manager=sm, callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            win.show()
            self._app.processEvents()

            expected = [
                ("home", "Inicio"),
                ("explore", "Explorar"),
                ("ai_dj", "AI DJ"),
                ("collection", "Colección"),
                ("settings", "Configuración"),
            ]
            self.assertEqual(list(win.nav_buttons.keys()), [k for k, _ in expected])

            icon_xs: set[int] = set()
            icon_ws: set[int] = set()
            text_xs: set[int] = set()
            heights: set[int] = set()
            for nid, label in expected:
                btn = win.nav_buttons[nid]
                self.assertIsInstance(btn, NavButton)
                self.assertEqual(btn.text(), label)
                heights.add(btn.height())
                ir = btn.icon_rect()
                icon_xs.add(ir.x())
                icon_ws.add(ir.width())
                text_xs.add(btn.text_x())

            self.assertEqual(heights, {NAV_BUTTON_HEIGHT})
            self.assertEqual(icon_ws, {NAV_ICON_SIZE})
            self.assertEqual(len(icon_xs), 1)
            self.assertEqual(len(text_xs), 1)

            win._on_nav_click("settings")
            self.assertTrue(win.nav_buttons["settings"].is_active())
            self.assertFalse(win.nav_buttons["home"].is_active())
        finally:
            win.close()

    def test_settings_view_five_sections_no_spurious_callbacks_and_mini_redirect(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.settings_view_qt import SETTINGS_SECTIONS

        fired: list[str] = []
        cb = _make_noop_callbacks()
        cb.on_dj_volume_change = lambda _v: fired.append("dj_vol")
        cb.on_duck_volume_change = lambda _v: fired.append("duck")
        cb.on_tracks_per_block_change = lambda _n: fired.append("blocks")
        cb.on_voice_change = lambda _s: fired.append("voice")
        cb.on_voice_rate_change = lambda _s: fired.append("rate")
        cb.on_quality_change = lambda _q, _r: fired.append("quality")
        cb.on_wasapi_exclusive_toggle = lambda _b: fired.append("wasapi")
        cb.on_audio_device_change = lambda _d: fired.append("device")
        cb.on_bg_opacity_change = lambda _o: fired.append("bg_opacity")
        cb.on_get_settings_snapshot = lambda: {
            "stats": {"level": 3, "xp": 240},
            "connection_status": "OK",
            "tidal_account": "Conectado · Tester",
            "gemini_api_key": "secret_key_123",
            "gemini_model": "gemini-3.5-flash-lite",
            "voice_name": "es-AR-ElenaNeural",
            "voice_rate": "+4%",
            "duck_volume": 25,
            "tracks_per_block": 6,
            "audio_quality": "HI_RES_LOSSLESS",
            "audio_device": "auto",
            "wasapi_exclusive": False,
        }

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.show()
            # Abrir Configuración y recorrer los 5 sub-apartados sin disparar callbacks
            win._open_cfg_window()
            self._app.processEvents()
            self.assertEqual(win._active_nav, "settings")
            self.assertEqual(win.stack.currentWidget(), win.settings_view)
            self.assertEqual(len(win.settings_view.section_buttons), len(SETTINGS_SECTIONS))

            for sid, _lbl in SETTINGS_SECTIONS:
                win.settings_view.select_section(sid, refresh=(sid != "cache"))
                self._app.processEvents()
                self.assertEqual(win.settings_view.active_section(), sid)
            self.assertEqual(fired, [])

            # Toggle de visibilidad de API key
            sv = win.settings_view
            self.assertEqual(sv.txt_gemini_key.echoMode(), QLineEdit.EchoMode.Password)
            sv.btn_toggle_key.click()
            self.assertEqual(sv.txt_gemini_key.echoMode(), QLineEdit.EchoMode.Normal)
            sv.btn_toggle_key.click()
            self.assertEqual(sv.txt_gemini_key.echoMode(), QLineEdit.EchoMode.Password)

            # Desde MINI, disparar CFG o EQ vuelve a FULL y abre el sub-apartado correcto
            win._toggle_full_mini(notify=False)
            self.assertEqual(win._mode, "mini")
            win.dj_console.eq_toggled_view.emit()
            self._app.processEvents()
            self.assertEqual(win._mode, "full")
            self.assertEqual(win._active_nav, "settings")
            self.assertEqual(win.settings_view.active_section(), "audio")

            win._toggle_full_mini(notify=False)
            self.assertEqual(win._mode, "mini")
            win.dj_console.cfg_requested.emit()
            self._app.processEvents()
            self.assertEqual(win._mode, "full")
            self.assertEqual(win._active_nav, "settings")
            self.assertEqual(win.settings_view.active_section(), "account")

            # Sincronización EQ entre consola y Configuración
            win.settings_view.eq_widget._apply_preset("BASS")
            self.assertEqual(win.dj_console.eq_widget.gains(), win.settings_view.eq_widget.gains())
            win.dj_console.eq_widget._apply_preset("ROCK")
            self.assertEqual(win.settings_view.eq_widget.gains(), win.dj_console.eq_widget.gains())
        finally:
            win.close()

    def test_mini_both_volume_sliders_no_overlap_and_bidirectional_sync(self) -> None:
        from ui_qt.main_window import MINI_HEIGHT, MINI_WIDTH, TidalFastQtWindow, WINDOWSHADE_HEIGHT

        mus_vals: list[float] = []
        dj_vals: list[float] = []
        cb = _make_noop_callbacks()
        cb.on_volume_change = lambda v: mus_vals.append(v)
        cb.on_dj_volume_change = lambda v: dj_vals.append(v)

        sm = SkinManager()
        win = TidalFastQtWindow(skin_manager=sm, callbacks=cb, enable_tray=False)
        try:
            win.show()
            win._toggle_full_mini(notify=False)
            self._app.processEvents()

            self.assertEqual(win._mode, "mini")
            self.assertEqual(win.size().width(), MINI_WIDTH)
            self.assertEqual(win.size().height(), MINI_HEIGHT)

            dc = win.dj_console
            self.assertTrue(dc.vol_block.isVisible())
            self.assertTrue(dc.vol_slider.isVisible())
            self.assertTrue(dc.dj_vol_slider.isVisible())

            r_mus_lbl = dc.vol_label.geometry()
            r_mus_sl = dc.vol_slider.geometry()
            r_dj_lbl = dc.dj_vol_label.geometry()
            r_dj_sl = dc.dj_vol_slider.geometry()

            # Ningún solapamiento entre etiquetas ni sliders, y sliders con ancho holgado
            self.assertFalse(r_mus_lbl.intersects(r_mus_sl))
            self.assertFalse(r_dj_lbl.intersects(r_dj_sl))
            self.assertFalse(r_mus_sl.intersects(r_dj_sl))
            self.assertGreaterEqual(r_mus_sl.width(), 140)
            self.assertGreaterEqual(r_dj_sl.width(), 140)
            self.assertEqual(dc.vol_label.width(), dc.dj_vol_label.width())

            # Sincronización bidireccional FULL <-> MINI
            dc.vol_slider.value_changed.emit(64.0)
            dc.dj_vol_slider.value_changed.emit(38.0)
            self.assertAlmostEqual(win.bb_mus_slider.value(), 64.0)
            self.assertAlmostEqual(win.bb_dj_slider.value(), 38.0)
            self.assertEqual(win.bb_mus_lbl.text(), "MUS 64%")
            self.assertEqual(win.bb_dj_lbl.text(), "DJ 38%")
            self.assertEqual(win.settings_view.sld_dj_vol.value(), 38)

            win.bb_mus_slider.value_changed.emit(82.0)
            win.bb_dj_slider.value_changed.emit(55.0)
            self.assertAlmostEqual(dc.vol_slider.value(), 82.0)
            self.assertAlmostEqual(dc.dj_vol_slider.value(), 55.0)
            self.assertEqual(dc.vol_label.text(), "MUS 82%")
            self.assertEqual(dc.dj_vol_label.text(), "DJ 55%")

            # Windowshade <-> MINI <-> FULL
            win._toggle_windowshade()
            self.assertEqual(win.size().height(), WINDOWSHADE_HEIGHT)
            self.assertTrue(win.shade_frame.isVisible())
            win._toggle_windowshade()
            self.assertEqual(win.size().height(), MINI_HEIGHT)
            win._toggle_full_mini(notify=False)
            self.assertEqual(win._mode, "full")
        finally:
            win.close()

    def test_bg_image_opacity_and_skin_path_traversal_protection(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skins_dir = root / "skins"
            skins_dir.mkdir()
            outside = root / "secret.png"
            Image.new("RGB", (16, 16), (255, 0, 0)).save(outside)
            inside = skins_dir / "valid.png"
            Image.new("RGB", (16, 16), (0, 255, 0)).save(inside)
            bad_ext = skins_dir / "notes.txt"
            bad_ext.write_text("no soy imagen", encoding="utf-8")

            sm = SkinManager(skins_dir=skins_dir)
            # Bloquea path traversal y extensiones no permitidas
            self.assertIsNone(sm.resolve_skin_declared_bg("../secret.png"))
            self.assertIsNone(sm.resolve_skin_declared_bg(str(outside)))
            self.assertIsNone(sm.resolve_skin_declared_bg("notes.txt"))
            # Permite imagen válida dentro de skins/
            self.assertEqual(sm.resolve_skin_declared_bg("valid.png"), inside)

            # Propagación en vivo de bg_image y bg_image_opacity
            opacities: list[float | None] = []
            cb = _make_noop_callbacks()
            cb.on_bg_opacity_change = lambda o: opacities.append(o)
            win = TidalFastQtWindow(skin_manager=sm, callbacks=cb, enable_tray=False)
            try:
                sm.set_custom_bg_image(outside)
                win.apply_skin(sm.active_skin)
                win.settings_view.sld_bg_opacity.setValue(65)
                self.assertAlmostEqual(sm.active_skin.bg_image_opacity, 0.65, places=2)
                self.assertIn(0.65, opacities)
                win.settings_view.btn_reset_bg_opacity.click()
                self.assertIsNone(sm.bg_opacity_override)
            finally:
                win.close()

    def test_voices_management_and_async_edge_catalog(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        self.assertTrue(is_valid_voice_id("es-AR-TomasNeural"))
        self.assertFalse(is_valid_voice_id("invalid voice!"))
        self.assertGreaterEqual(len(build_voice_catalog()), len(AVAILABLE_VOICES))

        saved_custom: list[list[dict[str, str]]] = []
        cb = _make_noop_callbacks()
        cb.on_custom_voices_change = lambda lst: saved_custom.append(list(lst))

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            sv = win.settings_view
            sv.select_section("voices", refresh=False)

            # No se pueden eliminar voces integradas
            self.assertFalse(sv.btn_remove_voice.isEnabled())

            # Alta manual inválida rechazada
            self.assertFalse(sv.add_custom_voice("bad_id"))
            # Alta manual válida aceptada
            self.assertTrue(sv.add_custom_voice("es-AR-TomasNeural", "Tomás"))
            self.assertTrue(any(v["id"] == "es-AR-TomasNeural" for v in sv.custom_voices()))
            self.assertTrue(sv.btn_remove_voice.isEnabled())
            self.assertTrue(saved_custom)

            # Borrado seguro dejando >= 1 voz
            sv.btn_remove_voice.click()
            self.assertEqual(sv.custom_voices(), [])
            self.assertGreaterEqual(sv.cmb_voice.count(), 1)

            # Catálogo remoto en segundo plano mockeado + filtrado
            fake_catalog = [
                {"ShortName": "es-AR-TomasNeural", "Locale": "es-AR", "Gender": "Male", "FriendlyName": "Tomas"},
                {"ShortName": "en-US-AriaNeural", "Locale": "en-US", "Gender": "Female", "FriendlyName": "Aria"},
            ]
            with patch("ui_qt.settings_view_qt.fetch_edge_voices", return_value=fake_catalog):
                sv.load_edge_voices_async()
                ok = _wait_until(self._app, lambda: sv.lst_edge_voices.count() == 2)
                self.assertTrue(ok)
                sv.txt_voice_filter.setText("es-AR")
                self.assertEqual(sv.lst_edge_voices.count(), 1)
                self.assertIn("es-AR-TomasNeural", sv.lst_edge_voices.item(0).text())
        finally:
            win.close()

    def test_cache_manager_safety_and_async_settings_clear(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Archivos protegidos que JAMÁS deben tocarse
            protected_files = [
                root / ".env",
                root / "session.json",
                root / "user_prefs.json",
                root / "dj_memory.json",
                root / "dj_memory.db",
                root / "dj_memory.db-wal",
                root / "dj_memory.db-shm",
                root / "skins" / "winamp_classic.json",
            ]
            for pf in protected_files:
                pf.parent.mkdir(parents=True, exist_ok=True)
                pf.write_text("PROTECTED", encoding="utf-8")

            # Archivos de caché reales
            (root / "cover_cache").mkdir()
            (root / "cover_cache" / "abc_128.jpg").write_bytes(b"12345678")
            (root / "voice_cache").mkdir()
            (root / "voice_cache" / "hash.mp3").write_bytes(b"abcdefghij")
            (root / "track_cache.json").write_text('{"k": 1}', encoding="utf-8")

            # Prueba directa de cache_manager
            targets = cache_manager.default_targets(root)
            self.assertEqual(cache_manager.compute_stats(targets["covers"]).items, 1)
            self.assertEqual(cache_manager.compute_stats(targets["tracks"]).items, 1)
            self.assertEqual(cache_manager.compute_stats(targets["tts"]).items, 1)

            # Prueba a través de la vista Configuración (en segundo plano)
            cleared_runtime: list[str] = []
            cb = _make_noop_callbacks()
            cb.on_clear_runtime_caches = lambda k: cleared_runtime.append(k)
            win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
            try:
                sv = win.settings_view
                sv.set_cache_base_dir(root)
                sv.clear_cache_async("all")
                ok = _wait_until(self._app, lambda: "all" in cleared_runtime)
                self.assertTrue(ok)

                for key in cache_manager.CACHE_KEYS:
                    self.assertEqual(cache_manager.compute_stats(targets[key]).items, 0)
                for pf in protected_files:
                    self.assertTrue(pf.is_file(), f"Archivo protegido borrado: {pf}")
                    self.assertEqual(pf.read_text(encoding="utf-8"), "PROTECTED")
            finally:
                win.close()

    def test_timers_pause_when_hidden_collection_history_and_models(self) -> None:
        from ui_qt.main_window import MINI_HEIGHT, MINI_WIDTH, TidalFastQtWindow, WINDOWSHADE_HEIGHT
        from ui_qt.models import BlockPlaylistModel, CardListModel, CardRoles, SidebarPlaylistModel, TrackTableModel

        sm = SkinManager()
        win = TidalFastQtWindow(skin_manager=sm, callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            win.show()
            win._on_nav_click("ai_dj")
            win._on_dj_state("playing", "En vivo")
            win._on_track_info("Artist Name Very Long", "Song Title That Scrolls Across The LCD Display", "24b/96k HR", "ROCK")
            self._app.processEvents()
            self.assertTrue(win.dj_console.stage._timer.isActive())
            self.assertTrue(win.dj_console._marquee_timer.isActive())

            win.hide_to_tray()
            self._app.processEvents()
            self.assertFalse(win.dj_console.stage._timer.isActive())
            self.assertFalse(win.dj_console._marquee_timer.isActive())

            win._do_restore_from_tray()
            self._app.processEvents()
            self.assertTrue(win.dj_console.stage._timer.isActive())

            # Historial de navegación conserva la pestaña activa de Colección
            win._active_nav = "collection"
            win._collection_tab = "albums"
            win._push_current_to_history()
            win._collection_tab = "favorites"
            with patch.object(win, "_on_nav_click") as spy_nav:
                win._go_back_nav()
                self.assertEqual(win._collection_tab, "albums")
                spy_nav.assert_called_once_with("collection", record_history=False)

            # Modelos virtualizados
            card_model = CardListModel(win.covers)
            card_model.set_items("albums", [AlbumSummary(1, "Random Access Memories", "Daft Punk")])
            self.assertEqual(card_model.rowCount(), 1)
            self.assertEqual(card_model.index(0, 0).data(CardRoles.TitleRole), "Random Access Memories")

            sb_model = SidebarPlaylistModel(win.covers)
            sb_model.set_playlists([PlaylistSummary("p1", "Rock Classics", num_tracks=42)])
            self.assertEqual(sb_model.rowCount(), 1)
            self.assertEqual(sb_model.index(0, 0).data(CardRoles.SubtitleRole), "42 elementos")

            trk_model = TrackTableModel(sm.active_skin)
            trk_model.set_tracks([TrackMetadata(10, "One", "Metallica", "AJFA", 446, None, audio_quality="HI_RES_LOSSLESS")])
            self.assertEqual(trk_model.rowCount(), 1)
            self.assertEqual(trk_model.columnCount(), 5)
            self.assertEqual(trk_model.index(0, 3).data(), "HR")

            blk_model = BlockPlaylistModel(sm.active_skin)
            blk_model.set_block_rows(["Metallica — One (07:26)"], 0)
            self.assertFalse(blk_model.is_placeholder())
            self.assertTrue(str(blk_model.index(0, 0).data()).startswith("▶ 1."))

            # Full -> Mini -> Windowshade -> Full
            win._toggle_full_mini(notify=False)
            self.assertEqual(win.size().width(), MINI_WIDTH)
            self.assertEqual(win.size().height(), MINI_HEIGHT)
            win._toggle_windowshade()
            self.assertEqual(win.size().height(), WINDOWSHADE_HEIGHT)
            win._toggle_full_mini(notify=False)
            self.assertEqual(win._mode, "full")
        finally:
            win.close()

    def test_lvl_xp_exclusive_to_ai_dj_and_hidden_in_bottom_bar_mini_windowshade(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        i18n.set_language("es")
        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            win.show()
            self._app.processEvents()

            # 1. Ausencia total de LVL / XP en la barra inferior principal
            self.assertFalse(hasattr(win, "bb_lvl_lbl"))
            bottom_labels = [lbl.text() for lbl in win.bottom_bar.findChildren(QLabel)]
            for txt in bottom_labels:
                self.assertNotIn("LVL", txt)
                self.assertNotIn("XP", txt)

            # 2. Presencia y actualización en vivo dentro de la vista AI DJ
            win._on_nav_click("ai_dj")
            self._app.processEvents()
            self.assertTrue(win.dj_console.lbl_lvl_xp.isVisible())
            self.assertEqual(win.dj_console.lbl_lvl_xp.text(), "LVL 1 · 0 XP")

            win.set_stats({"level": 7, "xp": 1450, "level_progress": 0.65, "affinity_count": 12})
            self._app.processEvents()
            self.assertEqual(win.dj_console.lbl_lvl_xp.text(), "LVL 7 · 1450 XP")
            self.assertEqual(win.dj_console.lbl_lvl.text(), "LVL 7")
            self.assertEqual(win.dj_console.lbl_xp.text(), "1450 XP")

            # 3. Oculto en modo MINI y Windowshade
            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            self.assertFalse(win.dj_console.lbl_lvl_xp.isVisible())
            self.assertFalse(win.dj_console.lbl_lvl.isVisible())
            self.assertFalse(win.dj_console.lbl_xp.isVisible())

            win._toggle_windowshade()
            self._app.processEvents()
            shade_labels = [lbl.text() for lbl in win.shade_frame.findChildren(QLabel)]
            for txt in shade_labels:
                self.assertNotIn("LVL", txt)
                self.assertNotIn("XP", txt)
        finally:
            win.close()

    def test_gemini_model_combobox_async_api_refresh_and_live_apply(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        i18n.set_language("es")
        saved_creds: list[tuple[str, str]] = []

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            brain = dj_brain.DJBrain(mem, api_key="initial-key", primary_model="gemini-3.5-flash-lite")

            cb = _make_noop_callbacks()
            cb.on_get_settings_snapshot = lambda: {
                "gemini_api_key": "test-api-key",
                "gemini_model": "gemini-custom-preview",
                "stats": {},
            }

            def _on_creds_saved(api_key: str, model: str) -> None:
                saved_creds.append((api_key, model))
                brain.set_primary_model(model)

            cb.on_credentials_saved = _on_creds_saved

            win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
            try:
                sv = win.settings_view
                self.assertIsInstance(sv.cmb_gemini_model, QComboBox)
                self.assertFalse(sv.cmb_gemini_model.isEditable())

                # Conserva y selecciona automáticamente el modelo personalizado del snapshot/.env
                sv.refresh_from_snapshot()
                self.assertEqual(sv.cmb_gemini_model.currentText(), "gemini-custom-preview")
                self.assertEqual(sv.cmb_gemini_model.currentData(), "gemini-custom-preview")
                self.assertEqual(sv._selected_gemini_model_value(), "gemini-custom-preview")

                # Caso API key vacía manejado limpiamente
                sv.txt_gemini_key.setText("")
                with patch("ui_qt.settings_view_qt.settings") as fake_settings:
                    fake_settings.gemini_api_key = ""
                    sv.load_gemini_models_async()
                    self._app.processEvents()
                    self.assertIn("GEMINI_API_KEY", sv.lbl_creds_status.text())

                # Consulta mockeada en segundo plano a la API de Gemini
                sv.txt_gemini_key.setText("fake-valid-key")
                mock_models = ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3.5-flash-lite"]
                with patch("ui_qt.settings_view_qt.fetch_gemini_models", return_value=mock_models):
                    sv.load_gemini_models_async()
                    ok = _wait_until(
                        self._app,
                        lambda: sv.cmb_gemini_model.findText("gemini-2.5-pro") >= 0
                        and sv.btn_refresh_gemini_models.isEnabled(),
                    )
                    self.assertTrue(ok)
                    # Preserva el modelo actual sin sobrescribirlo
                    self.assertEqual(sv.cmb_gemini_model.currentText(), "gemini-custom-preview")

                # Seleccionar nuevo modelo y guardar -> aplica en vivo sin reiniciar
                idx = sv.cmb_gemini_model.findText("gemini-2.5-pro")
                sv.cmb_gemini_model.setCurrentIndex(idx)
                with (
                    patch("ui_qt.settings_view_qt.save_env_setting") as mock_save,
                    patch("ui_qt.settings_view_qt.refresh_settings"),
                ):
                    sv._save_credentials()
                    mock_save.assert_any_call("GEMINI_API_KEY", "fake-valid-key")
                    mock_save.assert_any_call("GEMINI_MODEL", "gemini-2.5-pro")

                self.assertEqual(saved_creds, [("fake-valid-key", "gemini-2.5-pro")])
                self.assertEqual(brain.active_model, "gemini-2.5-pro")
            finally:
                win.close()

    def test_bg_image_centered_keep_aspect_ratio_and_clipped_in_full_mini_windowshade(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skins_dir = root / "skins"
            skins_dir.mkdir()
            # Imagen panorámica 2:1 (400x200) para comprobar KeepAspectRatio + centrado exacto
            img_path = skins_dir / "wide_bg.png"
            Image.new("RGB", (400, 200), (40, 120, 200)).save(img_path)

            sm = SkinManager(skins_dir=skins_dir)
            sm.set_custom_bg_image(img_path)

            win = TidalFastQtWindow(skin_manager=sm, callbacks=_make_noop_callbacks(), enable_tray=False)
            try:
                win.show()
                self._app.processEvents()

                # 1. Modo FULL: área útil excluye topbar, sidebar y bottom_bar
                content_full = win.bg_content_rect()
                render_full = win.bg_render_rect()
                self.assertIsNotNone(render_full)
                assert render_full is not None
                self.assertGreaterEqual(content_full.left(), win.sidebar.width())
                self.assertGreaterEqual(content_full.top(), win.topbar.height())
                self.assertLessEqual(content_full.bottom(), win.bottom_bar.y())
                # Estrictamente contenido sin desbordes y centrado horizontal/verticalmente
                self.assertTrue(content_full.contains(render_full))
                self.assertAlmostEqual(render_full.width() / max(1, render_full.height()), 2.0, delta=0.05)
                self.assertLessEqual(abs(render_full.center().x() - content_full.center().x()), 1)
                self.assertLessEqual(abs(render_full.center().y() - content_full.center().y()), 1)

                # 2. Modo MINI: estrictamente contenido debajo de topbar, centrado y KeepAspectRatio
                win._toggle_full_mini(notify=False)
                self._app.processEvents()
                content_mini = win.bg_content_rect()
                render_mini = win.bg_render_rect()
                self.assertIsNotNone(render_mini)
                assert render_mini is not None
                self.assertGreaterEqual(content_mini.top(), win.topbar.height())
                self.assertTrue(content_mini.contains(render_mini))
                self.assertAlmostEqual(render_mini.width() / max(1, render_mini.height()), 2.0, delta=0.05)
                self.assertLessEqual(abs(render_mini.center().x() - content_mini.center().x()), 1)
                self.assertLessEqual(abs(render_mini.center().y() - content_mini.center().y()), 1)

                # 3. Modo Windowshade: NO se pinta bg_image y el LCD es 100% opaco
                win._toggle_windowshade()
                self._app.processEvents()
                from PySide6.QtCore import Qt
                self.assertFalse(win.bg_content_rect().isValid())
                self.assertIsNone(win.bg_render_rect())
                self.assertTrue(win.shade_lcd.testAttribute(Qt.WidgetAttribute.WA_StyledBackground))
                self.assertTrue(win.shade_frame.testAttribute(Qt.WidgetAttribute.WA_StyledBackground))
                self.assertTrue(win.dj_console.marquee_label.testAttribute(Qt.WidgetAttribute.WA_StyledBackground))
                from ui_qt.theme_qss import build_stylesheet

                qss = build_stylesheet(sm.active_skin)
                self.assertIn(f"#ShadeFrame {{\n    background-color: {sm.active_skin.window_bg};", qss)
                self.assertIn(f"#ShadeLcd {{\n    background-color: {sm.active_skin.lcd_bg};", qss)
                self.assertNotIn("rgba(", qss)
            finally:
                win.close()

    def test_i18n_parity_prefs_persistence_brain_and_live_retranslate(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        # 1. Paridad exacta de claves entre "es" y "en"
        es_keys = set(i18n.TRANSLATIONS["es"].keys())
        en_keys = set(i18n.TRANSLATIONS["en"].keys())
        self.assertEqual(es_keys, en_keys)
        self.assertGreater(len(es_keys), 80)

        # Normalización de estantes Home (propios y fallback de tidalapi)
        self.assertEqual(i18n.localize_home_title("Albums you'll enjoy", lang="es"), "Álbumes que te gustarán")
        self.assertEqual(i18n.localize_home_title("Recommended new tracks", lang="es"), "Nuevas canciones recomendadas")
        self.assertEqual(i18n.localize_home_title("Porque escuchaste Daft Punk", lang="en"), "Because you listened to Daft Punk")
        self.assertEqual(i18n.localize_home_title("Inspirado en Rock Mix", lang="en"), "Inspired by Rock Mix")
        self.assertEqual(i18n.localize_home_title("Radar para vos", lang="en"), "Radar for you")
        self.assertEqual(i18n.localize_home_title("Más para descubrir", lang="en"), "More to discover")

        # Persona del AI DJ en inglés cuando language="en"
        sys_en, hints_en, live_en = dj_brain._resolve_voice_persona("pt-BR-FranciscaNeural", language="en")
        self.assertIn("English", sys_en)
        self.assertIs(hints_en, dj_brain.TIME_GREETING_HINTS_EN)
        self.assertIn("English", live_en)

        # 2. Persistencia de language en user_prefs.json
        with tempfile.TemporaryDirectory() as tmp:
            prefs_path = Path(tmp) / "user_prefs.json"
            p1 = UserPreferences(file_path=prefs_path)
            self.assertEqual(p1.language, "es")
            p1.update(language="en", immediate=True)
            p2 = UserPreferences(file_path=prefs_path)
            self.assertEqual(p2.language, "en")
            p1.close()
            p2.close()

        # 3. Cambio de idioma en vivo (`retranslate_ui`) en toda la interfaz
        lang_events: list[str] = []
        cb = _make_noop_callbacks()
        cb.on_language_change = lambda code: lang_events.append(code)

        i18n.set_language("es")
        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.set_home_sections(
                [
                    HomeSection(
                        title="Porque escuchaste Daft Punk",
                        kind="albums",
                        items=[AlbumSummary(1, "Discovery", "Daft Punk")],
                    ),
                    HomeSection(
                        title="Albums you'll enjoy",
                        kind="albums",
                        items=[AlbumSummary(2, "Homework", "Daft Punk")],
                    ),
                ]
            )
            win.set_sidebar_playlists([PlaylistSummary("p1", "Favorites", num_tracks=12)])
            self._app.processEvents()

            # Verificar español inicial
            self.assertEqual(win.nav_buttons["home"].text(), "Inicio")
            self.assertEqual(win.nav_buttons["settings"].text(), "Configuración")
            self.assertEqual(win.sb_pl_hdr.text(), "TODAS LAS PLAYLISTS")
            self.assertEqual(win.bb_btn_vibe.text(), "★ INICIAR DJ")
            self.assertEqual(win.settings_view.section_buttons["appearance"].text(), "Apariencia")
            self.assertEqual(win.det_tracks_model.headerData(1, i18n_qt_horiz()), "Título")

            # Cambiar a Inglés en vivo desde el selector de Configuración -> Apariencia
            en_idx = win.settings_view.cmb_language.findData("en")
            self.assertGreaterEqual(en_idx, 0)
            win.settings_view.cmb_language.setCurrentIndex(en_idx)
            self._app.processEvents()

            self.assertEqual(lang_events, ["en"])
            self.assertEqual(win.nav_buttons["home"].text(), "Home")
            self.assertEqual(win.nav_buttons["explore"].text(), "Explore")
            self.assertEqual(win.nav_buttons["collection"].text(), "Collection")
            self.assertEqual(win.nav_buttons["settings"].text(), "Settings")
            self.assertEqual(win.sb_pl_hdr.text(), "ALL PLAYLISTS")
            self.assertEqual(win.sb_model.index(0, 0).data(win.col_cards_model.roleNames() and 258), "12 tracks")
            self.assertEqual(win.bb_btn_vibe.text(), "★ START DJ")
            self.assertEqual(win.dj_console.btn_nope.text(), "✖ NOPE")
            self.assertEqual(win.settings_view.section_buttons["account"].text(), "Account && Credentials")
            self.assertEqual(win.settings_view.section_buttons["appearance"].text(), "Appearance")
            self.assertEqual(win.det_tracks_model.headerData(1, i18n_qt_horiz()), "Title")
            self.assertEqual(win.det_tracks_model.headerData(2, i18n_qt_horiz()), "Artist")
            self.assertIn("en-", win.settings_view.txt_voice_filter.placeholderText())

            home_texts = [lbl.text() for lbl in win.home_container.findChildren(QLabel)]
            self.assertIn("For You", home_texts)
            self.assertIn("Because you listened to Daft Punk", home_texts)
            self.assertIn("Albums you'll enjoy", home_texts)

            # Volver a Español en vivo
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(win.nav_buttons["home"].text(), "Inicio")
            self.assertEqual(win.bb_btn_vibe.text(), "★ INICIAR DJ")
            self.assertEqual(win.settings_view.section_buttons["appearance"].text(), "Apariencia")
            self.assertIn("es-", win.settings_view.txt_voice_filter.placeholderText())
        finally:
            i18n.set_language("es")
            win.close()

    def test_builtin_skin_descriptions_retranslate_live_and_preserve_custom_json(self) -> None:
        import json
        import shutil
        from ui_qt.main_window import TidalFastQtWindow

        builtin_ids = ("winamp_classic", "spotifast_dark", "cyber_amber", "black_magenta")
        for sid in builtin_ids:
            key = f"settings.skin_desc.{sid}"
            self.assertIn(key, i18n.TRANSLATIONS["es"])
            self.assertIn(key, i18n.TRANSLATIONS["en"])
            self.assertNotEqual(i18n.TRANSLATIONS["es"][key], i18n.TRANSLATIONS["en"][key])

        with tempfile.TemporaryDirectory(prefix="tf_skins_i18n_") as tmp:
            skins_dir = Path(tmp) / "skins"
            shutil.copytree(ROOT / "skins", skins_dir)
            custom_desc = "Tema externo personalizado de prueba"
            (skins_dir / "custom_neon.json").write_text(
                json.dumps(
                    {
                        "name": "Custom Neon",
                        "author": "Tester",
                        "description": custom_desc,
                    }
                ),
                encoding="utf-8",
            )

            i18n.set_language("es")
            win = TidalFastQtWindow(
                skin_manager=SkinManager(skins_dir=skins_dir),
                callbacks=_make_noop_callbacks(),
                enable_tray=False,
            )
            try:
                labels = win.settings_view.skin_desc_labels
                for sid in builtin_ids:
                    self.assertEqual(labels[sid].text(), i18n.TRANSLATIONS["es"][f"settings.skin_desc.{sid}"])
                self.assertEqual(labels["custom_neon"].text(), custom_desc)

                # Cambiar a inglés en vivo: los 4 integrados se traducen; el externo conserva su JSON
                win.set_language("en", notify=False)
                self._app.processEvents()
                for sid in builtin_ids:
                    self.assertEqual(labels[sid].text(), i18n.TRANSLATIONS["en"][f"settings.skin_desc.{sid}"])
                self.assertEqual(labels["custom_neon"].text(), custom_desc)

                # Volver a español en vivo
                win.set_language("es", notify=False)
                self._app.processEvents()
                for sid in builtin_ids:
                    self.assertEqual(labels[sid].text(), i18n.TRANSLATIONS["es"][f"settings.skin_desc.{sid}"])
                self.assertEqual(labels["custom_neon"].text(), custom_desc)
            finally:
                i18n.set_language("es")
                win.close()

    def test_windowshade_single_row_no_overlap_hides_topbar_and_restores_all_modes(self) -> None:
        from ui_qt.main_window import (
            MIN_FULL_HEIGHT,
            MIN_FULL_WIDTH,
            MINI_HEIGHT,
            MINI_WIDTH,
            TidalFastQtWindow,
            WINDOWSHADE_HEIGHT,
        )

        sm = SkinManager()
        win = TidalFastQtWindow(skin_manager=sm, callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            win.show()
            self._app.processEvents()
            saved_full_size = win.size()

            # FULL -> MINI -> Windowshade
            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            self.assertEqual(win._mode, "mini")
            self.assertTrue(win.topbar.isVisible())
            self.assertEqual(win.size().width(), MINI_WIDTH)
            self.assertEqual(win.size().height(), MINI_HEIGHT)

            win._toggle_windowshade()
            self._app.processEvents()
            self.assertTrue(win._windowshade)
            self.assertFalse(win.topbar.isVisible())
            self.assertFalse(win.workspace.isVisible())
            self.assertTrue(win.shade_frame.isVisible())
            self.assertEqual(win.height(), WINDOWSHADE_HEIGHT)
            self.assertEqual(win.minimumHeight(), WINDOWSHADE_HEIGHT)
            self.assertEqual(win.maximumHeight(), WINDOWSHADE_HEIGHT)

            shade_widgets = [
                win.shade_grip,
                win.shade_lcd,
                win.shade_btn_play,
                win.shade_btn_next,
                win.shade_btn_expand,
                win.shade_btn_full,
                win.shade_btn_close,
            ]

            # Verificar los 4 skins en Windowshade: sin solapamientos y sin recortes verticales
            for sid in ("winamp_classic", "spotifast_dark", "cyber_amber", "black_magenta"):
                win.apply_skin(sm.select_skin(sid))
                self._app.processEvents()

                rects = []
                for w in shade_widgets:
                    self.assertTrue(w.isVisible(), f"{w.objectName()} oculto en skin {sid}")
                    r = w.geometry()
                    self.assertGreater(r.width(), 0)
                    self.assertGreater(r.height(), 0)
                    self.assertLessEqual(w.height(), win.height(), f"{w.objectName()} excede alto en skin {sid}")
                    self.assertGreaterEqual(r.top(), 0)
                    self.assertLessEqual(r.bottom(), win.shade_frame.height())
                    rects.append((w.objectName(), r))

                for i in range(len(rects)):
                    for j in range(i + 1, len(rects)):
                        name_a, ra = rects[i]
                        name_b, rb = rects[j]
                        self.assertFalse(
                            ra.intersects(rb),
                            f"Solapamiento en Windowshade ({sid}): {name_a}={ra} vs {name_b}={rb}",
                        )

            # Windowshade -> MINI -> FULL
            win._toggle_windowshade()
            self._app.processEvents()
            self.assertFalse(win._windowshade)
            self.assertFalse(win.shade_frame.isVisible())
            self.assertTrue(win.topbar.isVisible())
            self.assertTrue(win.workspace.isVisible())
            self.assertEqual(win.size().height(), MINI_HEIGHT)

            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            self.assertEqual(win._mode, "full")
            self.assertTrue(win.topbar.isVisible())
            self.assertTrue(win.sidebar.isVisible())
            self.assertTrue(win.bottom_bar.isVisible())
            self.assertTrue(win.workspace.isVisible())
            self.assertEqual(win.minimumWidth(), MIN_FULL_WIDTH)
            self.assertEqual(win.minimumHeight(), MIN_FULL_HEIGHT)
            self.assertEqual(win.size(), saved_full_size)

            # Transición directa Windowshade -> FULL mediante el botón FULL de la tira
            win._toggle_full_mini(notify=False)
            win._toggle_windowshade()
            self._app.processEvents()
            self.assertFalse(win.topbar.isVisible())
            win.shade_btn_full.click()
            self._app.processEvents()
            self.assertEqual(win._mode, "full")
            self.assertFalse(win._windowshade)
            self.assertTrue(win.topbar.isVisible())
            self.assertTrue(win.sidebar.isVisible())
            self.assertTrue(win.bottom_bar.isVisible())
            self.assertFalse(win.shade_frame.isVisible())
        finally:
            win.close()

    def test_next_track_ram_preloader_bounded_zero_disk_consume_cancel_and_fallback(self) -> None:
        import urllib.request
        from tidal_engine import StreamInfo
        from track_preloader import InMemoryStreamBridge, NextTrackPreloader

        full_audio = bytes((i % 251 for i in range(180_000)))
        track = TrackMetadata(777, "Midnight City", "M83", "HUWD", 243, None, audio_quality="LOSSLESS")
        stream = StreamInfo(
            url="https://cdn.example.invalid/track777.flac",
            is_dash=False,
            manifest_xml=None,
            mime_type="audio/flac",
            audio_quality="LOSSLESS",
            bit_depth=16,
            sample_rate=44100,
            metadata=track,
        )

        class _FakeResp:
            def __init__(self, payload: bytes, total: int, start: int = 0) -> None:
                self._payload = payload
                self.status_code = 206
                self.headers = {
                    "Content-Type": "audio/flac",
                    "Content-Range": f"bytes {start}-{start + len(payload) - 1}/{total}",
                }

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size: int = 65536):
                for off in range(0, len(self._payload), chunk_size):
                    yield self._payload[off : off + chunk_size]

        def _fake_requests_get(_url, headers=None, stream=True, timeout=None):
            rng = (headers or {}).get("Range", "bytes=0-")
            spec = rng.replace("bytes=", "")
            s_str, e_str = spec.split("-", 1)
            start = int(s_str) if s_str else 0
            end = int(e_str) if e_str else len(full_audio) - 1
            return _FakeResp(full_audio[start : end + 1], len(full_audio), start=start)

        with tempfile.TemporaryDirectory() as tmp:
            before_files = set(Path(tmp).rglob("*"))
            cap_bytes = 64 * 1024  # Tope estricto en RAM
            preloader = NextTrackPreloader(
                stream_resolver=lambda _tid: stream,
                quality_getter=lambda: "LOSSLESS",
                delay_seconds=0.0,
                max_bytes=cap_bytes,
            )
            bridge = InMemoryStreamBridge()
            try:
                with patch("track_preloader.requests.get", side_effect=_fake_requests_get):
                    preloader.schedule(track)
                    ok = _wait_until(self._app, lambda: preloader.get_stats()["state"] == "ready")
                    self.assertTrue(ok)
                    st = preloader.get_stats()
                    self.assertEqual(st["size_bytes"], cap_bytes)
                    self.assertEqual(st["title"], "Midnight City")
                    # Cero escritura en disco
                    self.assertEqual(set(Path(tmp).rglob("*")), before_files)

                    # Si cambia calidad, descarta el buffer
                    self.assertIsNone(preloader.consume(777, quality="HI_RES_LOSSLESS"))
                    self.assertEqual(preloader.get_stats()["size_bytes"], 0)

                    # Re-precargar y consumir para reproducir por puente HTTP loopback sin saltos
                    preloader.schedule(track)
                    self.assertTrue(_wait_until(self._app, lambda: preloader.get_stats()["state"] == "ready"))
                    entry = preloader.consume(777, quality="LOSSLESS")
                    self.assertIsNotNone(entry)
                    assert entry is not None
                    loop_url = bridge.register(entry)
                    with urllib.request.urlopen(loop_url, timeout=5) as resp:
                        served = resp.read()
                    self.assertEqual(served, full_audio)

                # Error de red: falla silencioso y devuelve None (fallback limpio)
                with patch("track_preloader.requests.get", side_effect=OSError("network down")):
                    preloader.schedule(track)
                    ok_idle = _wait_until(self._app, lambda: preloader.get_stats()["state"] == "idle")
                    self.assertTrue(ok_idle)
                    self.assertIsNone(preloader.consume(777, quality="LOSSLESS"))
            finally:
                preloader.close()
                bridge.close()

    def test_cache_manager_tracks_memory_and_ram_preload_row(self) -> None:
        import tidal_engine
        from ui_qt.main_window import TidalFastQtWindow

        # Misma ruta exacta de track_cache.json entre cache_manager y tidal_engine
        self.assertEqual(
            cache_manager.default_targets()["tracks"].path,
            tidal_engine.DEFAULT_TRACK_CACHE_FILE,
        )

        i18n.set_language("es")
        runtime_state = {
            "tracks_memory_count": 14,
            "preload": {
                "state": "ready",
                "size_bytes": 2 * 1024 * 1024,
                "track_id": 55,
                "title": "Instant Crush",
                "artist": "Daft Punk",
            },
        }
        cleared: list[str] = []
        cb = _make_noop_callbacks()
        cb.on_get_runtime_cache_stats = lambda: dict(runtime_state)

        def _on_clear(key: str) -> None:
            cleared.append(key)
            if key in ("preload", "all"):
                runtime_state["preload"] = {"state": "idle", "size_bytes": 0, "track_id": None, "title": "", "artist": ""}

        cb.on_clear_runtime_caches = _on_clear

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
            try:
                sv = win.settings_view
                sv.set_cache_base_dir(root)
                sv.refresh_cache_stats()
                ok = _wait_until(self._app, lambda: "14 en memoria" in sv.lbl_cache_stats["tracks"].text())
                self.assertTrue(ok)
                self.assertIn("Instant Crush", sv.lbl_preload_stat.text())

                sv.btn_preload_clear.click()
                self._app.processEvents()
                self.assertIn("preload", cleared)
                self.assertEqual(sv.lbl_preload_stat.text(), "0 B")
            finally:
                win.close()

    def test_discord_minimize_close_to_tray_force_quit_and_prefs_persistence(self) -> None:
        from unittest.mock import MagicMock
        from ui_qt.main_window import TidalFastQtWindow

        # 1. Paridad ES/EN en i18n.py incluyendo nuevas claves
        self.assertEqual(set(i18n.TRANSLATIONS["es"].keys()), set(i18n.TRANSLATIONS["en"].keys()))

        # 2. Persistencia retrocompatible de close_to_tray en user_prefs.json
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "user_prefs.json"
            pfile.write_text('{"skin_id": "spotifast_dark"}', encoding="utf-8")
            prefs = UserPreferences(file_path=pfile)
            self.assertTrue(prefs.close_to_tray)
            prefs.update(close_to_tray=False, immediate=True)
            prefs2 = UserPreferences(file_path=pfile)
            self.assertFalse(prefs2.close_to_tray)
            prefs.close()
            prefs2.close()

        # 3. Minimizar (_) minimiza a la barra de tareas y NO oculta al tray
        closed_calls: list[str] = []
        close_to_tray_events: list[bool] = []
        cb = _make_noop_callbacks()
        cb.on_close = lambda: closed_calls.append("closed")
        cb.on_close_to_tray_change = lambda val: close_to_tray_events.append(val)

        win = TidalFastQtWindow(
            skin_manager=SkinManager(),
            callbacks=cb,
            initial_close_to_tray=True,
            enable_tray=False,
        )
        try:
            win.show()
            self._app.processEvents()
            # Simular icono de bandeja activo (como en Windows)
            fake_tray = MagicMock()
            fake_tray.isVisible.return_value = True
            win.tray_icon = fake_tray

            with patch.object(win, "showMinimized") as spy_min, patch.object(win, "hide_to_tray") as spy_hide:
                win._on_minimize_clicked()
                spy_min.assert_called_once()
                spy_hide.assert_not_called()

            # 4. Con close_to_tray=True, pulsar × oculta en bandeja y NO cierra la app
            win.close()
            self._app.processEvents()
            self.assertFalse(win._closed)
            self.assertTrue(win.isHidden())
            self.assertEqual(closed_calls, [])

            # Restaurar desde bandeja
            win._do_restore_from_tray()
            self._app.processEvents()
            self.assertFalse(win.isHidden())

            # 5. Salida forzada desde bandeja (quit_application) SIEMPRE cierra aunque close_to_tray=True
            win.quit_application()
            self._app.processEvents()
            self.assertTrue(win._closed)
            self.assertEqual(closed_calls, ["closed"])
        finally:
            win.tray_icon = None
            if not win._closed:
                win.quit_application()

        # 6. Con close_to_tray=False (toggle desde Configuración), pulsar × cierra completamente
        closed_calls_2: list[str] = []
        cb2 = _make_noop_callbacks()
        cb2.on_close = lambda: closed_calls_2.append("closed")
        cb2.on_close_to_tray_change = lambda val: close_to_tray_events.append(val)
        win2 = TidalFastQtWindow(
            skin_manager=SkinManager(),
            callbacks=cb2,
            initial_close_to_tray=True,
            enable_tray=False,
        )
        try:
            win2.show()
            fake_tray2 = MagicMock()
            fake_tray2.isVisible.return_value = True
            win2.tray_icon = fake_tray2
            win2.settings_view.chk_close_to_tray.setChecked(False)
            self.assertFalse(win2.close_to_tray())
            self.assertIn(False, close_to_tray_events)
            win2.close()
            self._app.processEvents()
            self.assertTrue(win2._closed)
            self.assertEqual(closed_calls_2, ["closed"])
        finally:
            win2.tray_icon = None
            if not win2._closed:
                win2.quit_application()

    def test_gemini_auto_model_ui_test_button_fallback_pref_and_tidal_i18n(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        # 1. Paridad ES/EN incluyendo claves de Auto / Fallback / Probar / Conectado
        self.assertEqual(set(i18n.TRANSLATIONS["es"].keys()), set(i18n.TRANSLATIONS["en"].keys()))
        self.assertEqual(i18n.tr("status.tidal_connected", lang="es"), "Conectado")
        self.assertEqual(i18n.tr("status.tidal_connected", lang="en"), "Connected")

        # 2. Persistencia de gemini_auto_fallback en user_prefs.json
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "user_prefs.json"
            p1 = UserPreferences(file_path=pfile)
            self.assertTrue(p1.gemini_auto_fallback)
            p1.update(gemini_auto_fallback=False, immediate=True)
            p2 = UserPreferences(file_path=pfile)
            self.assertFalse(p2.gemini_auto_fallback)
            p1.close()
            p2.close()

        # 3. UI Cuenta y credenciales: Auto (recomendado), checkbox fallback, botón Probar y TIDAL Conectado/Connected
        i18n.set_language("es")
        saved: list[tuple[str, str]] = []
        fb_events: list[bool] = []
        cb = _make_noop_callbacks()
        cb.on_credentials_saved = lambda k, m: saved.append((k, m))
        cb.on_gemini_auto_fallback_change = lambda b: fb_events.append(b)
        cb.on_get_settings_snapshot = lambda: {
            "tidal_account": f"{i18n.tr('status.tidal_connected')} · DemoUser",
            "gemini_api_key": "fake-key",
            "gemini_model": "auto",
            "gemini_auto_fallback": True,
            "gemini_effective_model": "Auto → gemini-3.5-flash-lite",
            "stats": {"level": 2, "xp": 100},
        }

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            sv = win.settings_view
            self.assertFalse(sv.cmb_gemini_model.isEditable())
            sv.refresh_from_snapshot()
            self.assertEqual(sv.cmb_gemini_model.itemData(0), "auto")
            self.assertEqual(sv.cmb_gemini_model.currentIndex(), 0)
            self.assertEqual(sv.cmb_gemini_model.currentData(), "auto")
            self.assertEqual(sv.cmb_gemini_model.currentText(), "Auto (recomendado)")
            self.assertEqual(sv._selected_gemini_model_value(), "auto")
            self.assertIn("Auto → gemini-3.5-flash-lite", sv.stats_label.text())
            self.assertIn("Conectado · DemoUser", sv.lbl_tidal_status.text())

            # Guardar con Auto seleccionado persiste "auto" en .env
            with (
                patch("ui_qt.settings_view_qt.save_env_setting") as mock_save,
                patch("ui_qt.settings_view_qt.refresh_settings"),
            ):
                sv._save_credentials()
                mock_save.assert_any_call("GEMINI_MODEL", "auto")
            self.assertEqual(saved[-1], ("fake-key", "auto"))

            # Botón Probar en segundo plano mockeado recibe "auto" (no la etiqueta traducida)
            fake_test_res = {
                "ok": True,
                "model": "gemini-3.5-flash-lite",
                "status": "ok",
                "detail": "",
                "fallback_used": False,
            }
            with patch("ui_qt.settings_view_qt.test_gemini_model", return_value=fake_test_res) as mock_test:
                sv.btn_test_gemini_model.click()
                ok = _wait_until(
                    self._app,
                    lambda: "gemini-3.5-flash-lite" in sv.lbl_creds_status.text()
                    and sv.btn_test_gemini_model.isEnabled(),
                )
                self.assertTrue(ok)
                self.assertEqual(mock_test.call_args.args[1], "auto")

            # Toggle checkbox de respaldo automático
            sv.chk_gemini_fallback.setChecked(False)
            self.assertEqual(fb_events, [False])

            # Cambio a inglés actualiza Auto (recommended), Test, y TIDAL Connected en vivo
            # conservando itemData == "auto" sin disparar fallbacks espurios
            with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
                brain = dj_brain.DJBrain(mem, api_key="fake-key", primary_model="auto")
                cb.on_credentials_saved = lambda _k, m: brain.set_primary_model(m)

                win.set_language("en", notify=False)
                self._app.processEvents()
                self.assertEqual(sv.cmb_gemini_model.currentIndex(), 0)
                self.assertEqual(sv.cmb_gemini_model.currentData(), "auto")
                self.assertEqual(sv.cmb_gemini_model.currentText(), "Auto (recommended)")
                self.assertEqual(sv._selected_gemini_model_value(), "auto")
                self.assertEqual(sv.btn_test_gemini_model.text(), "Test")
                self.assertIn("Connected · DemoUser", sv.lbl_tidal_status.text())

                with (
                    patch("ui_qt.settings_view_qt.save_env_setting") as mock_save,
                    patch("ui_qt.settings_view_qt.refresh_settings"),
                ):
                    sv._save_credentials()
                    mock_save.assert_any_call("GEMINI_MODEL", "auto")
                self.assertEqual(brain.configured_model, "auto")
                self.assertFalse(brain.fallback_active)

                # Alternar de vuelta a español conserva selección tanto en Auto como en modelo específico
                win.set_language("es", notify=False)
                self._app.processEvents()
                self.assertEqual(sv.cmb_gemini_model.currentData(), "auto")
                self.assertEqual(sv.cmb_gemini_model.currentText(), "Auto (recomendado)")

                idx_preset = sv.cmb_gemini_model.findData("gemini-3.1-flash-lite")
                self.assertGreater(idx_preset, 0)
                sv.cmb_gemini_model.setCurrentIndex(idx_preset)
                win.set_language("en", notify=False)
                self._app.processEvents()
                self.assertEqual(sv.cmb_gemini_model.currentData(), "gemini-3.1-flash-lite")
                self.assertEqual(sv._selected_gemini_model_value(), "gemini-3.1-flash-lite")
                self.assertEqual(sv.cmb_gemini_model.itemText(0), "Auto (recommended)")
        finally:
            i18n.set_language("es")
            win.close()

    def test_stage_visualizer_timer_throttling_and_dt_scaling(self) -> None:
        from unittest.mock import patch

        from skin_manager import SkinManager
        from ui_qt.widgets_qt import StageVisualizerWidget

        skin = SkinManager().active_skin
        stage = StageVisualizerWidget(skin)
        try:
            stage.set_playback(dj_state="playing", is_paused=False, position=12.0)
            stage.show()
            self._app.processEvents()

            self.assertTrue(stage._timer.isActive())
            self.assertEqual(stage._timer.interval(), 16)

            stage.set_window_active(False)
            self.assertTrue(stage._timer.isActive())
            self.assertEqual(stage._timer.interval(), 33)

            stage.set_window_active(True)
            self.assertEqual(stage._timer.interval(), 16)

            # Oculto / minimizado detiene el timer
            stage.set_window_visible(False)
            self.assertFalse(stage._timer.isActive())

            # Reanudar reinicia _last_tick_mono para evitar salto clamp de 0.1 s
            with patch("ui_qt.widgets_qt.time.monotonic", return_value=100.0):
                stage.set_window_visible(True)
            self.assertTrue(stage._timer.isActive())
            self.assertEqual(stage._last_tick_mono, 100.0)

            # dt se limita a 0.1 s normalizado a 1/60 s -> step = 6.0 -> phase += 0.84
            stage._phase = 0.0
            with patch("ui_qt.widgets_qt.time.monotonic", return_value=105.0):
                stage._tick()
            self.assertAlmostEqual(stage._phase, 0.14 * 0.1 * 60.0, places=5)

            # A 30 FPS (dt = 1/30 s) step = 2.0 -> phase += 0.28
            stage._phase = 0.0
            stage._last_tick_mono = 105.0
            with patch("ui_qt.widgets_qt.time.monotonic", return_value=105.0 + (1.0 / 30.0)):
                stage._tick()
            self.assertAlmostEqual(stage._phase, 0.14 * 2.0, places=5)

            # Fuentes cacheadas se actualizan en set_scale y se reutilizan sin recrearse
            old_icon_font = stage._font_icon
            old_time_font = stage._font_time
            stage.set_scale(1.5)
            self.assertIsNot(stage._font_icon, old_icon_font)
            self.assertIsNot(stage._font_time, old_time_font)
            self.assertGreater(stage._font_time.pointSize(), old_time_font.pointSize())
        finally:
            stage._timer.stop()
            stage.close()

    def test_modular_browser_views_and_settings_tabs_retranslate_cleanly(self) -> None:
        import ui_qt.browser_views_qt as browser_views_qt
        import ui_qt.settings_tabs as settings_tabs
        from tidal_engine import AlbumSummary, ArtistSummary, PlaylistSummary, SearchCatalogResult
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.settings_view_qt import SETTINGS_SECTIONS, _blocked_signals

        # Verificar que los módulos extraídos exponen los constructores esperados y _blocked_signals sigue exportado
        self.assertTrue(callable(browser_views_qt.render_home_view))
        self.assertTrue(callable(browser_views_qt.render_search_view))
        self.assertTrue(callable(settings_tabs.build_account_section))
        self.assertTrue(callable(settings_tabs.build_voices_section))
        self.assertIs(_blocked_signals, settings_tabs.blocked_signals)

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=_make_noop_callbacks(), enable_tray=False)
        try:
            win.show()
            sv = win.settings_view
            self.assertEqual(len(sv.section_buttons), len(SETTINGS_SECTIONS))
            for attr in ("cmb_gemini_model", "cmb_quality", "skin_cards_grid", "btn_cache_clear_all", "lst_edge_voices"):
                self.assertTrue(hasattr(sv, attr), f"Falta atributo en SettingsViewWidget: {attr}")

            # Renderizar Home, Search, Collection y Detail
            trk = TrackMetadata(
                track_id=1,
                title="Track One",
                artist="Artist One",
                album="Album One",
                duration=180,
                cover_url=None,
            )
            alb = AlbumSummary(album_id=10, title="Alb Ten", artist="Artist One", num_tracks=8, year=2024)
            pl = PlaylistSummary(playlist_id="pl-1", title="PL One", creator="User", num_tracks=5)
            ar = ArtistSummary(artist_id=20, name="Artist One")

            win._on_home_sections([HomeSection(title="Para vos", kind="tracks", items=[trk])])
            win._on_show_search_results(
                "jazz",
                SearchCatalogResult(tracks=[trk], albums=[alb], playlists=[pl], artists=[ar]),
            )
            win._on_show_cards_collection("Mis Álbumes", "albums", [alb])
            win._on_show_track_collection("Detalle", "Subtítulo", [trk], None, "detail")

            # Retraducción en vivo entre español e inglés
            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(win.det_play_all_btn.text(), i18n.tr("detail.play_all"))
            self.assertEqual(win.settings_view.lbl_page_title.text(), i18n.tr("settings.title"))

            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(win.det_play_all_btn.text(), i18n.tr("detail.play_all"))
            self.assertEqual(win.settings_view.lbl_page_title.text(), i18n.tr("settings.title"))
        finally:
            win.close()

    def test_phase1a_queue_sleep_timer_sync_likes_and_save_playlist_ui(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        fired: list[object] = []
        cb = _make_noop_callbacks()
        cb.on_save_block_playlist = lambda: fired.append("save_pl")
        cb.on_queue_remove = lambda i: fired.append(("rm", i))
        cb.on_queue_clear = lambda: fired.append("clear")
        cb.on_sleep_timer_change = lambda m: fired.append(("sleep", m))
        cb.on_sync_likes_change = lambda b: fired.append(("sync", b))
        cb.on_get_settings_snapshot = lambda: {"sync_likes_to_tidal": True}

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.show()
            win._on_nav_click("ai_dj")
            dc = win.dj_console
            sv = win.settings_view

            # Snapshot con _blocked_signals no dispara callback espurio
            sv.refresh_from_snapshot()
            self.assertTrue(sv.chk_sync_likes_tidal.isChecked())
            self.assertEqual(fired, [])

            # Toggle manual sí dispara callback
            sv.chk_sync_likes_tidal.setChecked(False)
            self.assertEqual(fired, [("sync", False)])

            # Cola manual: badge oculto si vacía, visible con conteo y menú interactivo si tiene items
            self.assertFalse(dc.btn_queue_menu.isVisible())
            t1 = TrackMetadata(1, "Q One", "Art", "Alb", 120, None)
            win._on_queue_state([t1])
            self.assertTrue(dc.btn_queue_menu.isVisible())
            self.assertIn("1", dc.btn_queue_menu.text())
            dc._rebuild_queue_menu()
            self.assertGreaterEqual(len(dc.queue_menu.actions()), 2)

            # Sleep timer: menú de presets y badge
            win._on_sleep_timer_state({"mode": "end_of_block", "active": True, "remaining_seconds": None})
            dc._rebuild_sleep_timer_menu()
            self.assertEqual(len(dc.sleep_timer_menu.actions()), 5)
            self.assertEqual(dc.btn_sleep_timer.text(), i18n.tr("sleep.badge_eob"))

            # Guardar playlist + busy guard
            dc.btn_save_playlist.click()
            self.assertIn("save_pl", fired)
            win._on_save_playlist_busy(True)
            self.assertFalse(dc.btn_save_playlist.isEnabled())
            win._on_save_playlist_busy(False)
            self.assertTrue(dc.btn_save_playlist.isEnabled())

            # Retraducción ES <-> EN
            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(dc.btn_save_playlist.text(), i18n.tr("dj.btn_save_playlist"))
            self.assertEqual(sv.chk_sync_likes_tidal.text(), i18n.tr("settings.sync_likes_tidal"))
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(dc.btn_save_playlist.text(), i18n.tr("dj.btn_save_playlist"))
            self.assertEqual(sv.chk_sync_likes_tidal.text(), i18n.tr("settings.sync_likes_tidal"))
        finally:
            win.close()


    def test_phase1b_voices_persona_and_memory_tab_ui(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        fired: list[object] = []
        cooldowns_state = {
            "tracks": [
                {
                    "track_id": "99",
                    "title": "Voyager",
                    "artist": "Daft Punk",
                    "reason": "played",
                    "remaining_seconds": 7200,
                    "ts": 1000.0,
                }
            ],
            "artists": [
                {
                    "artist": "Justice",
                    "reason": "recent_48h",
                    "remaining_seconds": 3600,
                    "ts": 1000.0,
                }
            ],
        }

        cb = _make_noop_callbacks()
        cb.on_dj_persona_change = lambda p: fired.append(("persona", p))
        cb.on_dj_speech_frequency_change = lambda f: fired.append(("freq", f))
        cb.on_get_memory_inspector = lambda slot: {
            "summary": {
                "slot": slot or "noche",
                "top_artists": [("Daft Punk", 4.5)],
                "top_vibes": [("NIGHT DRIVE", 3.2)],
                "top_pillars": [("sesion_inmersiva", 2.1)],
            },
            "cooldowns": cooldowns_state,
        }

        def _unblock_track(tid: str) -> int:
            fired.append(("unblock_track", tid))
            cooldowns_state["tracks"] = [t for t in cooldowns_state["tracks"] if t["track_id"] != tid]
            return 1

        cb.on_unblock_track = _unblock_track
        cb.on_get_settings_snapshot = lambda: {
            "dj_persona": "energetic",
            "dj_speech_frequency": "every_3_tracks",
        }

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.show()
            sv = win.settings_view
            sv.refresh_from_snapshot()
            self.assertEqual(sv.cmb_dj_persona.currentData(), "energetic")
            self.assertEqual(sv.cmb_dj_speech_freq.currentData(), "every_3_tracks")
            self.assertEqual(fired, [])

            idx_nerd = sv.cmb_dj_persona.findData("music_nerd")
            sv.cmb_dj_persona.setCurrentIndex(idx_nerd)
            self.assertIn(("persona", "music_nerd"), fired)

            sv.select_section("memory")
            self.assertEqual(sv.lst_mem_cooldowns.count(), 2)
            sv.lst_mem_cooldowns.setCurrentRow(0)
            sv.btn_mem_unblock.click()
            self.assertIn(("unblock_track", "99"), fired)
            self.assertEqual(sv.lst_mem_cooldowns.count(), 1)

            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.btn_mem_unblock.text(), i18n.tr("settings.memory_unblock"))
            self.assertEqual(sv.section_buttons["memory"].text(), i18n.tr("settings.tab_memory"))
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.section_buttons["memory"].text(), i18n.tr("settings.tab_memory"))
        finally:
            i18n.set_language("es")
            win.close()

    def test_dash_mpd_ram_preload_rewrite_range_cancel_and_fallback(self) -> None:
        import urllib.error
        import urllib.request
        import xml.etree.ElementTree as ET
        from tidal_engine import StreamInfo
        from track_preloader import (
            InMemoryStreamBridge,
            NextTrackPreloader,
            parse_dash_manifest,
            rewrite_dash_manifest_urls,
        )

        mpd_template = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT20S">'
            '  <Period id="0">'
            '    <AdaptationSet id="0" contentType="audio" mimeType="audio/flac">'
            '      <Representation id="0" codecs="flac" bandwidth="1411200" audioSamplingRate="96000">'
            '        <SegmentTemplate timescale="96000" startNumber="1"'
            '          initialization="https://cdn.example.invalid/dash/init.mp4"'
            '          media="https://cdn.example.invalid/dash/$Number$.mp4">'
            '          <SegmentTimeline>'
            '            <S d="384000" r="3"/>'
            '            <S d="384000"/>'
            '          </SegmentTimeline>'
            '        </SegmentTemplate>'
            '      </Representation>'
            '    </AdaptationSet>'
            '  </Period>'
            '</MPD>'
        )
        seg_payloads = {
            "https://cdn.example.invalid/dash/init.mp4": b"INIT" + b"\x01" * 4092,
            "https://cdn.example.invalid/dash/1.mp4": b"SEG1" + b"\x02" * 8188,
            "https://cdn.example.invalid/dash/2.mp4": b"SEG2" + b"\x03" * 8188,
            "https://cdn.example.invalid/dash/3.mp4": b"SEG3" + b"\x04" * 8188,
            "https://cdn.example.invalid/dash/4.mp4": b"SEG4" + b"\x05" * 8188,
            "https://cdn.example.invalid/dash/5.mp4": b"SEG5" + b"\x06" * 8188,
        }

        class _FakeDashResp:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self.status_code = 200
                self.headers = {"Content-Type": "audio/mp4", "Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size: int = 65536):
                for off in range(0, len(self._data), chunk_size):
                    yield self._data[off : off + chunk_size]

        def _fake_get(url: str, headers=None, stream=True, timeout=None):
            return _FakeDashResp(seg_payloads[url])

        # XML inválido, DOCTYPE/ENTITY y r="-1" deben rechazarse con fallback limpio
        self.assertIsNone(parse_dash_manifest("<MPD><broken"))
        self.assertIsNone(parse_dash_manifest('<!DOCTYPE foo [<!ENTITY xxe "bar">]><MPD/>'))
        self.assertIsNone(
            parse_dash_manifest(
                '<MPD><Period><AdaptationSet contentType="audio"><Representation id="0">'
                '<SegmentTemplate timescale="48000" initialization="https://a/i.mp4" media="https://a/$Number$.mp4">'
                '<SegmentTimeline><S d="48000" r="-1"/></SegmentTimeline>'
                '</SegmentTemplate></Representation></AdaptationSet></Period></MPD>'
            )
        )

        # SegmentList + BaseURL
        mpd_list = (
            '<MPD><BaseURL>https://cdn.example.invalid/list/</BaseURL>'
            '<Period><AdaptationSet contentType="audio"><Representation id="0">'
            '<SegmentList timescale="48000" duration="192000">'
            '<Initialization sourceURL="init.mp4"/>'
            '<SegmentURL media="s1.mp4"/><SegmentURL media="s2.mp4"/>'
            '</SegmentList></Representation></AdaptationSet></Period></MPD>'
        )
        list_plan = parse_dash_manifest(mpd_list, target_seconds=4.0)
        self.assertIsNotNone(list_plan)
        assert list_plan is not None
        self.assertEqual(list_plan.init_url, "https://cdn.example.invalid/list/init.mp4")
        self.assertEqual(list_plan.all_media_urls[1], "https://cdn.example.invalid/list/s2.mp4")
        rewritten_list = rewrite_dash_manifest_urls(
            mpd_list, list_plan, {"init": "http://127.0.0.1:9999/dash/t/init", "seg_0": "http://127.0.0.1:9999/dash/t/seg_0"}
        )
        self.assertIsNotNone(rewritten_list)
        assert rewritten_list is not None
        self.assertIn("http://127.0.0.1:9999/dash/t/init", rewritten_list)
        self.assertIn("http://127.0.0.1:9999/dash/t/seg_0", rewritten_list)
        self.assertIn("<BaseURL>https://cdn.example.invalid/list/</BaseURL>", rewritten_list)
        self.assertIn('media="s2.mp4"', rewritten_list)

        track = TrackMetadata(901, "HiRes Track", "Artist", "Album", 20, None, audio_quality="HI_RES_LOSSLESS")
        stream = StreamInfo(
            url="data:application/dash+xml;base64,AAAA",
            is_dash=True,
            manifest_xml=mpd_template,
            mime_type="application/dash+xml",
            audio_quality="HI_RES_LOSSLESS",
            bit_depth=24,
            sample_rate=96000,
            metadata=track,
        )

        # Cap de RAM estricto: init (4KB) + seg_0 (8KB) + seg_1 (8KB) = 20KB <= 64KB,
        # usar max_bytes mínimo permitido (64KB) y verificar que ningún segmento parcial se almacene
        with tempfile.TemporaryDirectory() as tmp:
            before_files = set(Path(tmp).rglob("*"))
            preloader = NextTrackPreloader(
                stream_resolver=lambda _tid: stream,
                quality_getter=lambda: "HI_RES_LOSSLESS",
                delay_seconds=0.0,
                target_seconds=10.0,
                max_bytes=64 * 1024,
            )
            bridge = InMemoryStreamBridge()
            try:
                with patch("track_preloader.requests.get", side_effect=_fake_get):
                    preloader.schedule(track)
                    self.assertTrue(_wait_until(self._app, lambda: preloader.get_stats()["state"] == "ready"))
                    stats = preloader.get_stats()
                    expected_bytes = 4096 + 3 * 8192
                    self.assertEqual(stats["size_bytes"], expected_bytes)
                    self.assertEqual(set(Path(tmp).rglob("*")), before_files)

                    entry = preloader.consume(901, quality="HI_RES_LOSSLESS")
                    self.assertIsNotNone(entry)
                    assert entry is not None
                    rewritten_xml = bridge.register_dash(entry)
                    self.assertIsNotNone(rewritten_xml)
                    assert rewritten_xml is not None
                    self.assertIsNone(entry.dash_plan)

                    # Validar que solo init + seg_0..2 apuntan a 127.0.0.1 y los restantes siguen en TIDAL
                    root = ET.fromstring(rewritten_xml)
                    ns = {"d": "urn:mpeg:dash:schema:mpd:2011"}
                    init_el = root.find(".//d:Initialization", ns)
                    seg_els = root.findall(".//d:SegmentURL", ns)
                    self.assertIsNotNone(init_el)
                    assert init_el is not None
                    init_loop_url = init_el.attrib["sourceURL"]
                    self.assertTrue(init_loop_url.startswith("http://127.0.0.1:"))
                    self.assertEqual(len(seg_els), 5)
                    self.assertTrue(seg_els[0].attrib["media"].startswith("http://127.0.0.1:"))
                    self.assertTrue(seg_els[2].attrib["media"].startswith("http://127.0.0.1:"))
                    self.assertEqual(seg_els[3].attrib["media"], "https://cdn.example.invalid/dash/4.mp4")
                    self.assertEqual(seg_els[4].attrib["media"], "https://cdn.example.invalid/dash/5.mp4")

                    # Servir segmento completo y con Range 206
                    with urllib.request.urlopen(init_loop_url, timeout=5) as resp:
                        self.assertEqual(resp.read(), seg_payloads["https://cdn.example.invalid/dash/init.mp4"])
                    req = urllib.request.Request(seg_els[0].attrib["media"], headers={"Range": "bytes=0-3"})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 206)
                        self.assertEqual(resp.read(), b"SEG1")

                    # Safeguard 2: clear_active() libera de inmediato todos los bytes DASH en RAM
                    bridge.clear_active()
                    self.assertEqual(entry.size_bytes, 0)
                    self.assertIsNone(entry.dash_segments)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(init_loop_url, timeout=5)
                    self.assertEqual(ctx.exception.code, 404)

                # Cancelación vía cancel_ev aborta sin almacenar segmentos
                cancel_ev = threading.Event()
                cancel_ev.set()
                plan_c, segs_c = preloader._download_dash_segments_ram(mpd_template, gen=preloader._generation, cancel_ev=cancel_ev)
                self.assertIsNone(plan_c)
                self.assertIsNone(segs_c)
            finally:
                preloader.close()
                bridge.close()

    def test_phase2_audio_tab_replaygain_fade_blocked_signals_and_i18n(self) -> None:
        from ui_qt.main_window import TidalFastQtWindow

        # Paridad exacta de claves ES/EN en i18n.py
        es_keys = set(i18n.TRANSLATIONS["es"].keys())
        en_keys = set(i18n.TRANSLATIONS["en"].keys())
        self.assertEqual(es_keys, en_keys)

        fired: list[object] = []
        cb = _make_noop_callbacks()
        cb.on_replaygain_change = lambda m: fired.append(("rg", m))
        cb.on_transition_fade_change = lambda ms: fired.append(("fade", ms))
        cb.on_wasapi_exclusive_toggle = lambda ex: fired.append(("excl", ex))
        cb.on_get_settings_snapshot = lambda: {
            "audio_device": "auto",
            "wasapi_exclusive": True,
            "replaygain_mode": "album",
            "transition_fade_ms": 500,
        }

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.show()
            sv = win.settings_view
            # refresh_from_snapshot sincroniza con _blocked_signals sin disparar callbacks
            sv.refresh_from_snapshot()
            self.assertEqual(sv.cmb_replaygain.currentData(), "album")
            self.assertEqual(sv.cmb_transition_fade.currentData(), 500)
            self.assertTrue(sv.chk_wasapi.isChecked())
            self.assertFalse(sv.lbl_replaygain_status.isHidden())
            self.assertEqual(sv.lbl_replaygain_status.text(), i18n.tr("settings.replaygain_exclusive_active"))
            self.assertEqual(fired, [])

            # Al salir de WASAPI Exclusivo, el aviso de bypass se oculta
            win.set_audio_output_state("auto", False)
            self._app.processEvents()
            self.assertTrue(sv.lbl_replaygain_status.isHidden())
            self.assertEqual(fired, [])

            # Cambios de usuario sí emiten callbacks
            sv.cmb_replaygain.setCurrentIndex(sv.cmb_replaygain.findData("track"))
            sv.cmb_transition_fade.setCurrentIndex(sv.cmb_transition_fade.findData(1000))
            self.assertIn(("rg", "track"), fired)
            self.assertIn(("fade", 1000), fired)

            # Retraducción en vivo ES <-> EN
            win.set_audio_output_state("auto", True)
            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.lbl_replaygain.text(), i18n.tr("settings.replaygain_label"))
            self.assertEqual(sv.lbl_transition_fade.text(), i18n.tr("settings.transition_fade_label"))
            self.assertEqual(sv.lbl_replaygain_status.text(), i18n.tr("settings.replaygain_exclusive_active"))
            self.assertEqual(sv.cmb_replaygain.currentData(), "track")
            self.assertEqual(sv.cmb_transition_fade.currentData(), 1000)

            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.lbl_replaygain.text(), i18n.tr("settings.replaygain_label"))
            self.assertEqual(sv.lbl_transition_fade.text(), i18n.tr("settings.transition_fade_label"))
        finally:
            i18n.set_language("es")
            win.close()

    def test_phase3_integrations_tab_blocked_signals_lyrics_panel_and_i18n(self) -> None:
        from lyrics_service import LyricLine, LyricsResult
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.settings_view_qt import SETTINGS_SECTIONS

        es_keys = set(i18n.TRANSLATIONS["es"].keys())
        en_keys = set(i18n.TRANSLATIONS["en"].keys())
        self.assertEqual(es_keys, en_keys)

        fired: list[object] = []
        cb = _make_noop_callbacks()
        cb.on_discord_rpc_toggle = lambda b: fired.append(("discord", b))
        cb.on_scrobble_listenbrainz_toggle = lambda b: fired.append(("lb", b))
        cb.on_scrobble_lastfm_toggle = lambda b: fired.append(("lfm", b))
        cb.on_lyrics_panel_toggled = lambda b: fired.append(("lyrics", b))
        cb.on_get_settings_snapshot = lambda: {
            "discord_rpc_enabled": True,
            "scrobble_listenbrainz_enabled": False,
            "scrobble_lastfm_enabled": True,
            "discord_client_id": "12345",
            "listenbrainz_token": "",
            "lastfm_api_key": "abc",
            "lastfm_api_secret": "def",
            "lastfm_session_key": "ghi",
        }

        win = TidalFastQtWindow(skin_manager=SkinManager(), callbacks=cb, enable_tray=False)
        try:
            win.show()
            # Sidebar retains strictly 5 navigation buttons
            self.assertEqual(len(win.nav_buttons), 5)
            # Integrations tab is registered in SETTINGS_SECTIONS
            self.assertIn("integrations", [sid for sid, _ in SETTINGS_SECTIONS])
            sv = win.settings_view
            sv.select_section("integrations", refresh=True)
            self._app.processEvents()

            # Synced via _blocked_signals without spurious callbacks
            self.assertTrue(sv.chk_discord_rpc.isChecked())
            self.assertFalse(sv.chk_scrobble_lb.isChecked())
            self.assertTrue(sv.chk_scrobble_lfm.isChecked())
            self.assertEqual(sv.txt_lb_token.echoMode(), QLineEdit.EchoMode.Password)
            self.assertEqual(sv.txt_lfm_api_secret.echoMode(), QLineEdit.EchoMode.Password)
            self.assertEqual(fired, [])

            # User toggles emit callbacks
            sv.chk_scrobble_lb.setChecked(True)
            self.assertIn(("lb", True), fired)

            # Lyrics panel starts hidden and responds to toggle + position highlighting
            self.assertFalse(win.lyrics_panel.isVisible())
            self.assertFalse(win.dj_console.btn_lyrics.isChecked())
            win._on_nav_click("ai_dj")
            win.dj_console.btn_lyrics.setChecked(True)
            self._app.processEvents()
            self.assertTrue(win.lyrics_panel.isVisible())
            self.assertIn(("lyrics", True), fired)

            res = LyricsResult(
                status="found",
                lines=(LyricLine(5.0, "Line 1"), LyricLine(12.0, "Line 2")),
            )
            win.lyrics_panel.apply_result(res)
            self.assertEqual(win.lyrics_panel.update_position(2.0), -1)
            self.assertEqual(win.lyrics_panel.update_position(6.0), 0)
            self.assertEqual(win.lyrics_panel.update_position(15.0), 1)

            # MINI <-> FULL keeps btn_lyrics, panel visibility, and controller callback in sync
            fired.clear()
            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            self.assertEqual(win._mode, "mini")
            self.assertFalse(win.lyrics_panel.isVisible())
            self.assertIn(("lyrics", False), fired)

            # Returning MINI -> FULL restores the checked panel & notifies controller
            fired.clear()
            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            self.assertEqual(win._mode, "full")
            self.assertTrue(win.dj_console.btn_lyrics.isChecked())
            self.assertTrue(win.lyrics_panel.isVisible())
            self.assertIn(("lyrics", True), fired)

            # Toggling btn_lyrics from False -> True while in MINI resets checked state & stays hidden
            win.dj_console.btn_lyrics.setChecked(False)
            self._app.processEvents()
            win._toggle_full_mini(notify=False)
            self._app.processEvents()
            fired.clear()
            win.dj_console.btn_lyrics.setChecked(True)
            self._app.processEvents()
            self.assertFalse(win.dj_console.btn_lyrics.isChecked())
            self.assertFalse(win.lyrics_panel.isVisible())
            self.assertIn(("lyrics", False), fired)
            win._toggle_full_mini(notify=False)
            self._app.processEvents()

            # Retranslate ES <-> EN cleanly
            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.gb_int_discord.title(), i18n.tr("settings.int_discord_group"))
            self.assertEqual(win.lyrics_panel.lbl_title.text(), i18n.tr("lyrics.title"))
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.gb_int_discord.title(), i18n.tr("settings.int_discord_group"))
            self.assertEqual(win.lyrics_panel.lbl_title.text(), i18n.tr("lyrics.title"))
        finally:
            i18n.set_language("es")
            win.close()

    def test_stage_visualizer_live_fft_decay_and_offscreen_gl_fallback(self) -> None:
        import math
        from unittest.mock import MagicMock, patch

        import i18n
        from skin_manager import SkinManager
        from ui_qt.main_window import TidalFastQtWindow
        from ui_qt.widgets_qt import StageVisualizerWidget

        skin = SkinManager().active_skin
        stage = StageVisualizerWidget(skin, live_fft_enabled=True, gpu_shader_enabled=True)
        try:
            # In offscreen mode QOpenGLWidget creation must be skipped cleanly.
            self.assertFalse(stage.is_using_gpu_shader())
            self.assertIsNone(stage._gl_canvas)

            # Toggling GPU shader off tears down any active GL canvas cleanly.
            fake_canvas = MagicMock()
            stage._gl_canvas = fake_canvas
            stage.set_gpu_shader_enabled(False)
            self.assertIsNone(stage._gl_canvas)
            fake_canvas.cleanup_gl.assert_called_once()
            fake_canvas.hide.assert_called_once()
            fake_canvas.setParent.assert_called_once_with(None)
            fake_canvas.deleteLater.assert_called_once()

            stage.set_live_fft_enabled(True)
            stage.set_playback(dj_state="playing", is_paused=False, position=5.0)
            stage.show()
            self._app.processEvents()

            # Feed live bands including NaN / negative / > 1.0 values.
            stage.set_spectrum_bands([0.9, math.nan, -0.4, 2.0] + [0.5] * 10)
            stage._last_tick_mono = 10.0
            with patch("ui_qt.widgets_qt.time.monotonic", return_value=10.033):
                stage._tick()
            self.assertTrue(stage.is_using_live_fft())
            self.assertGreater(stage._levels[0], 0.3)
            self.assertEqual(stage._levels[1], 0.0)
            self.assertEqual(stage._levels[2], 0.0)
            self.assertLessEqual(stage._levels[3], 1.0)
            self.assertTrue(all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in stage._levels))

            # Pause decays levels to zero and stops timer cleanly.
            stage.set_playback(dj_state="paused", is_paused=True, position=5.0)
            self.assertFalse(stage.is_using_live_fft())
            t = 10.033
            for _ in range(90):
                t += 0.05
                with patch("ui_qt.widgets_qt.time.monotonic", return_value=t):
                    stage._tick()
            self.assertTrue(all(v == 0.0 for v in stage._levels))
            self.assertTrue(all(v == 0.0 for v in stage._peaks))
            self.assertFalse(stage._timer.isActive())

            # Provider fallback returns None without crashing.
            stage.set_spectrum_bands(None)
            stage.set_spectrum_provider(lambda _n: None)
            stage.set_playback(dj_state="playing", is_paused=False, position=6.0)
            with patch("ui_qt.widgets_qt.time.monotonic", return_value=t + 0.02):
                stage._tick()
            self.assertFalse(stage.is_using_live_fft())

            # Hidden window stops timer immediately.
            stage.set_window_visible(False)
            self.assertFalse(stage._timer.isActive())
        finally:
            stage._timer.stop()
            stage.close()

        # Verify Appearance tab checkboxes sync with _blocked_signals and retranslate ES/EN.
        fired: list[tuple[str, bool]] = []
        cb = _make_noop_callbacks()
        cb.on_visualizer_live_fft_change = lambda val: fired.append(("fft", val))
        cb.on_visualizer_gpu_shader_change = lambda val: fired.append(("gpu", val))
        win = TidalFastQtWindow(
            SkinManager(),
            cb,
            initial_visualizer_live_fft=True,
            initial_visualizer_gpu_shader=False,
            enable_tray=False,
        )
        try:
            sv = win.settings_view
            self.assertTrue(sv.chk_visualizer_live_fft.isChecked())
            self.assertFalse(sv.chk_visualizer_gpu_shader.isChecked())
            sv.refresh_from_snapshot({"visualizer_live_fft": False, "visualizer_gpu_shader": True})
            self.assertFalse(sv.chk_visualizer_live_fft.isChecked())
            self.assertTrue(sv.chk_visualizer_gpu_shader.isChecked())
            self.assertEqual(fired, [])

            sv.chk_visualizer_live_fft.setChecked(True)
            sv.chk_visualizer_gpu_shader.setChecked(False)
            self.assertEqual(fired, [("fft", True), ("gpu", False)])
            self.assertFalse(win.dj_console.stage.is_using_gpu_shader())

            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.gb_visualizer.title(), i18n.tr("settings.visualizer_group"))
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.gb_visualizer.title(), i18n.tr("settings.visualizer_group"))
        finally:
            i18n.set_language("es")
            win.close()

    def test_settings_retranslate_device_label_and_mnemonic_escaping(self) -> None:
        import i18n
        from skin_manager import SkinManager
        from ui_qt.main_window import TidalFastQtWindow

        device_calls: list[str] = []
        cb = _make_noop_callbacks()
        # Simulate a hardcoded Spanish label coming back from an audio device callback.
        cb.on_list_audio_devices = lambda: [
            ("auto", "Automático (Sistema · WASAPI)"),
            ("wasapi/dac", "USB DAC"),
        ]
        cb.on_audio_device_change = lambda dev_id: device_calls.append(dev_id)

        win = TidalFastQtWindow(
            SkinManager(),
            cb,
            initial_language="en",
            initial_audio_device="auto",
            enable_tray=False,
        )
        try:
            sv = win.settings_view
            sv._populate_devices("auto")
            self._app.processEvents()

            # Initial English state: localized default device text & escaped '&&' mnemonics.
            self.assertEqual(sv.cmb_device.itemData(0), "auto")
            self.assertEqual(sv.cmb_device.itemText(0), "Automatic (System · WASAPI)")
            self.assertEqual(sv.cmb_device.currentIndex(), 0)
            self.assertEqual(sv.section_buttons["account"].text(), "Account && Credentials")
            self.assertEqual(sv.section_buttons["audio"].text(), "Sound && EQ")
            self.assertEqual(sv.gb_out.title(), "Streaming Quality && WASAPI Output")
            self.assertEqual(sv.gb_dj.title(), "AI DJ Mix && Voice")
            self.assertEqual(sv.gb_rpg.title(), "RPG Stats && Long-Term Memory")
            self.assertEqual(sv.gb_bg.title(), "Background Image && Live Opacity")
            self.assertEqual(sv.gb_voices_persona.title(), "DJ Persona && Speech Frequency")
            self.assertEqual(sv.gb_mem_summary.title(), "Affinities && Time-Slot Summary")
            self.assertEqual(sv.gb_mem_io.title(), "JSON Backup && Import")

            # Switching to ES and back to EN updates default device text without losing data or firing callbacks.
            win.set_language("es", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.cmb_device.itemData(0), "auto")
            self.assertEqual(sv.cmb_device.itemText(0), "Automático (Sistema · WASAPI)")
            self.assertEqual(sv.cmb_device.currentIndex(), 0)
            self.assertEqual(sv.cmb_device.itemText(1), "USB DAC")
            self.assertEqual(sv.cmb_device.itemData(1), "wasapi/dac")

            win.set_language("en", notify=False)
            self._app.processEvents()
            self.assertEqual(sv.cmb_device.itemData(0), "auto")
            self.assertEqual(sv.cmb_device.itemText(0), "Automatic (System · WASAPI)")
            self.assertEqual(sv.cmb_device.currentIndex(), 0)
            self.assertEqual(device_calls, [])
        finally:
            i18n.set_language("es")
            win.close()


def i18n_qt_horiz():
    from PySide6.QtCore import Qt

    return Qt.Orientation.Horizontal


if __name__ == "__main__":
    unittest.main()
