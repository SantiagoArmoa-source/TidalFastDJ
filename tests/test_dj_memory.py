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
        with tempfile.TemporaryDirectory() as tmp:
            mem = dj_memory.DJMemory(path=Path(tmp) / "mem.json")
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
            mem = dj_memory.DJMemory(path=mem_path)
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
            reloaded = dj_memory.DJMemory(path=mem_path)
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

        with tempfile.TemporaryDirectory() as tmp:
            mem = dj_memory.DJMemory(path=Path(tmp) / "mem2.json")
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
            mem_path.write_text(json.dumps(corrupt_payload), encoding="utf-8")

            mem = dj_memory.DJMemory(path=mem_path)
            self.assertEqual(mem.xp, 0)
            self.assertEqual(mem.get_excluded_track_ids(), {"101", "201"})
            self.assertEqual(mem.get_recent_pillars(count=5), ["rotacion_y_afines"])
            self.assertEqual([name for name, _ in mem.get_top_affinity_artists()], ["Good Artist"])
            self.assertEqual(mem.get_top_vibes(), ["Groove"])
            self.assertGreater(mem.get_slot_pillar_weight("rotacion_y_afines", "noche"), 1.0)
            stats = mem.get_stats()
            self.assertEqual(stats["sets_started"], 0)
            self.assertEqual(stats["played_history_count"], 1)

            # Verificar desde un SEGUNDO hilo que mem._lock NO está retenido durante atomic_write_text
            other_thread_acquired: list[bool] = []

            def spy_write(path: Path, content: str) -> None:
                def probe() -> None:
                    got = mem._lock.acquire(blocking=False)
                    if got:
                        mem._lock.release()
                    other_thread_acquired.append(got)

                th = threading.Thread(target=probe)
                th.start()
                th.join(timeout=2.0)

            with patch("dj_memory.atomic_write_text", side_effect=spy_write):
                mem.save()
            self.assertEqual(other_thread_acquired, [True])

            # Verificar que OSError en disco no propaga crash al llamador
            with patch("dj_memory.atomic_write_text", side_effect=OSError("disk full")):
                mem.save()


if __name__ == "__main__":
    unittest.main()
