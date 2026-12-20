from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dj_memory


class DJMemoryTests(unittest.TestCase):
    def test_rpg_progression_and_exponential_decay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            self.assertEqual(mem.level, 1)
            self.assertEqual(mem.xp, 0)

            mem.record_like(1, "Song 1", "Artist A", vibe_tag="GROOVE", pillar="rotacion_y_afines")
            mem.record_track_completed(2, "Song 2", "Artist A", vibe_tag="GROOVE", pillar="rotacion_y_afines")
            self.assertEqual(mem.xp, 45)
            lvl, xp_val, ratio = mem.level_progress()
            self.assertEqual(lvl, 2)
            self.assertEqual(xp_val, 45)
            self.assertGreaterEqual(ratio, 0.0)
            self.assertLessEqual(ratio, 1.0)

            # Verificar vida media exacta de 45 días
            now = 10_000_000.0
            half = dj_memory._decay_value(10.0, now - dj_memory.HALF_LIFE_SECONDS, now)
            self.assertAlmostEqual(half, 5.0, places=3)

    def test_cooldowns_recent_artists_pruning_and_pillar_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem_path = Path(tmp) / "mem.json"
            with dj_memory.DJMemory(path=mem_path) as mem:
                now = time.time()

                # Cooldowns 21 días played / 45 días skipped
                mem._data["played"] = [
                    {"id": "10", "title": "Old", "artist": "OldArt", "ts": now - (22 * 24 * 3600)},
                    {"id": "11", "title": "Recent", "artist": "RecentArt", "ts": now - (10 * 24 * 3600)},
                ]
                mem._data["skipped"] = [
                    {"id": "12", "title": "SkipOld", "artist": "SkipArt", "ts": now - (46 * 24 * 3600)},
                    {"id": "13", "title": "SkipFresh", "artist": "SkipFreshArt", "ts": now - (20 * 24 * 3600)},
                ]
                excluded = mem.get_excluded_track_ids(extra_ids=["99"])
                self.assertEqual(excluded, {"11", "13", "99"})

                # Bloqueo de últimas 50 canciones + últimas 48h + bloque actual
                recent = mem.get_recent_artists(extra_block_artists=["BlockArtist feat. Guest"])
                self.assertIn("recentart", recent)
                self.assertIn("oldart", recent)  # dentro de ventana de últimas 50 canciones
                self.assertIn("blockartist", recent)

                # Poda a MAX_ARTIST_SCORES
                for i in range(dj_memory.MAX_ARTIST_SCORES + 25):
                    mem._update_decayed_bucket(
                        mem._data["artist_scores"],
                        f"Artist_{i}",
                        delta=1.0 + (i * 0.01),
                        label_field="name",
                        max_items=dj_memory.MAX_ARTIST_SCORES,
                        now_ts=now,
                    )
                self.assertEqual(len(mem._data["artist_scores"]), dj_memory.MAX_ARTIST_SCORES)

                # Clamp estricto [0.55, 1.75] en get_slot_pillar_weight
                mem._data["slot_pillars"]["noche"]["rotacion_y_afines"] = {"score": 20.0, "ts": now}
                mem._data["slot_pillars"]["noche"]["energia_y_pulso"] = {"score": -10.0, "ts": now}
                self.assertEqual(mem.get_slot_pillar_weight("rotacion_y_afines", "noche"), 1.75)
                self.assertEqual(mem.get_slot_pillar_weight("energia_y_pulso", "noche"), 0.55)

                mem.save()
            with dj_memory.DJMemory(path=mem_path) as reloaded:
                self.assertEqual(reloaded.get_excluded_track_ids(), {"11", "13"})

    def test_canonical_keys_ordered_artists_and_affinity_sampling(self) -> None:
        self.assertEqual(
            dj_memory.canonical_track_key("Metallica", "One (Remastered 2018)"),
            dj_memory.canonical_track_key("Metallica", "One"),
        )
        self.assertEqual(
            dj_memory.canonical_track_key("Metallica", "One - 2018 Remaster"),
            "metallica|one",
        )
        self.assertEqual(
            dj_memory.canonical_track_key("The Smashing Pumpkins", "1979 (Remastered 2012)"),
            "the smashing pumpkins|1979",
        )
        self.assertIn(
            "don t fear",
            dj_memory.canonical_track_title("(Don't Fear) The Reaper"),
        )

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem2.json") as mem:
            now = time.time()
            mem._data["played"] = [
                {"id": "1", "title": "One (Remastered)", "artist": "Metallica", "ts": now - 100},
                {"id": "2", "title": "Song Z", "artist": "Zebra Artist", "ts": now - 50},
                {"id": "3", "title": "Song A", "artist": "Alpha Artist", "ts": now - 10},
            ]
            keys = mem.get_excluded_track_keys(extra_tracks=[("Tool", "Lateralus (Live)")])
            self.assertIn("metallica|one", keys)
            self.assertIn("tool|lateralus", keys)

            ordered = mem.get_recent_artists_ordered(extra_block_artists=["BlockArtist"])
            self.assertEqual(ordered[:4], ["BlockArtist", "Alpha Artist", "Zebra Artist", "Metallica"])

            mem._data["artist_scores"] = {
                "alpha artist": {"name": "Alpha Artist", "score": 15.0, "ts": now},
                "beta artist": {"name": "Beta Artist", "score": 8.0, "ts": now},
                "gamma artist": {"name": "Gamma Artist", "score": 5.0, "ts": now},
            }
            sampled = mem.sample_affinity_artists(limit=5, pool_size=10, excluded_artists=["Alpha Artist"])
            self.assertNotIn("Alpha Artist", sampled)
            self.assertEqual(set(sampled), {"Beta Artist", "Gamma Artist"})

    def test_load_sanitizes_corrupt_entries_and_save_handles_oserror_without_holding_lock(self) -> None:
        import json
        import sqlite3
        import threading
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="tf_mem_san_") as tmp:
            mem_path = Path(tmp) / "dj_memory.json"
            now = time.time()
            corrupt_payload = {
                "xp": "not_an_int",
                "sets_started": True,
                "played": [
                    {"id": "101", "title": "Good Track", "artist": "Good Artist", "ts": now},
                    "bad_string",
                    {"id": "102", "title": "Bad TS", "artist": "Art", "ts": "oops"},
                    {"id": True, "title": "Bool ID", "artist": "Art", "ts": now},
                    None,
                ],
                "skipped": [
                    {"id": "201", "title": "Skipped Ok", "artist": "Skip Art", "ts": now},
                    {"id": "202", "title": 999, "artist": "Bad Title", "ts": now},
                ],
                "recent_pillars": ["rotacion_y_afines", 42, None, "   "],
                "artist_scores": {
                    "good artist": {"name": "Good Artist", "score": 5.5, "ts": now},
                    "corrupt_str": "not_a_dict",
                    "corrupt_score": {"name": "Bad", "score": "NaN", "ts": now},
                },
                "vibe_scores": {
                    "groove": {"label": "Groove", "score": 3.0, "ts": now},
                    "bad": None,
                },
                "slot_pillars": {
                    "noche": {
                        "rotacion_y_afines": {"score": 2.0, "ts": now},
                        "bad_entry": "invalid",
                    },
                    "tarde": "not_a_dict",
                },
            }
            raw_corrupt = json.dumps(corrupt_payload)
            mem_path.write_text(raw_corrupt, encoding="utf-8")

            with dj_memory.DJMemory(path=mem_path) as mem:
                self.assertTrue(mem.db_path.is_file())
                self.assertEqual(mem_path.read_text(encoding="utf-8"), raw_corrupt)
                self.assertEqual(mem.xp, 0)
                self.assertEqual(mem.get_excluded_track_ids(), {"101", "201"})
                self.assertEqual(mem.get_recent_pillars(count=5), ["rotacion_y_afines"])
                self.assertEqual([name for name, _ in mem.get_top_affinity_artists()], ["Good Artist"])
                self.assertEqual(mem.get_top_vibes(), ["Groove"])
                self.assertGreater(mem.get_slot_pillar_weight("rotacion_y_afines", "noche"), 1.0)
                stats = mem.get_stats()
                self.assertEqual(stats["sets_started"], 0)
                self.assertEqual(stats["played_history_count"], 1)

                # Verificar desde un SEGUNDO hilo que mem._lock NO está retenido durante la escritura SQLite
                other_thread_acquired: list[bool] = []

                def spy_tx(_conn, _state) -> None:
                    def probe() -> None:
                        got = mem._lock.acquire(blocking=False)
                        if got:
                            mem._lock.release()
                        other_thread_acquired.append(got)

                    th = threading.Thread(target=probe)
                    th.start()
                    th.join(timeout=2.0)

                with patch.object(mem, "_write_state_tx", side_effect=spy_tx):
                    mem.save()
                self.assertEqual(other_thread_acquired, [True])

                # Verificar que sqlite3.OperationalError / OSError no propagan crash al llamador
                with patch.object(mem, "_write_state_tx", side_effect=sqlite3.OperationalError("database is locked")):
                    mem.save()
                with patch.object(mem, "_write_state_tx", side_effect=OSError("disk full")):
                    mem.save()

                # Verificar que export_json sí usa atomic_write_text
                out_json = Path(tmp) / "export.json"
                with patch("dj_memory.atomic_write_text") as spy_atomic:
                    mem.export_json(out_json)
                    spy_atomic.assert_called_once()

    def test_json_to_sqlite_migration_preserves_state_and_keeps_source_json(self) -> None:
        import json

        with tempfile.TemporaryDirectory(prefix="tf_mem_mig_") as tmp:
            json_path = Path(tmp) / "dj_memory.json"
            now = time.time()
            payload = {
                "version": 1,
                "xp": 120,
                "sets_started": 4,
                "likes_count": 3,
                "dislikes_count": 1,
                "completed_count": 5,
                "played": [
                    {"id": "10", "title": "First", "artist": "Art One", "ts": now - 100},
                    {"id": "11", "title": "Second", "artist": "Art Two", "ts": now - 100},
                ],
                "skipped": [
                    {"id": "20", "title": "Skipped", "artist": "Skip Art", "ts": now - 500},
                ],
                "completed": [
                    {"id": "10", "title": "First", "artist": "Art One", "ts": now - 50},
                ],
                "rejected_vibes": [
                    {"vibe": "Nocturno", "pillar": "energia_y_pulso", "slot": "noche", "ts": now - 20},
                ],
                "recent_vibes": [
                    {"vibe": "Bossa", "tag": "BOSSA", "pillar": "joyas_olvidadas", "slot": "tarde", "ts": now - 10},
                ],
                "recent_pillars": ["joyas_olvidadas", "rotacion_y_afines", "descubrimiento_radar"],
                "artist_scores": {
                    "art one": {"name": "Art One", "score": 6.5, "ts": now},
                },
                "vibe_scores": {
                    "bossa": {"label": "Bossa", "score": 4.0, "ts": now},
                },
                "slot_pillars": {
                    "noche": {"rotacion_y_afines": {"score": 3.5, "ts": now}},
                },
                "slot_vibes": {
                    "tarde": {"bossa": {"score": 2.5, "ts": now}},
                },
            }
            raw_text = json.dumps(payload, ensure_ascii=False, indent=2)
            json_path.write_text(raw_text, encoding="utf-8")

            with dj_memory.DJMemory(path=json_path) as mem:
                self.assertEqual(mem.db_path, json_path.with_suffix(".db"))
                self.assertTrue(mem.db_path.is_file())
                # El JSON original permanece intacto como respaldo
                self.assertEqual(json_path.read_text(encoding="utf-8"), raw_text)
                self.assertEqual(mem.xp, 120)
                stats = mem.get_stats()
                self.assertEqual(stats["sets_started"], 4)
                self.assertEqual(stats["likes_count"], 3)
                self.assertEqual(stats["dislikes_count"], 1)
                self.assertEqual(stats["completed_count"], 5)
                self.assertEqual(mem.get_excluded_track_ids(), {"10", "11", "20"})
                self.assertEqual(
                    mem.get_recent_pillars(count=3),
                    ["joyas_olvidadas", "rotacion_y_afines", "descubrimiento_radar"],
                )
                self.assertEqual(mem.get_recent_vibes(count=2), ["Bossa"])
                self.assertEqual(mem.get_rejected_vibes(count=2), ["Nocturno"])
                self.assertEqual([n for n, _ in mem.get_top_affinity_artists()], ["Art One"])
                self.assertEqual(mem.get_top_vibes(), ["Bossa"])
                self.assertGreater(mem.get_slot_pillar_weight("rotacion_y_afines", "noche"), 1.0)
                # Empate de ts preservado por id ASC (Second fue insertado después que First)
                self.assertEqual(mem.get_recent_played_labels(count=2)[0], "Art Two - Second")

            # Reabrir desde .db ignora el JSON viejo y conserva cambios nuevos
            with dj_memory.DJMemory(path=json_path) as mem2:
                mem2.record_like(99, "New", "New Artist", vibe_tag="GROOVE", pillar="rotacion_y_afines")
                expected_xp = mem2.xp
            with dj_memory.DJMemory(path=json_path) as mem3:
                self.assertEqual(mem3.xp, expected_xp)
                self.assertEqual(json_path.read_text(encoding="utf-8"), raw_text)

    def test_export_import_json_roundtrip_and_malformed_import_preserves_db(self) -> None:
        import json

        with tempfile.TemporaryDirectory(prefix="tf_mem_rt_") as tmp:
            export_path = Path(tmp) / "exported.json"
            bad_json_path = Path(tmp) / "bad.json"
            list_json_path = Path(tmp) / "list.json"

            with dj_memory.DJMemory(path=Path(tmp) / "source.db") as src:
                src.record_set_started(
                    vibe_title="Late Funk",
                    vibe_tag="FUNK",
                    pillar="rotacion_y_afines",
                    time_slot="noche",
                )
                src.record_track_played(1, "Alpha", "Artist A")
                src.record_track_completed(1, "Alpha", "Artist A", vibe_tag="FUNK", pillar="rotacion_y_afines", time_slot="noche")
                src.record_like(1, "Alpha", "Artist A", vibe_tag="FUNK", pillar="rotacion_y_afines", time_slot="noche")
                src.record_early_skip(2, "Beta", "Artist B", vibe_tag="POP", pillar="energia_y_pulso", time_slot="tarde")
                src.record_rejected_vibe("POP", "energia_y_pulso", time_slot="tarde")
                src.export_json(export_path)
                expected_xp = src.xp
                expected_stats = src.get_stats()
                expected_excluded = src.get_excluded_track_ids()
                expected_pillars = src.get_recent_pillars(count=5)

            exported_data = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertEqual(exported_data["version"], 1)

            with dj_memory.DJMemory(path=Path(tmp) / "target.db") as dst:
                dropped = dst.import_json(export_path)
                self.assertEqual(dropped, 0)
                self.assertEqual(dst.xp, expected_xp)
                self.assertEqual(dst.get_stats()["sets_started"], expected_stats["sets_started"])
                self.assertEqual(dst.get_excluded_track_ids(), expected_excluded)
                self.assertEqual(dst.get_recent_pillars(count=5), expected_pillars)

                # Importar JSON malformado o raíz no-dict no borra la base viva
                bad_json_path.write_text("{not valid json", encoding="utf-8")
                with self.assertRaises(json.JSONDecodeError):
                    dst.import_json(bad_json_path)
                list_json_path.write_text("[1, 2, 3]", encoding="utf-8")
                with self.assertRaises(ValueError):
                    dst.import_json(list_json_path)

                self.assertEqual(dst.xp, expected_xp)
                self.assertEqual(dst.get_excluded_track_ids(), expected_excluded)

                # close() seguido de save() es no-op seguro sin ProgrammingError
                dst.close()
                dst.save()
                dst.close()

    def test_cooldown_inspector_unblock_preserves_completed_and_slot_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "inspector.db"
            with dj_memory.DJMemory(path=db_path) as mem:
                mem.record_track_played(101, "Track A", "Artist One")
                mem.record_track_completed(101, "Track A", "Artist One", pillar="sesion_inmersiva")
                mem.record_early_skip(202, "Track B", "Artist Two", pillar="energia_y_pulso")
                mem.record_like(303, "Track C", "Artist Three", vibe_tag="NIGHT DRIVE", pillar="sesion_inmersiva")

                cd = mem.get_active_cooldowns()
                track_ids = {t["track_id"] for t in cd["tracks"]}
                artist_names = {a["artist"] for a in cd["artists"]}
                self.assertIn("101", track_ids)
                self.assertIn("202", track_ids)
                self.assertIn("Artist One", artist_names)

                # Unblock track 101: removes played/skipped rows, preserves completed row
                removed_t = mem.unblock_track("101")
                self.assertGreaterEqual(removed_t, 1)
                self.assertNotIn("101", mem.get_excluded_track_ids())
                completed_rows = mem._conn.execute(
                    "SELECT COUNT(*) FROM track_events WHERE track_id = '101' AND kind = 'completed'"
                ).fetchone()[0]
                self.assertEqual(completed_rows, 1)

                # Unblock artist Two
                removed_a = mem.unblock_artist("Artist Two")
                self.assertGreaterEqual(removed_a, 1)
                self.assertNotIn("202", mem.get_excluded_track_ids())

                slot = dj_memory.get_current_time_slot()
                summary = mem.get_slot_summary(slot)
                self.assertEqual(summary["slot"], slot)
                self.assertTrue(any(name == "Artist Three" for name, _ in summary["top_artists"]))
                self.assertTrue(any(p == "sesion_inmersiva" for p, _ in summary["top_pillars"]))


if __name__ == "__main__":
    unittest.main()
