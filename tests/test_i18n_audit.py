"""Pruebas de auditoría i18n: paridad ES/EN, claves internas localizadas y retranslate_ui() en vivo."""

from __future__ import annotations

import os
import re
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import audio_engine
import i18n
from dj_brain import CURATION_PILLARS
from skin_manager import SkinManager
from ui.callbacks import DesktopCallbacks
from ui_qt.main_window import TidalFastQtWindow


def _make_memory_callbacks(memory_payload: dict) -> DesktopCallbacks:
    noop = lambda *_a, **_kw: None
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
        on_get_memory_inspector=lambda _slot=None: memory_payload,
    )


class TestI18nAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._orig_lang = i18n.get_language()
        self.addCleanup(lambda: i18n.set_language(self._orig_lang))

    def test_dictionary_parity_placeholders_and_no_spanish_in_en(self) -> None:
        es = i18n.TRANSLATIONS["es"]
        en = i18n.TRANSLATIONS["en"]
        self.assertEqual(set(es), set(en))

        ph_re = re.compile(r"\{([a-zA-Z0-9_]+)\}")
        for key in sorted(es):
            self.assertEqual(
                set(ph_re.findall(es[key])),
                set(ph_re.findall(en[key])),
                f"Placeholder mismatch for {key}",
            )

        es_chars = re.compile(r"[áéíóúÁÉÍÓÚñÑ¿¡]")
        es_words = re.compile(
            r"\b(pista|pistas|canción|canciones|artista|artistas|álbum|álbumes|"
            r"sesión|configuración|activar|desactivar|cargar|guardar|borrar|"
            r"buscar|reproducir|siguiente|anterior|detener|pausa|no se pudo|"
            r"no hay|cargando|abriendo|conectando|desconocido|selecciona|pulsa)\b",
            re.I,
        )
        for key, val in sorted(en.items()):
            self.assertIsNone(es_chars.search(val), f"Spanish diacritic in EN key {key}: {val!r}")
            self.assertIsNone(es_words.search(val), f"Spanish word in EN key {key}: {val!r}")

    def test_pillar_cooldown_home_and_audio_localizers(self) -> None:
        for pillar in (*CURATION_PILLARS, "pedido_usuario", "vibe_fijada"):
            es_lbl = i18n.localize_pillar(pillar, lang="es")
            en_lbl = i18n.localize_pillar(pillar, lang="en")
            self.assertNotIn("_", es_lbl)
            self.assertNotIn("_", en_lbl)
            self.assertNotEqual(es_lbl.lower(), pillar)
            self.assertNotEqual(en_lbl.lower(), pillar)
        self.assertEqual(i18n.localize_pillar("custom_new_pillar", lang="en"), "Custom New Pillar")
        self.assertEqual(i18n.localize_pillar("", lang="en"), "-")

        for reason in ("played", "skipped", "recent_48h", "recent_50_window"):
            es_r = i18n.localize_cooldown_reason(reason, lang="es")
            en_r = i18n.localize_cooldown_reason(reason, lang="en")
            self.assertNotIn("_", es_r)
            self.assertNotIn("_", en_r)
        self.assertEqual(i18n.localize_cooldown_reason("manual_ban", lang="en"), "Manual Ban")

        self.assertEqual(
            i18n.localize_home_title("Mixes y radios personalizadas", lang="en"),
            "Custom mixes and radios",
        )
        self.assertEqual(
            i18n.localize_home_title("Álbumes que te encantarán", lang="en"),
            "Albums you'll love",
        )

        i18n.set_language("en")
        msg_en = audio_engine._build_missing_mpv_message(RuntimeError("missing"))
        self.assertNotIn("No se encontró", msg_en)
        self.assertNotIn("No se pudo cargar", msg_en)

        i18n.set_language("es")
        msg_es = audio_engine._build_missing_mpv_message(RuntimeError("missing"))
        self.assertTrue("No se encontró" in msg_es or "No se pudo cargar" in msg_es)

    def test_live_retranslate_memory_detail_collection_and_center_message(self) -> None:
        payload = {
            "summary": {
                "slot": "noche",
                "top_artists": [("Daft Punk", 10.0)],
                "top_vibes": [("Synthwave", 8.0)],
                "top_pillars": [("pedido_usuario", 9.0), ("atmosfera_chill", 7.0)],
            },
            "cooldowns": {
                "tracks": [{"track_id": "1", "artist": "Daft Punk", "title": "One More Time", "reason": "played", "remaining_seconds": 7200}],
                "artists": [{"artist": "M83", "reason": "recent_48h", "remaining_seconds": 3600}],
            },
        }
        i18n.set_language("es")
        win = TidalFastQtWindow(SkinManager(), _make_memory_callbacks(payload), enable_tray=False)
        self.addCleanup(win.close)
        self._app.processEvents()

        sv = win.settings_view
        sv.refresh_memory_panel()
        self.assertIn("Pedido del usuario", sv.lbl_mem_summary.text())
        self.assertIn("Atmósfera chill", sv.lbl_mem_summary.text())
        self.assertIn("Reproducida", sv.lst_mem_cooldowns.item(0).text())
        self.assertIn("Reciente (48h)", sv.lst_mem_cooldowns.item(1).text())

        # Trigger transient "select first" message in ES, then switch live to EN
        sv.lst_mem_cooldowns.setCurrentRow(-1)
        sv._unblock_selected_cooldown()
        self.assertIn("Selecciona", sv.lbl_mem_cooldown_status.text())

        # Show detail (album with year), collection title, and center message in ES
        win.show_track_collection_view("Discovery", i18n.tr("detail.album_sub", artist="Daft Punk") + " · 2001", [])
        win.show_cards_collection_view(i18n.tr("collection.albums_title"), "albums", [])
        win.show_center_message(i18n.tr("home.connecting"))
        self._app.processEvents()

        # Switch live to EN and verify every dynamic panel updates without reopening
        win.set_language("en", notify=False)
        self._app.processEvents()

        self.assertIn("User request", sv.lbl_mem_summary.text())
        self.assertIn("Chill atmosphere", sv.lbl_mem_summary.text())
        self.assertNotIn("pedido_usuario", sv.lbl_mem_summary.text())
        self.assertNotIn("atmosfera_chill", sv.lbl_mem_summary.text())
        self.assertIn("Played", sv.lst_mem_cooldowns.item(0).text())
        self.assertIn("Recent (48h)", sv.lst_mem_cooldowns.item(1).text())
        self.assertIn("Select a track", sv.lbl_mem_cooldown_status.text())
        self.assertIn("Album · Daft Punk · 2001", win.det_sub_lbl.text())
        self.assertEqual(win.col_title_lbl.text(), "Your Favorite Albums (0)")
        self.assertEqual(win.msg_label.text(), i18n.tr("home.connecting", lang="en"))


if __name__ == "__main__":
    unittest.main()
