from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import lyrics_service as ls


class _FakeResp:
    def __init__(self, status_code: int, payload=None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class LyricsServiceTests(unittest.TestCase):
    def test_parse_lrc_sorting_multitag_offset_and_malformed_lines(self) -> None:
        sample = "\n".join(
            [
                "[ar:Test Artist]",
                "[ti:Test Song]",
                "[offset:500]",
                "[00:20.00]Second line",
                "not a valid line",
                "[99:75.00]Invalid seconds ignored",
                "[00:10.50][00:30.250]Chorus line",
                "[00:05]First line",
                "[00:12.00]",
            ]
        )
        lines = ls.parse_lrc(sample)
        self.assertEqual(len(lines), 4)
        self.assertAlmostEqual(lines[0].timestamp_sec, 4.5, places=3)
        self.assertEqual(lines[0].text, "First line")
        self.assertAlmostEqual(lines[1].timestamp_sec, 10.0, places=3)
        self.assertEqual(lines[1].text, "Chorus line")
        self.assertAlmostEqual(lines[2].timestamp_sec, 19.5, places=3)
        self.assertEqual(lines[2].text, "Second line")
        self.assertAlmostEqual(lines[3].timestamp_sec, 29.75, places=3)
        self.assertEqual(lines[3].text, "Chorus line")

    def test_active_lyric_index_lookup(self) -> None:
        lines = [
            ls.LyricLine(5.0, "A"),
            ls.LyricLine(10.0, "B"),
            ls.LyricLine(20.0, "C"),
        ]
        self.assertEqual(ls.active_lyric_index([], 12.0), -1)
        self.assertEqual(ls.active_lyric_index(lines, 0.0), -1)
        self.assertEqual(ls.active_lyric_index(lines, 4.99), -1)
        self.assertEqual(ls.active_lyric_index(lines, 5.0), 0)
        self.assertEqual(ls.active_lyric_index(lines, 15.0), 1)
        self.assertEqual(ls.active_lyric_index(lines, 99.0), 2)

    def test_bounded_cache_eviction_and_offline_does_not_poison_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "lyrics_cache.json"
            calls = {"n": 0}

            def _fake_get(url, params=None, headers=None, timeout=None):
                calls["n"] += 1
                title = (params or {}).get("track_name", "")
                if title == "offline_track":
                    raise requests.ConnectionError("network down")
                if title == "missing_track":
                    return _FakeResp(404)
                return _FakeResp(
                    200,
                    {"syncedLyrics": f"[00:01.00]Lyrics for {title}\n[00:05.00]More text"},
                )

            svc = ls.LyricsService(cache_path=cache_file, max_entries=2, max_bytes=4096, http_get=_fake_get)
            try:
                # Offline errors return "offline" and must NOT persist to disk cache
                r_off = svc.fetch_lyrics(artist="A", title="offline_track")
                self.assertEqual(r_off.status, "offline")
                self.assertFalse(cache_file.exists())

                # 404 is cached in memory only (not written to disk)
                r_404_1 = svc.fetch_lyrics(artist="A", title="missing_track")
                self.assertEqual(r_404_1.status, "not_found")
                calls_after_first_404 = calls["n"]
                r_404_2 = svc.fetch_lyrics(artist="A", title="missing_track")
                self.assertEqual(r_404_2.status, "not_found")
                self.assertEqual(calls["n"], calls_after_first_404)
                self.assertFalse(cache_file.exists())

                # Positive results persist and respect max_entries=2
                r1 = svc.fetch_lyrics(artist="A", title="t1")
                r2 = svc.fetch_lyrics(artist="A", title="t2")
                r3 = svc.fetch_lyrics(artist="A", title="t3")
                self.assertEqual(r1.status, "found")
                self.assertEqual(r2.status, "found")
                self.assertEqual(r3.status, "found")

                data = json.loads(cache_file.read_text(encoding="utf-8"))
                self.assertEqual(len(data["entries"]), 2)
                joined_keys = " ".join(data["entries"].keys())
                self.assertNotIn("|t1|", joined_keys)
                self.assertIn("|t2|", joined_keys)
                self.assertIn("|t3|", joined_keys)

                # Cache hit skips network
                prev_calls = calls["n"]
                r3_cached = svc.fetch_lyrics(artist="A", title="t3")
                self.assertEqual(r3_cached.source, "cache")
                self.assertEqual(calls["n"], prev_calls)
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
