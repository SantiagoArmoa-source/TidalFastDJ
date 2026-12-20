from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tidal_engine import TidalAuthError, TidalEngine, TrackMetadata


class _FakeTrackObj:
    def __init__(
        self,
        tid: int,
        title: str,
        artist: str,
        engine_ref: TidalEngine | None = None,
    ) -> None:
        self.id = tid
        self.name = title
        self.full_name = title
        self.artist = SimpleNamespace(name=artist)
        self.artists = [self.artist]
        self.album = SimpleNamespace(name="Album", image=lambda _d: "https://img/a.jpg")
        self.duration = 210
        self.audio_quality = "LOSSLESS"
        self.explicit = False
        self._engine_ref = engine_ref

    def get_stream(self):
        if self._engine_ref is not None:
            assert self._engine_ref._quality_lock.locked()
        manifest_json = json.dumps({"urls": ["https://cdn.example/track.flac"]})
        b64 = base64.b64encode(manifest_json.encode("utf-8")).decode("ascii")
        return SimpleNamespace(
            manifest_mime_type="application/vnd.tidal.bts",
            audio_quality="LOSSLESS",
            bit_depth=16,
            sample_rate=44100,
            manifest=b64,
        )


class TidalEngineTests(unittest.TestCase):
    def test_anti_trash_scoring_and_three_pass_resolution(self) -> None:
        candidates = [
            TrackMetadata(1, "Song (Karaoke Version)", "Karaoke Band", "Karaoke Hits", 200, None, "HI_RES_LOSSLESS"),
            TrackMetadata(2, "Song - Sped Up", "Nightcore Remix", "Sped Up", 140, None, "LOSSLESS"),
            TrackMetadata(3, "Song", "Real Artist", "Real Album", 210, None, "HI_RES_LOSSLESS"),
        ]
        best = TidalEngine._score_and_select_candidate(candidates, "Real Artist", "Song")
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.track_id, 3)

        # Ninguna candidata aceptable si todas son basura no coincidente
        junk_only = [
            TrackMetadata(10, "Completely Different", "Nobody", "Tribute Karaoke", 120, None, "LOW"),
        ]
        self.assertIsNone(TidalEngine._score_and_select_candidate(junk_only, "Real Artist", "Song"))

    def test_strict_artist_and_title_matching_and_poisoned_cache_cleanup(self) -> None:
        # 1. Rechaza mismo título con artista distinto (evita cruce de género)
        wrong_artist = [
            TrackMetadata(1, "Death Valley", "Fall Out Boy", "Save Rock And Roll", 227, None, "LOSSLESS"),
        ]
        self.assertIsNone(TidalEngine._score_and_select_candidate(wrong_artist, "Marauda", "Death Valley"))

        # 2. Rechaza mismo artista con título alucinado
        wrong_title = [
            TrackMetadata(2, "Paspatou", "Parra for Cuva", "Paspatou", 269, None, "LOSSLESS"),
        ]
        self.assertIsNone(
            TidalEngine._score_and_select_candidate(wrong_title, "Parra for Cuva", "Magical Cairo")
        )

        # 3. Acepta coincidencias con diacríticos y co-artistas
        accented = [
            TrackMetadata(3, "Demoliendo Hoteles", "Charly García", "Piano Bar", 137, None, "LOSSLESS"),
        ]
        hit_acc = TidalEngine._score_and_select_candidate(accented, "Charly Garcia", "Demoliendo Hoteles")
        self.assertIsNotNone(hit_acc)
        assert hit_acc is not None
        self.assertEqual(hit_acc.track_id, 3)

        collab = [
            TrackMetadata(4, "Infinity", "Dubdogz, Bhaskar", "Infinity", 196, None, "LOSSLESS"),
        ]
        hit_col = TidalEngine._score_and_select_candidate(collab, "Bhaskar", "Infinity")
        self.assertIsNotNone(hit_col)
        assert hit_col is not None
        self.assertEqual(hit_col.track_id, 4)

        # 4. _load_track_cache purga entradas envenenadas y conserva las válidas
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "track_cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "night shift|klassz": {
                            "track_id": 84811202,
                            "title": "Night Shift",
                            "artist": "Lucy Dacus",
                            "album": "Historian",
                            "duration": 392,
                        },
                        "magical cairo|parra for cuva": {
                            "track_id": 161516435,
                            "title": "Paspatou",
                            "artist": "Parra for Cuva",
                            "album": "Paspatou",
                            "duration": 269,
                        },
                        "time|pink floyd": {
                            "track_id": 55391790,
                            "title": "Time",
                            "artist": "Pink Floyd",
                            "album": "The Dark Side of the Moon",
                            "duration": 423,
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with patch("tidal_engine.tidalapi.Session", MagicMock()):
                eng = TidalEngine(session_file=Path(tmp) / "session.json")
                eng._track_cache_path = cache_path
                cleaned = eng._load_track_cache()
                self.assertEqual(list(cleaned.keys()), ["time|pink floyd"])
                reloaded = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(list(reloaded.keys()), ["time|pink floyd"])

    def test_canonical_key_blocking_in_sample_and_resolve_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess_path = Path(tmp) / "session.json"
            with patch("tidal_engine.tidalapi.Session", MagicMock()):
                engine = TidalEngine(session_file=sess_path)
                engine._track_cache_path = Path(tmp) / "track_cache.json"

                sampled = engine.sample_taste_profile(
                    {
                        "artists": ["Metallica", "Tool"],
                        "secondary_artists": [],
                        "tracks": [
                            "Metallica - One (Remastered 2018)",
                            "Tool - Schism",
                        ],
                        "genres": ["Rock"],
                    },
                    excluded_track_keys={"metallica|one"},
                )
                self.assertNotIn("Metallica - One (Remastered 2018)", sampled["tracks"])
                self.assertIn("Tool - Schism", sampled["tracks"])

                # resolve_block_tracks debe bloquear el remaster con distinto track_id tanto en pasada 1 como en pasada 2
                def fake_scored(artist: str, title: str, *, save_cache: bool = True):
                    mapping = {
                        ("Metallica", "One"): TrackMetadata(901, "One - 2018 Remaster", "Metallica", "AJFA", 446, None),
                        ("Tool", "Schism"): TrackMetadata(902, "Schism", "Tool", "Lateralus", 403, None),
                    }
                    return mapping.get((artist, title))

                engine.search_track_scored = fake_scored  # type: ignore[method-assign]
                resolved = engine.resolve_block_tracks(
                    [("Metallica", "One"), ("Tool", "Schism")],
                    target_count=2,
                    excluded_track_keys={"metallica|one"},
                    recent_artists={"tool"},
                )
                self.assertEqual([t.track_id for t in resolved], [902])

    def test_auth_zero_check_login_rotation_quality_lock_and_parallel_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sess_path = tmp_dir / "session.json"
            cache_path = tmp_dir / "track_cache.json"
            check_login_calls = 0

            class FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.token_type = "Bearer"
                    self.access_token = "tok_1"
                    self.refresh_token = "ref_1"
                    self.expiry_time = None
                    self.session_id = "sess_1"
                    self.user = SimpleNamespace(id=12345)

                def check_login(self) -> bool:
                    nonlocal check_login_calls
                    check_login_calls += 1
                    return True

                def load_oauth_session(self, **_kw) -> bool:
                    return True

                def track(self, tid: int):
                    return _FakeTrackObj(tid, f"Song {tid}", f"Artist {tid}", engine_ref=engine)

            sess_path.write_text(
                json.dumps({"token_type": "Bearer", "access_token": "tok_1", "refresh_token": "ref_1"}),
                encoding="utf-8",
            )

            with patch("tidal_engine.tidalapi.Session", FakeSession):
                engine = TidalEngine(session_file=sess_path)
                engine._track_cache_path = cache_path
                self.assertTrue(engine.authenticate())
                self.assertEqual(check_login_calls, 1)

                for _ in range(10):
                    engine._ensure_authenticated()
                self.assertEqual(check_login_calls, 1)

                # Rotación de access/refresh token se persiste automáticamente
                engine.session.access_token = "tok_2"
                engine.session.refresh_token = "ref_2"
                engine._ensure_authenticated()
                saved = json.loads(sess_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["access_token"], "tok_2")
                self.assertEqual(saved["refresh_token"], "ref_2")

                # _quality_lock sostenido durante track.get_stream()
                s_info = engine.get_track_stream(42)
                self.assertEqual(s_info.url, "https://cdn.example/track.flac")
                self.assertFalse(engine._quality_lock.locked())

                # resolve_block_tracks preserva orden y guarda track_cache.json una vez
                save_calls = 0
                orig_save = engine._save_track_cache

                def spy_save() -> None:
                    nonlocal save_calls
                    save_calls += 1
                    orig_save()

                engine._save_track_cache = spy_save  # type: ignore[method-assign]
                pairs = [("ArtA", "TitleA"), ("ArtB", "TitleB"), ("ArtC", "TitleC")]

                def fake_scored(artist: str, title: str, *, save_cache: bool = True):
                    self.assertFalse(save_cache)
                    tid = 100 + pairs.index((artist, title))
                    with engine._cache_lock:
                        engine._track_cache[f"{title}|{artist}"] = {
                            "track_id": tid,
                            "title": title,
                            "artist": artist,
                            "album": "Alb",
                            "duration": 200,
                            "cover_url": None,
                            "audio_quality": "LOSSLESS",
                            "explicit": False,
                        }
                        engine._track_cache_dirty = True
                    return TrackMetadata(tid, title, artist, "Alb", 200, None)

                engine.search_track_scored = fake_scored  # type: ignore[method-assign]
                resolved = engine.resolve_block_tracks(pairs, target_count=3)
                self.assertEqual([t.title for t in resolved], ["TitleA", "TitleB", "TitleC"])
                self.assertEqual(save_calls, 1)
                self.assertTrue(cache_path.is_file())

    def test_nav_cache_ttl_force_refresh_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess_path = Path(tmp) / "session.json"
            fav_calls = 0
            home_calls = 0

            class FakeFavs:
                def tracks(self, limit=30):
                    nonlocal fav_calls
                    fav_calls += 1
                    return [_FakeTrackObj(1, f"Fav {fav_calls}", "Artist")]

                def albums(self, limit=25):
                    return []

                def mixes(self):
                    return []

            class FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.token_type = "Bearer"
                    self.access_token = "tok"
                    self.refresh_token = "ref"
                    self.session_id = "sid"
                    self.user = SimpleNamespace(id=1, favorites=FakeFavs(), playlist_and_favorite_playlists=lambda: [])

                def check_login(self):
                    return True

                def mixes(self):
                    return []

                def home(self):
                    nonlocal home_calls
                    home_calls += 1
                    return SimpleNamespace(categories=[])

            with patch("tidal_engine.tidalapi.Session", FakeSession):
                engine = TidalEngine(session_file=sess_path)
                engine._authenticated = True
                engine._persisted_tokens = ("tok", "ref")

                # Cache hit en favoritos
                r1 = engine.get_favorite_tracks(limit=30)
                r2 = engine.get_favorite_tracks(limit=30)
                self.assertEqual(fav_calls, 1)
                self.assertEqual(r1[0].title, r2[0].title)

                # force_refresh=True vuelve a consultar
                r3 = engine.get_favorite_tracks(limit=30, force_refresh=True)
                self.assertEqual(fav_calls, 2)
                self.assertEqual(r3[0].title, "Fav 2")

                # clear_nav_cache invalida caché
                engine.clear_nav_cache()
                engine.get_favorite_tracks(limit=30)
                self.assertEqual(fav_calls, 3)

                # get_home_sections cachea el resultado no vacío
                s1 = engine.get_home_sections()
                s2 = engine.get_home_sections()
                self.assertEqual(len(s1), 1)
                self.assertEqual(s1[0].kind, "tracks")
                self.assertEqual(home_calls, 1)
                self.assertEqual(len(s2), 1)

    def test_track_cache_rsplit_expiry_refresh_and_401_stream_abort(self) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cache_path = tmp_dir / "track_cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "foo | bar|artist name": {
                            "track_id": 777,
                            "title": "Foo | Bar",
                            "artist": "Artist Name",
                            "album": "Alb",
                            "duration": 200,
                        }
                    }
                ),
                encoding="utf-8",
            )

            check_calls = 0
            stream_attempts = 0
            gate = threading.Barrier(4)

            class _AuthTrack:
                def __init__(self, tid: int):
                    self.id = tid
                    self.name = "Song"
                    self.full_name = "Song"
                    self.artist = SimpleNamespace(name="Art")
                    self.artists = [self.artist]
                    self.album = SimpleNamespace(name="Alb", image=lambda _d: None)
                    self.duration = 180
                    self.audio_quality = "LOSSLESS"
                    self.explicit = False

                def get_stream(self):
                    nonlocal stream_attempts
                    stream_attempts += 1
                    raise RuntimeError("401 Unauthorized: invalid session")

            class FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.token_type = "Bearer"
                    self.access_token = "tok_1"
                    self.refresh_token = "ref_1"
                    self.expiry_time = datetime.now(timezone.utc) + timedelta(seconds=30)
                    self.session_id = "sid"
                    self.user = SimpleNamespace(id=1)

                def check_login(self) -> bool:
                    nonlocal check_calls
                    check_calls += 1
                    self.access_token = "tok_refreshed"
                    self.expiry_time = datetime.now(timezone.utc) + timedelta(hours=1)
                    return True

                def track(self, tid: int):
                    return _AuthTrack(tid)

            with patch("tidal_engine.tidalapi.Session", FakeSession):
                eng = TidalEngine(session_file=tmp_dir / "session.json")
                eng._track_cache_path = cache_path
                cleaned = eng._load_track_cache()
                self.assertIn("foo | bar|artist name", cleaned)

                eng._authenticated = True
                eng._persisted_tokens = ("tok_1", "ref_1")
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futs = [pool.submit(lambda: (gate.wait(), eng._ensure_authenticated())) for _ in range(4)]
                    for f in futs:
                        f.result()
                self.assertEqual(check_calls, 1)

                # En 401 en get_track_stream: refresca una vez, reintenta una vez y aborta con TidalAuthError sin caer por las 4 calidades
                eng.session.check_login = lambda: False  # type: ignore[method-assign]
                with self.assertRaises(TidalAuthError):
                    eng.get_track_stream(123)
                self.assertEqual(stream_attempts, 1)

    def test_track_cache_real_lru_and_injection_and_401_unlocks_quality_lock(self) -> None:
        import tidal_engine as te

        with tempfile.TemporaryDirectory(prefix="tf_lru_") as tmp:
            tmp_dir = Path(tmp)
            sess_path = tmp_dir / "session.json"
            custom_cache = tmp_dir / "custom_track_cache.json"
            sub_dir = tmp_dir / "sub"
            sub_dir.mkdir()
            sub_sess = sub_dir / "session.json"

            retry_attempts = {"count": 0}
            quality_locked_during_refresh: list[bool] = []

            class _Retry401Track(_FakeTrackObj):
                def get_stream(self):
                    assert self._engine_ref is not None
                    assert self._engine_ref._quality_lock.locked()
                    retry_attempts["count"] += 1
                    if retry_attempts["count"] == 1:
                        raise RuntimeError("401 Unauthorized: token expired")
                    return super().get_stream()

            class FakeSession:
                def __init__(self, config=None):
                    self.config = config
                    self.token_type = "Bearer"
                    self.access_token = "tok_1"
                    self.refresh_token = "ref_1"
                    self.expiry_time = None
                    self.session_id = "sid"
                    self.user = SimpleNamespace(id=1)

                def check_login(self) -> bool:
                    quality_locked_during_refresh.append(eng._quality_lock.locked())
                    return True

                def track(self, tid: int):
                    return _Retry401Track(tid, f"Song {tid}", f"Artist {tid}", engine_ref=eng)

            with patch("tidal_engine.tidalapi.Session", FakeSession):
                eng = TidalEngine(session_file=sess_path, track_cache_file=custom_cache)
                self.assertEqual(eng._track_cache_path, custom_cache)

                eng_sub = TidalEngine(session_file=sub_sess)
                self.assertEqual(eng_sub._track_cache_path, sub_dir / "track_cache.json")
                self.assertNotEqual(eng_sub._track_cache_path, te.DEFAULT_TRACK_CACHE_FILE)

                # Poblar MAX_TRACK_CACHE_ENTRIES entradas válidas
                for i in range(te.MAX_TRACK_CACHE_ENTRIES):
                    key = f"song {i}|artist {i}"
                    eng._track_cache[key] = {
                        "track_id": i + 1,
                        "title": f"Song {i}",
                        "artist": f"Artist {i}",
                        "album": "Alb",
                        "duration": 180,
                        "cover_url": None,
                        "audio_quality": "LOSSLESS",
                        "explicit": False,
                    }

                # Acierto de lectura en key 0 renueva su posición LRU
                hit = eng.search_track_scored("Artist 0", "Song 0", save_cache=False)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit.track_id, 1)

                # Insertar entrada adicional y podar en _save_track_cache()
                extra_idx = te.MAX_TRACK_CACHE_ENTRIES
                eng._track_cache[f"song {extra_idx}|artist {extra_idx}"] = {
                    "track_id": extra_idx + 1,
                    "title": f"Song {extra_idx}",
                    "artist": f"Artist {extra_idx}",
                    "album": "Alb",
                    "duration": 180,
                    "cover_url": None,
                    "audio_quality": "LOSSLESS",
                    "explicit": False,
                }
                eng._save_track_cache()

                self.assertEqual(len(eng._track_cache), te.MAX_TRACK_CACHE_ENTRIES)
                self.assertIn("song 0|artist 0", eng._track_cache)
                self.assertNotIn("song 1|artist 1", eng._track_cache)
                self.assertTrue(custom_cache.is_file())

                # En 401 dentro de get_track_stream(), _quality_lock NO está retenido durante refresh OAuth
                eng._authenticated = True
                eng._persisted_tokens = ("tok_1", "ref_1")
                info = eng.get_track_stream(42)
                self.assertEqual(info.url, "https://cdn.example/track.flac")
                self.assertEqual(retry_attempts["count"], 2)
                self.assertEqual(quality_locked_during_refresh, [False])
                self.assertFalse(eng._quality_lock.locked())


class PersonalizedHomeTests(unittest.TestCase):
    def test_personalized_home_uses_dj_memory_playlists_dedups_and_rotates(self) -> None:
        import json
        import tempfile
        import time
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="tf_home_") as tmp:
            tmp_dir = Path(tmp)
            mem_path = tmp_dir / "dj_memory.json"
            now = time.time()
            mem_path.write_text(
                json.dumps(
                    {
                        "played": [
                            {"id": "101", "title": "Played Track", "artist": "Seed Artist", "ts": now},
                        ],
                        "skipped": [
                            {"id": "999", "title": "Skipped Song", "artist": "Skip Artist", "ts": now},
                        ],
                        "completed": [
                            {"id": "102", "title": "Completed Track", "artist": "Seed Artist", "ts": now},
                        ],
                        "artist_scores": {
                            "seed artist": {"name": "Seed Artist", "score": 8.5, "ts": now},
                        },
                    }
                ),
                encoding="utf-8",
            )

            def _make_album(aid: int, title: str, artist_name: str = "Sim Artist"):
                return SimpleNamespace(
                    id=aid,
                    name=title,
                    artist=SimpleNamespace(name=artist_name),
                    num_tracks=10,
                    year=2024,
                    audio_quality="LOSSLESS",
                    image=lambda _sz: f"https://img/{aid}.jpg",
                )

            def _make_track(tid: int, title: str, artist_name: str = "Radio Artist", sim_albs=None):
                return SimpleNamespace(
                    id=tid,
                    name=title,
                    artist=SimpleNamespace(name=artist_name),
                    artists=[SimpleNamespace(name=artist_name)],
                    album=SimpleNamespace(
                        name="Alb",
                        image=lambda _sz: f"https://img/t{tid}.jpg",
                        similar=lambda: sim_albs or [],
                    ),
                    duration=180,
                    audio_quality="LOSSLESS",
                    get_track_radio=lambda limit=15: [
                        _make_track(101, "Played Track", "Seed Artist"),  # debe excluirse
                        _make_track(999, "Skipped Song", "Skip Artist"),  # debe excluirse
                        _make_track(201, "Playlist Song", "PL Artist"),   # debe excluirse (está en playlist semilla)
                        _make_track(301, "Fresh Radio 1", "New Artist A"),
                        _make_track(302, "Fresh Radio 2", "New Artist B"),
                        _make_track(301, "Fresh Radio 1", "New Artist A"),  # duplicado, debe deduplicarse
                    ],
                )

            sim_artist_1 = SimpleNamespace(
                get_albums=lambda limit=5: [_make_album(10, "Sim Alb 1"), _make_album(11, "Sim Alb 2"), _make_album(10, "Sim Alb 1")]
            )
            seed_artist_obj = SimpleNamespace(get_similar=lambda: [sim_artist_1])

            pl1 = SimpleNamespace(
                id="pl-1",
                name="Noche Synth",
                num_tracks=2,
                image=lambda _sz: None,
                tracks=lambda limit=12: [_make_track(201, "Playlist Song", "PL Artist", sim_albs=[_make_album(20, "Disc Alb 1"), _make_album(21, "Disc Alb 2")])],
            )
            pl2 = SimpleNamespace(
                id="pl-2",
                name="Deep House",
                num_tracks=2,
                image=lambda _sz: None,
                tracks=lambda limit=12: [_make_track(202, "House Song", "House Artist", sim_albs=[_make_album(22, "Disc Alb 3"), _make_album(23, "Disc Alb 4")])],
            )

            class FakeSession:
                def __init__(self, config=None) -> None:
                    self.config = config
                    self.session_id = "sess-1"
                    self.access_token = "tok"
                    self.token_type = "Bearer"
                    self.refresh_token = "ref"
                    self.expiry_time = None
                    self.user = SimpleNamespace(
                        id=42,
                        playlist_and_favorite_playlists=lambda: [pl1, pl2],
                        favorites=SimpleNamespace(
                            albums=lambda limit=10: [],
                            tracks=lambda limit=9: [],
                        ),
                    )

                def check_login(self) -> bool:
                    return True

                def search(self, query: str, models=None, limit: int = 3):
                    return {"artists": [seed_artist_obj]}

                def track(self, tid: int):
                    return _make_track(tid, f"Track {tid}")

                def mixes(self):
                    return []

            with patch("tidal_engine.tidalapi.Session", FakeSession):
                eng = TidalEngine(session_file=tmp_dir / "session.json", memory_file=mem_path)
                eng._authenticated = True
                eng._persisted_tokens = ("tok", "ref")
                sections = eng.get_home_sections()

                titles = [s.title for s in sections]
                self.assertTrue(any(t.startswith("Porque escuchaste ") for t in titles))
                self.assertTrue(any(t.startswith("Inspirado en ") or t == "Radar para vos" for t in titles))

                track_secs = [s for s in sections if s.kind == "tracks"]
                self.assertTrue(track_secs)
                track_ids = [t.track_id for t in track_secs[0].items]
                self.assertNotIn(101, track_ids)
                self.assertNotIn(999, track_ids)
                self.assertNotIn(201, track_ids)
                self.assertEqual(len(track_ids), len(set(track_ids)))

                # Cache TTL devuelve mismo resultado sin recalcular; force_refresh invalida y recarga
                cached_sections = eng.get_home_sections(force_refresh=False)
                self.assertEqual([s.title for s in cached_sections], titles)

                refreshed = eng.get_home_sections(force_refresh=True)
                self.assertTrue(len(refreshed) >= 2)

    def test_personalized_home_cold_start_and_endpoint_failures_fallback(self) -> None:
        import tempfile
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="tf_home_cold_") as tmp:
            tmp_dir = Path(tmp)
            missing_mem = tmp_dir / "no_existe.json"

            fallback_alb_1 = SimpleNamespace(
                id=501,
                name="Cold Alb 1",
                artist=SimpleNamespace(name="Artist 1"),
                num_tracks=8,
                year=2023,
                audio_quality="LOSSLESS",
                image=lambda _sz: None,
            )
            fallback_alb_2 = SimpleNamespace(
                id=502,
                name="Cold Alb 2",
                artist=SimpleNamespace(name="Artist 2"),
                num_tracks=9,
                year=2024,
                audio_quality="LOSSLESS",
                image=lambda _sz: None,
            )

            class BrokenEndpointsSession:
                def __init__(self, config=None) -> None:
                    self.config = config
                    self.session_id = "sess-1"
                    self.access_token = "tok"
                    self.token_type = "Bearer"
                    self.refresh_token = "ref"
                    self.expiry_time = None
                    self.user = SimpleNamespace(
                        id=42,
                        playlist_and_favorite_playlists=lambda: (_ for _ in ()).throw(RuntimeError("pl fail")),
                        favorites=SimpleNamespace(
                            albums=lambda limit=10: [fallback_alb_1, fallback_alb_2],
                            tracks=lambda limit=9: [],
                        ),
                    )

                def check_login(self) -> bool:
                    return True

                def for_you(self):
                    raise RuntimeError("for_you down")

                def home(self):
                    raise RuntimeError("home down")

                def mixes(self):
                    raise RuntimeError("mixes down")

            with patch("tidal_engine.tidalapi.Session", BrokenEndpointsSession):
                eng = TidalEngine(session_file=tmp_dir / "session.json", memory_file=missing_mem)
                eng._authenticated = True
                eng._persisted_tokens = ("tok", "ref")
                sections = eng.get_home_sections()
                self.assertTrue(any(s.kind == "albums" and len(s.items) == 2 for s in sections))

    def test_load_dj_memory_seeds_reads_sqlite_wal_and_falls_back_to_json(self) -> None:
        import json
        import tempfile
        import time
        from dj_memory import DJMemory

        with tempfile.TemporaryDirectory(prefix="tf_seeds_db_") as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "dj_memory.db"
            json_path = tmp_dir / "dj_memory.json"
            now = time.time()

            # 1) SQLite con datos reales (modo WAL)
            with DJMemory(path=db_path) as mem:
                mem.record_track_played("101", "Seed One", "Alpha Artist")
                mem.record_track_completed("102", "Seed Two", "Beta Artist")
                mem.record_early_skip("999", "Skip Track", "Gamma Artist")

            eng_db = TidalEngine(session_file=tmp_dir / "session.json", memory_file=db_path)
            seeds = eng_db._load_dj_memory_seeds()
            artist_names = {name for name, _ in seeds["artists"]}
            self.assertIn("Alpha Artist", artist_names)
            self.assertIn("Beta Artist", artist_names)
            self.assertIn(101, seeds["recent_track_ids"])
            self.assertIn(102, seeds["recent_track_ids"])
            self.assertIn(999, seeds["recent_track_ids"])
            track_ids = {t["id"] for t in seeds["tracks"]}
            self.assertIn("101", track_ids)
            self.assertIn("102", track_ids)
            self.assertNotIn("999", track_ids)

            # 2) Fallback limpio a dj_memory.json cuando dj_memory.db existe pero está vacío
            empty_dir = tmp_dir / "empty_db_fallback"
            empty_dir.mkdir()
            empty_db = empty_dir / "dj_memory.db"
            empty_json = empty_dir / "dj_memory.json"
            with DJMemory(path=empty_db) as empty_mem:
                empty_mem.save()
            empty_json.write_text(
                json.dumps(
                    {
                        "played": [{"id": "301", "title": "Legacy Song", "artist": "Legacy Artist", "ts": now}],
                        "completed": [],
                        "skipped": [{"id": "302", "title": "Legacy Skip", "artist": "Skip Legacy", "ts": now}],
                        "artist_scores": {"legacy artist": {"name": "Legacy Artist", "score": 5.0, "ts": now}},
                    }
                ),
                encoding="utf-8",
            )
            eng_fb = TidalEngine(session_file=empty_dir / "session.json", memory_file=empty_db)
            fb_seeds = eng_fb._load_dj_memory_seeds()
            self.assertIn("Legacy Artist", {name for name, _ in fb_seeds["artists"]})
            self.assertIn(301, fb_seeds["recent_track_ids"])
            self.assertIn(302, fb_seeds["recent_track_ids"])

            # 3) Fallback cuando no existe dj_memory.db y se pasa ruta .db (lee hermano .json)
            json_only_dir = tmp_dir / "json_only"
            json_only_dir.mkdir()
            (json_only_dir / "dj_memory.json").write_text(
                json.dumps(
                    {
                        "played": [{"id": "401", "title": "Only Json", "artist": "Json Artist", "ts": now}],
                        "artist_scores": {"json artist": {"name": "Json Artist", "score": 4.0, "ts": now}},
                    }
                ),
                encoding="utf-8",
            )
            eng_json = TidalEngine(
                session_file=json_only_dir / "session.json",
                memory_file=json_only_dir / "dj_memory.db",
            )
            j_seeds = eng_json._load_dj_memory_seeds()
            self.assertIn("Json Artist", {name for name, _ in j_seeds["artists"]})
            self.assertIn(401, j_seeds["recent_track_ids"])

            # 4) Ruta con espacios funciona con URI file:///... ?mode=ro
            spaced_dir = tmp_dir / "dir with spaces"
            spaced_dir.mkdir()
            spaced_db = spaced_dir / "dj_memory.db"
            with DJMemory(path=spaced_db) as smem:
                smem.record_track_played("501", "Space Track", "Space Artist")
            eng_sp = TidalEngine(session_file=spaced_dir / "session.json", memory_file=spaced_db)
            sp_seeds = eng_sp._load_dj_memory_seeds()
            self.assertIn("Space Artist", {name for name, _ in sp_seeds["artists"]})
            self.assertIn(501, sp_seeds["recent_track_ids"])
            self.assertFalse(json_path.exists())

    def test_add_favorite_track_and_create_playlist_from_tracks_mocked(self) -> None:
        import tempfile
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="tf_tidal_sync_") as tmp:
            tmp_dir = Path(tmp)
            fake_pl = SimpleNamespace(
                id="pl-42",
                name="My Block",
                creator=SimpleNamespace(name="Tester"),
                num_tracks=0,
                image=lambda _sz: None,
                add=MagicMock(return_value=[11, 22]),
            )
            fake_fav = SimpleNamespace(add_track=MagicMock(return_value=True))
            fake_user = SimpleNamespace(
                favorites=fake_fav,
                create_playlist=MagicMock(return_value=fake_pl),
            )
            eng = TidalEngine(session_file=tmp_dir / "session.json", memory_file=tmp_dir / "dj_memory.db")
            eng._authenticated = True
            eng._persisted_tokens = ("tok", "ref")
            eng._ensure_authenticated = MagicMock()  # type: ignore[method-assign]
            eng.session = SimpleNamespace(user=fake_user)
            eng._set_nav_cached("user_playlists:35", ["cached"])

            self.assertTrue(eng.add_favorite_track(12345))
            fake_fav.add_track.assert_called_once_with("12345")

            summary = eng.create_playlist_from_tracks("My Block", "Desc", [11, 22, 11])
            fake_user.create_playlist.assert_called_once_with("My Block", "Desc")
            fake_pl.add.assert_called_once_with(["11", "22"])
            self.assertEqual(summary.playlist_id, "pl-42")
            self.assertEqual(summary.num_tracks, 2)
            self.assertIsNone(eng._get_nav_cached("user_playlists:35"))


if __name__ == "__main__":
    unittest.main()
