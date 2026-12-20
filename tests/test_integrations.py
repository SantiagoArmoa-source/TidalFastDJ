from __future__ import annotations

import json
import logging
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import integrations as integ
import user_prefs


class _FakePipe:
    def __init__(self, replies: Optional[list[bytes]] = None) -> None:
        self.writes: list[bytes] = []
        self._buf = bytearray(b"".join(replies or []))
        self.closed = False

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def read(self, n: int) -> bytes:
        if n <= 0 or not self._buf:
            return b""
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeHttpResp:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class IntegrationsTests(unittest.TestCase):
    def test_user_prefs_integration_toggles_default_false_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            self.assertFalse(prefs.discord_rpc_enabled)
            self.assertFalse(prefs.scrobble_listenbrainz_enabled)
            self.assertFalse(prefs.scrobble_lastfm_enabled)

            prefs.update(
                immediate=True,
                discord_rpc_enabled=True,
                scrobble_listenbrainz_enabled=True,
                scrobble_lastfm_enabled=False,
            )
            reloaded = user_prefs.UserPreferences(file_path=pfile)
            self.assertTrue(reloaded.discord_rpc_enabled)
            self.assertTrue(reloaded.scrobble_listenbrainz_enabled)
            self.assertFalse(reloaded.scrobble_lastfm_enabled)
            prefs.close()
            reloaded.close()

    def test_discord_ipc_framing_and_offline_backoff(self) -> None:
        now = [100.0]
        pipe = _FakePipe()
        open_attempts = {"n": 0}

        def _offline_open(_path: str):
            open_attempts["n"] += 1
            return None

        offline_client = integ.DiscordIPCClient(
            client_id_getter=lambda: "1234567890",
            pipe_opener=_offline_open,
            platform_name="Windows",
            time_fn=lambda: now[0],
        )
        self.assertFalse(offline_client.set_activity(artist="A", title="T", is_playing=True))
        first_attempts = open_attempts["n"]
        self.assertGreater(first_attempts, 0)
        # During backoff window, no repeated pipe open attempts happen
        self.assertFalse(offline_client.set_activity(artist="A", title="T", is_playing=True))
        self.assertEqual(open_attempts["n"], first_attempts)
        # After backoff elapses, retries cleanly
        now[0] += 20.0
        self.assertFalse(offline_client.set_activity(artist="A", title="T", is_playing=True))
        self.assertGreater(open_attempts["n"], first_attempts)

        online_client = integ.DiscordIPCClient(
            client_id_getter=lambda: "1234567890",
            pipe_opener=lambda _p: pipe,
            platform_name="Windows",
            time_fn=lambda: now[0],
        )
        # Preload READY + SET_ACTIVITY replies so both handshake and drain consume them
        ready_frame = integ.encode_discord_frame(integ.DISCORD_OP_FRAME, {"cmd": "DISPATCH", "evt": "READY"})
        ack_frame = integ.encode_discord_frame(integ.DISCORD_OP_FRAME, {"cmd": "SET_ACTIVITY", "evt": None})
        pipe._buf.extend(ready_frame + ack_frame)
        self.assertTrue(online_client.set_activity(artist="Daft Punk", title="One More Time", album="Discovery"))
        self.assertEqual(len(pipe._buf), 0)
        self.assertEqual(len(pipe.writes), 2)
        op0, ln0 = struct.unpack("<II", pipe.writes[0][:8])
        self.assertEqual(op0, integ.DISCORD_OP_HANDSHAKE)
        hs = json.loads(pipe.writes[0][8 : 8 + ln0].decode("utf-8"))
        self.assertEqual(hs["client_id"], "1234567890")
        op1, ln1 = struct.unpack("<II", pipe.writes[1][:8])
        self.assertEqual(op1, integ.DISCORD_OP_FRAME)
        act = json.loads(pipe.writes[1][8 : 8 + ln1].decode("utf-8"))
        self.assertEqual(act["cmd"], "SET_ACTIVITY")
        self.assertEqual(act["args"]["activity"]["details"], "One More Time")
        online_client.disconnect()
        self.assertTrue(pipe.closed)

        # Handshake ERROR payload is rejected and triggers disconnect + backoff
        err_frame = integ.encode_discord_frame(
            integ.DISCORD_OP_FRAME,
            {"evt": "ERROR", "data": {"code": 4000, "message": "Invalid Client ID"}},
        )
        err_pipe = _FakePipe([err_frame])
        rejected_client = integ.DiscordIPCClient(
            client_id_getter=lambda: "bad-id",
            pipe_opener=lambda _p: err_pipe,
            platform_name="Windows",
            time_fn=lambda: now[0],
        )
        self.assertFalse(rejected_client.set_activity(artist="A", title="T"))
        self.assertTrue(err_pipe.closed)

    def test_lastfm_http200_error_and_retry_queue_drops_4xx_and_disabled(self) -> None:
        secret_sk = "SUPER_SECRET_SK_888"
        mode = {"lb": 500, "lfm": 200}

        def _fake_post(url, json=None, data=None, headers=None, timeout=None):
            if "listenbrainz" in url:
                return _FakeHttpResp(mode["lb"])
            if "audioscrobbler" in url:
                if mode["lfm"] == 200:
                    return _FakeHttpResp(200, {"error": 9, "message": f"Invalid session {secret_sk}"})
                return _FakeHttpResp(mode["lfm"])
            return _FakeHttpResp(200)

        mgr = integ.IntegrationsManager(
            discord_enabled=False,
            listenbrainz_enabled=True,
            lastfm_enabled=True,
            credentials_getter=lambda: {
                "listenbrainz_token": "LB_TOK",
                "lastfm_api_key": "KEY",
                "lastfm_api_secret": "SEC",
                "lastfm_session_key": secret_sk,
            },
            http_post=_fake_post,
            start_worker=False,
        )
        try:
            track = integ.ActiveTrack(artist="A", title="T", duration_sec=180.0, started_at=1, play_id="p1")
            with self.assertLogs("integrations", level=logging.WARNING) as cm:
                # Last.fm HTTP 200 with JSON error body is treated as permanent drop (not retried)
                self.assertEqual(mgr._submit_lastfm(track, method="track.scrobble"), "drop")
                self.assertEqual(mgr.get_retry_queue_size(), 0)

                # ListenBrainz 500 queues once, then permanent 403 drops it from retry queue
                self.assertEqual(mgr._submit_listenbrainz(track, listen_type="single"), "retry")
                self.assertEqual(mgr.get_retry_queue_size(), 1)
                mode["lb"] = 403
                self.assertEqual(mgr.flush_retry_queue(), 0)
                self.assertEqual(mgr.get_retry_queue_size(), 0)

                # Queued item for a subsequently disabled service is dropped cleanly
                mode["lb"] = 500
                self.assertEqual(mgr._submit_listenbrainz(track, listen_type="single"), "retry")
                self.assertEqual(mgr.get_retry_queue_size(), 1)
                mgr.set_enabled(scrobble_listenbrainz_enabled=False)
                self.assertEqual(mgr.flush_retry_queue(), 0)
                self.assertEqual(mgr.get_retry_queue_size(), 0)

            self.assertNotIn(secret_sk, "\n".join(cm.output))
        finally:
            mgr.close()

    def test_scrobble_thresholds_dedup_retry_queue_and_no_secret_logging(self) -> None:
        self.assertIsNone(integ.scrobble_threshold_sec(29.0))
        self.assertEqual(integ.scrobble_threshold_sec(180.0), 90.0)
        self.assertEqual(integ.scrobble_threshold_sec(600.0), 240.0)

        now = [0.0]
        posts: list[tuple[str, dict]] = []
        fail_next = {"lb": False}
        secret_tok = "SUPER_SECRET_LB_TOKEN_XYZ"
        secret_lfm = "SUPER_SECRET_LFM_SECRET_999"

        def _fake_post(url, json=None, data=None, headers=None, timeout=None):
            posts.append((url, {"json": json, "data": data, "headers": headers}))
            if "listenbrainz" in url and fail_next["lb"]:
                raise requests.ConnectionError("transient")
            if "listenbrainz" in url and json and json.get("listen_type") == "single" and fail_next["lb"] == "500":
                return _FakeHttpResp(500)
            if "audioscrobbler" in url and data and data.get("method") == "track.scrobble":
                return _FakeHttpResp(403)
            return _FakeHttpResp(200)

        mgr = integ.IntegrationsManager(
            discord_enabled=False,
            listenbrainz_enabled=True,
            lastfm_enabled=True,
            credentials_getter=lambda: {
                "listenbrainz_token": secret_tok,
                "lastfm_api_key": "KEY123",
                "lastfm_api_secret": secret_lfm,
                "lastfm_session_key": "SK456",
            },
            http_post=_fake_post,
            start_worker=False,
            time_fn=lambda: now[0],
        )
        try:
            with self.assertLogs("integrations", level=logging.WARNING) as cm:
                # Track too short (< 30s) never scrobbles
                mgr.on_track_started(artist="Short", title="Skit", duration_sec=20.0)
                for _ in range(5):
                    now[0] += 4.5
                    mgr.on_playback_progress(position_sec=20.0, duration_sec=20.0, is_playing=True)
                scrobble_posts = [p for p in posts if (p[1]["json"] or {}).get("listen_type") == "single"]
                self.assertEqual(len(scrobble_posts), 0)

                # Long track (120s -> threshold 60s): triggers exactly once
                posts.clear()
                mgr.on_track_started(artist="Artist", title="Song", album="Alb", duration_sec=120.0)
                # Before threshold (50s < 60s)
                for _ in range(10):
                    now[0] += 5.0
                    mgr.on_playback_progress(position_sec=50.0, duration_sec=120.0, is_playing=True)
                self.assertEqual(len([p for p in posts if (p[1]["json"] or {}).get("listen_type") == "single"]), 0)

                # Transient failure queues scrobble for retry
                fail_next["lb"] = True
                for _ in range(3):
                    now[0] += 5.0
                    mgr.on_playback_progress(position_sec=65.0, duration_sec=120.0, is_playing=True)
                self.assertEqual(mgr.get_retry_queue_size(), 1)
                # Deduplicated on continued playback
                now[0] += 5.0
                mgr.on_playback_progress(position_sec=70.0, duration_sec=120.0, is_playing=True)
                self.assertEqual(mgr.get_retry_queue_size(), 1)

                # Flush succeeds when network recovers
                fail_next["lb"] = False
                self.assertEqual(mgr.flush_retry_queue(), 1)
                self.assertEqual(mgr.get_retry_queue_size(), 0)

            log_blob = "\n".join(cm.output)
            self.assertNotIn(secret_tok, log_blob)
            self.assertNotIn(secret_lfm, log_blob)
            self.assertNotIn("SK456", log_blob)
        finally:
            mgr.close()


if __name__ == "__main__":
    unittest.main()
