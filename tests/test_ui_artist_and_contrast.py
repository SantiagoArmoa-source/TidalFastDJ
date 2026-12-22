"""Pruebas headless para contraste de tracklist, discografía de artista y navegación clickeable."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from skin_manager import SkinManager
from tidal_engine import AlbumSummary, ArtistSummary, TidalEngine, TrackMetadata
from ui.callbacks import DesktopCallbacks
from ui_qt.main_window import TidalFastQtWindow
from ui_qt.theme_qss import build_stylesheet


def _make_dummy_callbacks(**overrides) -> DesktopCallbacks:
    noop = lambda *_a, **_kw: None
    defaults = dict(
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
    defaults.update(overrides)
    return DesktopCallbacks(**defaults)


class TestArtistAndContrastImprovements(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _create_window(self, **cb_overrides) -> TidalFastQtWindow:
        sm = SkinManager()
        win = TidalFastQtWindow(sm, _make_dummy_callbacks(**cb_overrides), enable_tray=False)
        self._app.processEvents()
        self.addCleanup(win.close)
        return win

    def test_theme_qss_tracklist_alpha_contrast_and_clickable_artist_rule(self) -> None:
        sm = SkinManager()
        for meta in sm.list_skins():
            skin = sm.select_skin(meta.skin_id)
            qss = build_stylesheet(skin)
            self.assertIn("QTableView {", qss)
            self.assertIn("background-color: #C7", qss)
            self.assertIn("alternate-background-color: #DB", qss)
            self.assertIn("QTableView::item:hover {", qss)
            self.assertIn("background-color: #E6", qss)
            self.assertIn("QTableView::item:selected, QTableView::item:selected:active {", qss)
            self.assertIn('#ClickableArtistLabel[clickable="true"]:hover {', qss)
            self.assertIn("text-decoration: underline;", qss)

    def test_tidal_engine_artist_id_extraction_and_artist_albums_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tf_art_") as tmp:
            class _FakeArtistObj:
                def __init__(self, aid: int) -> None:
                    self.id = aid
                    self.name = "Daft Punk"

                def get_albums(self, limit: int = 30):
                    return [
                        SimpleNamespace(id=101, name="Discovery", artist=SimpleNamespace(name="Daft Punk"), num_tracks=14, year=2001, audio_quality="LOSSLESS", image=lambda _d: "https://img/101"),
                        SimpleNamespace(id=102, name="RAM", artist=SimpleNamespace(name="Daft Punk"), num_tracks=13, year=2013, audio_quality="HI_RES_LOSSLESS", image=lambda _d: "https://img/102"),
                    ]

                def get_ep_singles(self, limit: int = 30):
                    return [
                        SimpleNamespace(id=102, name="RAM", artist=SimpleNamespace(name="Daft Punk"), num_tracks=13, year=2013, audio_quality="HI_RES_LOSSLESS", image=lambda _d: "https://img/102"),
                        SimpleNamespace(id=103, name="Get Lucky (Single)", artist=SimpleNamespace(name="Daft Punk"), num_tracks=1, year=2013, audio_quality="LOSSLESS", image=lambda _d: "https://img/103"),
                    ]

            class _FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.session_id = "sid"
                    self.token_type = "Bearer"
                    self.access_token = "tok"
                    self.refresh_token = "ref"
                    self.expiry_time = None
                    self.user = SimpleNamespace(id=1)

                def check_login(self) -> bool:
                    return True

                def artist(self, aid: int):
                    return _FakeArtistObj(aid)

                def search(self, query: str, models=None, limit: int = 3):
                    return {"artists": [SimpleNamespace(id=505, name=query, image=lambda _d: None)]}

            with patch("tidal_engine.tidalapi.Session", _FakeSession):
                eng = TidalEngine(session_file=Path(tmp) / "session.json")
                eng._authenticated = True

                # _extract_metadata: primary artist.id and fallback to artists[0].id
                trk_primary = SimpleNamespace(
                    id=1,
                    name="One More Time",
                    full_name="One More Time",
                    artist=SimpleNamespace(id=77, name="Daft Punk"),
                    artists=[SimpleNamespace(id=77, name="Daft Punk"), SimpleNamespace(id=88, name="Romanthony")],
                    album=SimpleNamespace(name="Discovery", image=lambda _d: None),
                    duration=320,
                    audio_quality="LOSSLESS",
                    explicit=False,
                )
                meta1 = eng._extract_metadata(trk_primary)
                self.assertEqual(meta1.artist_id, 77)

                trk_fallback = SimpleNamespace(
                    id=2,
                    name="Collab",
                    full_name="Collab",
                    artist=None,
                    artists=[SimpleNamespace(id=99, name="Primary Artist")],
                    album=SimpleNamespace(name="Alb", image=lambda _d: None),
                    duration=200,
                    audio_quality="LOSSLESS",
                    explicit=False,
                )
                meta2 = eng._extract_metadata(trk_fallback)
                self.assertEqual(meta2.artist_id, 99)

                # get_artist_albums returns studio albums only, sorted newest first; get_artist_ep_singles excludes album IDs
                albums = eng.get_artist_albums(77)
                self.assertEqual([a.album_id for a in albums], [102, 101])
                singles = eng.get_artist_ep_singles(77, exclude_album_ids={a.album_id for a in albums})
                self.assertEqual([s.album_id for s in singles], [103])
                # Explicit positive limit still slices
                self.assertEqual([a.album_id for a in eng.get_artist_albums(77, limit=1)], [102])
                # get_artist_discography returns both separated lists
                disc_albums, disc_singles = eng.get_artist_discography(77)
                self.assertEqual([a.album_id for a in disc_albums], [102, 101])
                self.assertEqual([s.album_id for s in disc_singles], [103])

                # resolve_artist_by_name works and handles empty input safely
                resolved = eng.resolve_artist_by_name("Daft Punk")
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(resolved.artist_id, 505)
                self.assertIsNone(eng.resolve_artist_by_name("   "))

    def test_artist_release_pagination_ceiling_missing_method_and_exclude_overlap(self) -> None:
        def _mk_alb(aid: int, year: int = 2020):
            return SimpleNamespace(
                id=aid,
                name=f"Rel {aid}",
                artist=SimpleNamespace(name="Prolific"),
                num_tracks=1,
                year=year,
                audio_quality="LOSSLESS",
                image=lambda _d: f"https://img/{aid}",
            )

        with tempfile.TemporaryDirectory(prefix="tf_pag_") as tmp:
            # Artist with 145 paginated albums, 100%-excluded first singles page + real 2nd page, and >300 ceiling test
            class _PaginatedArtist:
                def __init__(self, aid: int) -> None:
                    self.id = aid
                    self.album_offsets: list[int] = []

                def get_albums(self, limit: int = 100, offset: int = 0):
                    self.album_offsets.append(offset)
                    if self.id == 1:
                        # 145 albums across 2 pages (100 + 45)
                        start = offset + 1
                        end = min(145, offset + limit)
                        return [_mk_alb(i, year=2000 + (i % 25)) for i in range(start, end + 1)]
                    if self.id == 2:
                        # Always returns full 100-item pages -> must stop at ceiling 300
                        return [_mk_alb(offset + i + 1, year=2024) for i in range(limit)]
                    if self.id == 3:
                        # Always repeats the exact same IDs -> must stop after 2nd page
                        return [_mk_alb(i + 1, year=2022) for i in range(limit)]
                    return []

                def get_ep_singles(self, limit: int = 100, offset: int = 0):
                    if self.id == 1:
                        if offset == 0:
                            # First page overlaps 100% with exclude_ids (1..100) -> MUST NOT stop early!
                            return [_mk_alb(i, year=2020) for i in range(1, limit + 1)]
                        if offset == 100:
                            # Second page contains genuinely new singles (501..520)
                            return [_mk_alb(500 + i, year=2025) for i in range(1, 21)]
                    return []

            class _NoOffsetArtist:
                def __init__(self) -> None:
                    self.calls: list[int] = []

                def get_albums(self, limit: int = 100):
                    self.calls.append(limit)
                    return [_mk_alb(700 + i, year=2021) for i in range(5)]

            class _MissingMethodsArtist:
                pass

            class _FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.session_id = "sid"
                    self.token_type = "Bearer"
                    self.access_token = "tok"
                    self.refresh_token = "ref"
                    self.expiry_time = None
                    self.user = SimpleNamespace(id=1)
                    self._cache: dict[int, object] = {}

                def check_login(self) -> bool:
                    return True

                def artist(self, aid: int):
                    if aid == 99:
                        return _MissingMethodsArtist()
                    if aid == 88:
                        if aid not in self._cache:
                            self._cache[aid] = _NoOffsetArtist()
                        return self._cache[aid]
                    if aid not in self._cache:
                        self._cache[aid] = _PaginatedArtist(aid)
                    return self._cache[aid]

            with patch("tidal_engine.tidalapi.Session", _FakeSession):
                eng = TidalEngine(session_file=Path(tmp) / "session.json")
                eng._authenticated = True

                # 145 albums fetched across 2 pages (>30 cap removed)
                albs = eng.get_artist_albums(1)
                self.assertEqual(len(albs), 145)
                self.assertEqual(eng.session._cache[1].album_offsets, [0, 100])

                # First singles page 100% excluded by exclude_album_ids still fetches page 2!
                sngs = eng.get_artist_ep_singles(1, exclude_album_ids=set(range(1, 101)))
                self.assertEqual(len(sngs), 20)
                self.assertEqual(sngs[0].album_id, 501)

                # Safe ceiling 300 stops infinite pagination
                albs_cap = eng.get_artist_albums(2)
                self.assertEqual(len(albs_cap), 300)

                # Repeating raw IDs stop cleanly without looping forever
                albs_rep = eng.get_artist_albums(3)
                self.assertEqual(len(albs_rep), 100)
                self.assertEqual(eng.session._cache[3].album_offsets, [0, 100])

                # Safe fallback when artist method signature does not accept offset
                albs_no_off = eng.get_artist_albums(88)
                self.assertEqual(len(albs_no_off), 5)
                self.assertEqual(eng.session._cache[88].calls, [100])

                # Missing methods return [] cleanly
                self.assertEqual(eng.get_artist_albums(99), [])
                self.assertEqual(eng.get_artist_ep_singles(99), [])

    def test_artist_detail_tabs_album_click_and_reset_on_album_view(self) -> None:
        from i18n import set_language

        opened_albums: list[AlbumSummary] = []
        win = self._create_window(on_open_album=lambda a: opened_albums.append(a))
        orig_lang = set_language("en")
        self.addCleanup(lambda: set_language(orig_lang))
        win.retranslate_ui()

        tracks = [TrackMetadata(1, "Track 1", "Daft Punk", "Discovery", 210, None, artist_id=42)]
        albums = [
            AlbumSummary(album_id=10, title="Discovery", artist="Daft Punk", num_tracks=14, year=2001),
            AlbumSummary(album_id=11, title="Homework", artist="Daft Punk", num_tracks=16, year=1997),
        ]
        singles = [
            AlbumSummary(album_id=20, title="One More Time (Single)", artist="Daft Punk", num_tracks=2, year=2000),
        ]
        win.show_track_collection_view(
            "Daft Punk",
            "Artist · Top tracks",
            tracks,
            albums=albums,
            singles=singles,
            artist_id=42,
        )
        self._app.processEvents()

        self.assertFalse(win.det_tab_top_tracks_btn.isHidden())
        self.assertFalse(win.det_tab_albums_btn.isHidden())
        self.assertFalse(win.det_tab_singles_btn.isHidden())
        self.assertEqual(win.det_tab_top_tracks_btn.text(), "Top Tracks")
        self.assertEqual(win.det_tab_albums_btn.text(), "Albums (2)")
        self.assertEqual(win.det_tab_singles_btn.text(), "Singles & EPs (1)")
        self.assertEqual(win.det_content_stack.currentIndex(), 0)
        self.assertEqual(win.det_albums_model.rowCount(), 2)
        self.assertEqual(win.det_singles_model.rowCount(), 1)

        # Live retranslate ES <-> EN updates all 3 tabs and empty labels
        set_language("es")
        win.retranslate_ui()
        self.assertEqual(win.det_tab_top_tracks_btn.text(), "Top canciones")
        self.assertEqual(win.det_tab_albums_btn.text(), "Álbumes (2)")
        self.assertEqual(win.det_tab_singles_btn.text(), "Singles y EPs (1)")
        self.assertEqual(win.det_singles_empty_lbl.text(), "No se encontraron singles ni EPs para este artista.")
        set_language("en")
        win.retranslate_ui()
        self.assertEqual(win.det_tab_singles_btn.text(), "Singles & EPs (1)")
        self.assertEqual(win.det_singles_empty_lbl.text(), "No singles or EPs found for this artist.")

        # Switch to Albums tab (page 1) and click first album card
        win._switch_detail_tab("albums")
        self._app.processEvents()
        self.assertEqual(win.det_content_stack.currentIndex(), 1)
        win._on_detail_album_clicked(win.det_albums_model.index(0, 0))
        self.assertEqual(len(opened_albums), 1)
        self.assertEqual(opened_albums[0].album_id, 10)

        # Switch to Singles & EPs tab (page 2) and click first single card
        win._switch_detail_tab("singles")
        self._app.processEvents()
        self.assertEqual(win.det_content_stack.currentIndex(), 2)
        win._on_detail_single_clicked(win.det_singles_model.index(0, 0))
        self.assertEqual(len(opened_albums), 2)
        self.assertEqual(opened_albums[1].album_id, 20)

        # Opening a regular album resets det_content_stack back to page 0, hides artist tabs, and clears both models
        win.show_track_collection_view("Discovery", "Album · Daft Punk", tracks)
        self._app.processEvents()
        self.assertEqual(win.det_content_stack.currentIndex(), 0)
        self.assertTrue(win.det_tab_top_tracks_btn.isHidden())
        self.assertTrue(win.det_tab_albums_btn.isHidden())
        self.assertTrue(win.det_tab_singles_btn.isHidden())
        self.assertEqual(win._detail_albums, [])
        self.assertEqual(win._detail_singles, [])
        self.assertEqual(win.det_albums_model.rowCount(), 0)
        self.assertEqual(win.det_singles_model.rowCount(), 0)
        self.assertFalse(win.det_singles_view.isHidden())
        self.assertTrue(win.det_singles_empty_lbl.isHidden())

        # Switching to another artist with empty albums & singles shows empty-state labels and resets to page 0
        win.show_track_collection_view("Rare Artist", "Artist · Top tracks", tracks, albums=[], singles=[], artist_id=99)
        self._app.processEvents()
        self.assertEqual(win.det_content_stack.currentIndex(), 0)
        self.assertEqual(win.det_tab_albums_btn.text(), "Albums")
        self.assertEqual(win.det_tab_singles_btn.text(), "Singles & EPs")
        win._switch_detail_tab("albums")
        self._app.processEvents()
        self.assertTrue(win.det_albums_view.isHidden())
        self.assertFalse(win.det_albums_empty_lbl.isHidden())
        win._switch_detail_tab("singles")
        self._app.processEvents()
        self.assertEqual(win.det_content_stack.currentIndex(), 2)
        self.assertTrue(win.det_singles_view.isHidden())
        self.assertFalse(win.det_singles_empty_lbl.isHidden())

    def test_now_playing_artist_click_idle_and_redundant_reload_guard(self) -> None:
        opened_artists: list[ArtistSummary] = []
        win = self._create_window(on_open_artist=lambda a: opened_artists.append(a))

        # Idle state: not clickable, click is a no-op
        self.assertFalse(win.bb_artist.is_clickable())
        win._on_now_playing_artist_clicked()
        self.assertEqual(opened_artists, [])

        # Track loaded: clickable with artist_id + primary artist fallback
        win.set_track_info("Daft Punk, Pharrell Williams", "Get Lucky", "FLAC", "DISCO", artist_id=777)
        self._app.processEvents()
        self.assertTrue(win.bb_artist.is_clickable())
        self.assertEqual(win.bb_artist.property("clickable"), "true")

        win._on_now_playing_artist_clicked()
        self.assertEqual(len(opened_artists), 1)
        self.assertEqual(opened_artists[0].artist_id, 777)
        self.assertEqual(opened_artists[0].name, "Daft Punk")

        # Simulate artist view loaded for 777 -> clicking again must not trigger redundant reload
        win.show_track_collection_view("Daft Punk", "Artist · Top tracks", [], albums=[], artist_id=777)
        self._app.processEvents()
        win._on_now_playing_artist_clicked()
        self.assertEqual(len(opened_artists), 1)

    def test_track_table_artist_column_click_double_click_and_leave(self) -> None:
        opened_artists: list[ArtistSummary] = []
        played_tracks: list[TrackMetadata] = []
        win = self._create_window(
            on_open_artist=lambda a: opened_artists.append(a),
            on_play_track_from_list=lambda t, _lst, _src: played_tracks.append(t),
        )
        win.resize(1000, 680)
        win.show()
        self._app.processEvents()

        trk = TrackMetadata(501, "Paranoid Android", "Radiohead", "OK Computer", 387, None, artist_id=55)
        win.show_track_collection_view("OK Computer", "Album · Radiohead", [trk])
        self._app.processEvents()

        tv = win.det_tracks_view
        art_idx = win.det_tracks_model.index(0, tv.ARTIST_COL)
        art_rect = tv._artist_text_rect(art_idx)
        self.assertTrue(art_rect.isValid())
        pt = QPointF(art_rect.center())

        # Hover over artist text -> hovered_artist_row == 0 & PointingHandCursor
        move_ev = QMouseEvent(
            QEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
        )
        tv.mouseMoveEvent(move_ev)
        self.assertEqual(tv.hovered_artist_row(), 0)
        self.assertEqual(tv.viewport().cursor().shape(), Qt.CursorShape.PointingHandCursor)

        # Leave clears hover state
        tv.leaveEvent(QEvent(QEvent.Type.Leave))
        self.assertEqual(tv.hovered_artist_row(), -1)

        # Click inside artist text -> opens artist without triggering playback, while row remains selected
        press_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        rel_ev = QMouseEvent(
            QEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
        )
        tv.mousePressEvent(press_ev)
        tv.mouseReleaseEvent(rel_ev)
        self._app.processEvents()
        self.assertEqual(len(opened_artists), 1)
        self.assertEqual(opened_artists[0].artist_id, 55)
        self.assertEqual(opened_artists[0].name, "Radiohead")
        self.assertEqual(played_tracks, [])

        # Double-click inside artist text is consumed and never triggers playback
        dbl_ev = QMouseEvent(
            QEvent.Type.MouseButtonDblClick, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        tv.mouseDoubleClickEvent(dbl_ev)
        self.assertTrue(dbl_ev.isAccepted())
        self.assertEqual(played_tracks, [])

        # Clicking title column triggers playback normally
        title_idx = win.det_tracks_model.index(0, 1)
        tv.clicked.emit(title_idx)
        self.assertEqual(len(played_tracks), 1)
        self.assertEqual(played_tracks[0].track_id, 501)

    def test_multi_artist_extraction_and_elision_no_trailing_separator(self) -> None:
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QFont, QFontMetrics
        from ui_qt.browser_views_qt import compute_artist_segments

        with tempfile.TemporaryDirectory(prefix="tf_multi_") as tmp:
            class _FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.session_id = "sid"
                    self.token_type = "Bearer"
                    self.access_token = "tok"
                    self.refresh_token = "ref"
                    self.expiry_time = None
                    self.user = SimpleNamespace(id=1)

                def check_login(self) -> bool:
                    return True

            with patch("tidal_engine.tidalapi.Session", _FakeSession):
                eng = TidalEngine(session_file=Path(tmp) / "session.json")
                eng._authenticated = True

                # Multi-artist order preserved + deduplicated
                trk_multi = SimpleNamespace(
                    id=10,
                    name="Guess",
                    full_name="Guess",
                    artist=SimpleNamespace(id=1, name="Charli xcx"),
                    artists=[
                        SimpleNamespace(id=1, name="Charli xcx"),
                        SimpleNamespace(id=2, name="Billie Eilish"),
                        SimpleNamespace(id=1, name="Charli xcx"),
                    ],
                    album=SimpleNamespace(name="Brat", image=lambda _d: None),
                    duration=143,
                    audio_quality="LOSSLESS",
                    explicit=False,
                )
                meta_m = eng._extract_metadata(trk_multi)
                self.assertEqual(meta_m.artists, ((1, "Charli xcx"), (2, "Billie Eilish")))

                # Fallback when track.artists is absent
                trk_single = SimpleNamespace(
                    id=11,
                    name="Solo",
                    full_name="Solo",
                    artist=SimpleNamespace(id=7, name="Solo Artist"),
                    artists=[],
                    album=SimpleNamespace(name="Alb", image=lambda _d: None),
                    duration=180,
                    audio_quality="LOSSLESS",
                    explicit=False,
                )
                meta_s = eng._extract_metadata(trk_single)
                self.assertEqual(meta_s.artists, ((7, "Solo Artist"),))

        # Tight rect must elide cleanly and never leave a trailing separator
        font = QFont("Segoe UI", 10)
        fm = QFontMetrics(font)
        tight_w = fm.horizontalAdvance("Charli xcx") + fm.horizontalAdvance(", ") + 2
        segs = compute_artist_segments(((1, "Charli xcx"), (2, "Billie Eilish")), QRect(0, 0, tight_w, 24), font)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0][1], "Charli xcx")
        self.assertIsNone(segs[0][4])

    def test_track_table_multi_artist_segments_separator_and_flat_fallback(self) -> None:
        opened_artists: list[ArtistSummary] = []
        played_tracks: list[TrackMetadata] = []
        win = self._create_window(
            on_open_artist=lambda a: opened_artists.append(a),
            on_play_track_from_list=lambda t, _lst, _src: played_tracks.append(t),
        )
        win.resize(1200, 680)
        win.show()
        self._app.processEvents()

        trk_struct = TrackMetadata(
            601,
            "Guess",
            "Charli xcx, Billie Eilish",
            "Brat",
            143,
            None,
            artist_id=101,
            artists=((101, "Charli xcx"), (202, "Billie Eilish")),
        )
        trk_flat = TrackMetadata(
            602,
            "Flat Collab",
            "Alpha, Beta",
            "Singles",
            180,
            None,
        )
        win.show_track_collection_view("Collabs", "Playlist", [trk_struct, trk_flat])
        self._app.processEvents()

        tv = win.det_tracks_view
        idx0 = win.det_tracks_model.index(0, tv.ARTIST_COL)
        segs0 = tv._artist_segments_for_index(idx0)
        self.assertEqual(len(segs0), 2)
        seg1_pt = QPointF(segs0[0][2].center())
        seg2_pt = QPointF(segs0[1][2].center())
        sep_rect = segs0[1][4]
        self.assertIsNotNone(sep_rect)
        assert sep_rect is not None
        sep_pt = QPointF(sep_rect.center())

        def _move(pt: QPointF) -> None:
            tv.mouseMoveEvent(
                QMouseEvent(QEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            )

        def _click(pt: QPointF) -> None:
            tv.mousePressEvent(
                QMouseEvent(QEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            )
            tv.mouseReleaseEvent(
                QMouseEvent(QEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            )

        # Hover 2nd artist underlines only segment 1
        _move(seg2_pt)
        self.assertEqual(tv.hovered_artist_row(), 0)
        self.assertEqual(tv.hovered_artist_segment(), 1)
        self.assertEqual(tv.viewport().cursor().shape(), Qt.CursorShape.PointingHandCursor)

        # Hover separator clears hover state and cursor
        _move(sep_pt)
        self.assertEqual(tv.hovered_artist_row(), -1)
        self.assertEqual(tv.hovered_artist_segment(), -1)
        self.assertNotEqual(tv.viewport().cursor().shape(), Qt.CursorShape.PointingHandCursor)

        # Click separator does not navigate (reset played_tracks from normal row click)
        _click(sep_pt)
        self.assertEqual(opened_artists, [])
        played_tracks.clear()

        # Click 2nd artist navigates to Billie Eilish (202)
        _click(seg2_pt)
        self.assertEqual(len(opened_artists), 1)
        self.assertEqual((opened_artists[0].artist_id, opened_artists[0].name), (202, "Billie Eilish"))
        self.assertEqual(played_tracks, [])

        # Click 1st artist navigates to Charli xcx (101)
        _click(seg1_pt)
        self.assertEqual(len(opened_artists), 2)
        self.assertEqual((opened_artists[1].artist_id, opened_artists[1].name), (101, "Charli xcx"))

        # Releasing outside resets pressed state without navigating
        tv.mousePressEvent(
            QMouseEvent(QEvent.Type.MouseButtonPress, seg1_pt, seg1_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        )
        tv.mouseReleaseEvent(
            QMouseEvent(QEvent.Type.MouseButtonRelease, sep_pt, sep_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        )
        self.assertEqual(len(opened_artists), 2)
        self.assertEqual(tv._pressed_artist_row, -1)
        self.assertEqual(tv._pressed_artist_seg, -1)
        played_tracks.clear()

        # Double-click on 2nd artist is consumed
        dbl_ev = QMouseEvent(
            QEvent.Type.MouseButtonDblClick, seg2_pt, seg2_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        tv.mouseDoubleClickEvent(dbl_ev)
        self.assertTrue(dbl_ev.isAccepted())
        self.assertEqual(played_tracks, [])

        # Flat string fallback ("Alpha, Beta") navigates with artist_id=0 for resolution
        idx1 = win.det_tracks_model.index(1, tv.ARTIST_COL)
        segs1 = tv._artist_segments_for_index(idx1)
        self.assertEqual(len(segs1), 2)
        _click(QPointF(segs1[1][2].center()))
        self.assertEqual(len(opened_artists), 3)
        self.assertEqual((opened_artists[2].artist_id, opened_artists[2].name), (0, "Beta"))

    def test_now_playing_label_multi_artist_segments_and_separator(self) -> None:
        opened_artists: list[ArtistSummary] = []
        win = self._create_window(on_open_artist=lambda a: opened_artists.append(a))
        win.resize(1500, 680)
        win.show()
        self._app.processEvents()

        lbl = win.bb_artist
        lbl.setMinimumWidth(360)
        self._app.processEvents()
        win.set_track_info(
            "Charli xcx, Billie Eilish",
            "Guess",
            "FLAC",
            "POP",
            artist_id=101,
            artists=((101, "Charli xcx"), (202, "Billie Eilish")),
        )
        self._app.processEvents()

        segs = lbl._segments()
        self.assertEqual(len(segs), 2)
        seg1_pt = QPointF(segs[0][2].center())
        seg2_pt = QPointF(segs[1][2].center())
        sep_rect = segs[1][4]
        self.assertIsNotNone(sep_rect)
        assert sep_rect is not None
        sep_pt = QPointF(sep_rect.center())

        def _move(pt: QPointF) -> None:
            lbl.mouseMoveEvent(
                QMouseEvent(QEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            )

        def _click(pt: QPointF) -> None:
            lbl.mousePressEvent(
                QMouseEvent(QEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            )
            lbl.mouseReleaseEvent(
                QMouseEvent(QEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            )

        _move(seg2_pt)
        self.assertEqual(lbl.hovered_segment_index(), 1)
        self.assertEqual(lbl.cursor().shape(), Qt.CursorShape.PointingHandCursor)

        _move(sep_pt)
        self.assertEqual(lbl.hovered_segment_index(), -1)
        self.assertNotEqual(lbl.cursor().shape(), Qt.CursorShape.PointingHandCursor)

        _click(sep_pt)
        self.assertEqual(opened_artists, [])

        _click(seg2_pt)
        self.assertEqual(len(opened_artists), 1)
        self.assertEqual((opened_artists[0].artist_id, opened_artists[0].name), (202, "Billie Eilish"))

        _click(seg1_pt)
        self.assertEqual(len(opened_artists), 2)
        self.assertEqual((opened_artists[1].artist_id, opened_artists[1].name), (101, "Charli xcx"))

        # Flat string fallback on Now Playing label
        win.set_track_info("Artist One, Artist Two", "Song", "FLAC", "POP")
        self._app.processEvents()
        segs_flat = lbl._segments()
        self.assertEqual(len(segs_flat), 2)
        _click(QPointF(segs_flat[1][2].center()))
        self.assertEqual(len(opened_artists), 3)
        self.assertEqual((opened_artists[2].artist_id, opened_artists[2].name), (0, "Artist Two"))


if __name__ == "__main__":
    unittest.main()
