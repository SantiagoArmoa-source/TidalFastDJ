from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dj_brain
import dj_memory
import dj_session
from audio_engine import AudioEngine
from tidal_engine import StreamInfo, TrackMetadata


class _FakeMpvPlayer:
    def __init__(self, **_kw):
        self._volume = 100.0
        self.pause = False
        self.idle_active = True
        self.time_pos = 0.0
        self.duration = 120.0
        self.time_remaining = 60.0
        self.audio_device = "auto"
        self.audio_exclusive = False
        self.audio_device_list = []
        self.mute = False
        self.af = ""
        self.play_calls: list[str] = []
        self._callbacks: dict[str, list[Any]] = {}

    @property
    def volume(self):
        return self._volume

    @volume.setter
    def volume(self, val):
        self._volume = val

    def event_callback(self, name):
        def _decorator(fn):
            self._callbacks.setdefault(name, []).append(fn)
            return fn
        return _decorator

    def emit(self, name: str, event: Any) -> None:
        for fn in list(self._callbacks.get(name, [])):
            fn(event)

    def command(self, *_args):
        pass

    def play(self, src):
        self.play_calls.append(src)
        self.idle_active = False

    def stop(self):
        self.idle_active = True

    def terminate(self):
        pass


class AudioAndSessionTests(unittest.TestCase):
    def test_eq_lavfi_bypass_and_filter_string(self) -> None:
        fake_mpv = SimpleNamespace(MPV=_FakeMpvPlayer, MpvEventEndFile=SimpleNamespace(EOF=0))
        with patch("audio_engine._import_mpv", return_value=fake_mpv):
            eng = AudioEngine(initial_volume=100.0)
            try:
                self.assertEqual(eng.build_lavfi_eq_string(), "")
                eng.set_eq_band(0, 6.0)
                eq_str = eng.build_lavfi_eq_string()
                self.assertEqual(eq_str, "lavfi=[equalizer=f=60:t=o:w=1:g=6.0]")
                eng.set_eq_enabled(False)
                self.assertEqual(eng.build_lavfi_eq_string(), "")
                eng.set_eq_enabled(True)
                eng.reset_eq()
                self.assertEqual(eng.build_lavfi_eq_string(), "")
            finally:
                eng.close()

    def test_duck_cancel_on_stop_voice_and_zero_volume(self) -> None:
        fake_mpv = SimpleNamespace(MPV=_FakeMpvPlayer, MpvEventEndFile=SimpleNamespace(EOF=0))
        with tempfile.TemporaryDirectory() as tmp:
            mp3 = Path(tmp) / "voice.mp3"
            mp3.write_bytes(b"ID3test")
            with patch("audio_engine._import_mpv", return_value=fake_mpv):
                eng = AudioEngine(initial_volume=80.0)
                try:
                    t = threading.Thread(
                        target=eng.duck_and_speak,
                        args=(mp3,),
                        kwargs={"duck_level": 20.0, "fade_down_seconds": 0.4, "fade_up_seconds": 0.05},
                        daemon=True,
                    )
                    t.start()
                    time.sleep(0.08)
                    eng.stop_voice()
                    t.join(timeout=2.0)
                    self.assertFalse(t.is_alive())
                    self.assertEqual(eng.voice_player.play_calls, [])
                    self.assertEqual(eng.music_player.volume, 80.0)

                    # Volumen 0.0 no se trata como falsy
                    eng._base_volume = 80.0
                    eng.music_player.volume = 0.0
                    seen_starts: list[float] = []
                    orig_ramp = eng._ramp_music_volume

                    def spy_ramp(s, e, d, steps=18, *, cancel_check=None):
                        seen_starts.append(s)
                        return orig_ramp(s, e, 0.0, steps=1, cancel_check=cancel_check)

                    eng._ramp_music_volume = spy_ramp  # type: ignore[method-assign]
                    threading.Thread(
                        target=lambda: (time.sleep(0.05), eng._voice_finished.set()),
                        daemon=True,
                    ).start()
                    eng.duck_and_speak(mp3, duck_level=25.0, fade_down_seconds=0.0, fade_up_seconds=0.0)
                    self.assertEqual(seen_starts[0], 0.0)
                finally:
                    eng.close()

    def test_dj_session_races_eof_and_voice_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = dj_memory.DJMemory(path=Path(tmp) / "mem.json")
            tidal = MagicMock()
            audio = MagicMock()
            audio.is_playing = True
            audio.get_status.return_value = {
                "idle": True,
                "paused": False,
                "position": 0.0,
                "duration": 200.0,
                "time_remaining": 5.0,
                "base_volume": 100.0,
                "voice_volume": 100.0,
            }
            voice = MagicMock()
            voice.voice_name = "es-AR-ElenaNeural"
            voice.short_dj_name = "DJ Elena"
            voice.muted = False

            states: list[tuple[str, str]] = []
            sess = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=None,
                voice=voice,
                auto_dj=False,
                on_state_change=lambda st, msg: states.append((st, msg)),
            )
            try:
                # 1. play_pause en modo puro sin Gemini no produce error
                sess.play_pause()
                self.assertEqual(states[-1][0], "idle")

                # 2. Race play_manual_track A lento vs B rápido
                tr_a = TrackMetadata(1, "Track A", "Artist A", "Alb", 180, None)
                tr_b = TrackMetadata(2, "Track B", "Artist B", "Alb", 180, None)
                gate_a = threading.Event()

                def fake_stream(tid: int) -> StreamInfo:
                    if tid == 1:
                        gate_a.wait(timeout=2.0)
                        return StreamInfo("https://a", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_a)
                    return StreamInfo("https://b", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_b)

                tidal.get_track_stream.side_effect = fake_stream
                ta = threading.Thread(target=sess.play_manual_track, args=(tr_a,), daemon=True)
                ta.start()
                time.sleep(0.05)
                sess.play_manual_track(tr_b)
                gate_a.set()
                ta.join(timeout=2.0)
                self.assertIsNotNone(sess._current_stream)
                assert sess._current_stream is not None
                self.assertEqual(sess._current_stream.metadata.track_id, 2)
                self.assertEqual([c.args[0] for c in audio.play_music.call_args_list], ["https://b"])

                # 3. Todas las pistas restantes fallando -> estado error
                tidal.get_track_stream.side_effect = RuntimeError("stream down")
                sess._play_index_in_current_block(0)
                self.assertEqual(states[-1][0], "error")

                # 4. _speak_block_intro cancelado por stop_session durante 0.45s
                voice.speak_file.reset_mock()
                ti = threading.Thread(
                    target=sess._speak_block_intro,
                    args=(Path(tmp) / "v.mp3", "TAG", sess._block_generation, sess._play_request_seq),
                    daemon=True,
                )
                ti.start()
                time.sleep(0.05)
                sess.stop_session()
                ti.join(timeout=1.5)
                self.assertEqual(voice.speak_file.call_count, 0)
            finally:
                sess.shutdown()

            # 5. Monitor sin corte a 5s, backoff de prefetch, EOF reset y propagación de voz
            brain = MagicMock()
            brain.generate_block.return_value = (
                dj_brain.CuratedBlockPlan(
                    vibe_title="Test",
                    vibe_tag="TEST",
                    script="Hola!",
                    tracks=[dj_brain.TrackCandidate(artist="X", title="Y")],
                ),
                "rotacion_y_afines",
            )
            tidal.get_taste_profile.return_value = {"artists": [], "secondary_artists": [], "tracks": [], "genres": []}
            tidal.sample_taste_profile.return_value = {"artists": [], "secondary_artists": [], "tracks": [], "genres": []}
            tidal.resolve_block_tracks.return_value = [tr_a]
            tidal.get_track_stream.side_effect = lambda _tid: StreamInfo(
                "https://a", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_a
            )
            voice.synthesize.return_value = Path(tmp) / "v.mp3"

            sess2 = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=brain,
                voice=voice,
                auto_dj=True,
            )
            try:
                sess2._current_block = dj_session.CuratedBlock(
                    "V", "TAG", "rotacion_y_afines", "Hola", [tr_a], None, "inicio"
                )
                sess2._current_index = 0
                sess2._current_stream = StreamInfo("https://a", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_a)
                sess2._block_generation = 1
                sess2._prefetched_for_gen = 1
                sess2._auto_advance_triggered_gen = -1
                audio.get_status.return_value["idle"] = False
                sess2._monitor_tick()
                self.assertEqual(sess2._auto_advance_triggered_gen, -1)

                # _on_audio_eof resetea _auto_advance_triggered_gen si _run_block_transition devuelve False
                sess2._run_block_transition = MagicMock(return_value=False)  # type: ignore[method-assign]
                sess2._on_audio_eof()
                self.assertEqual(sess2._auto_advance_triggered_gen, -1)

                # Propagación de voice_name
                sess2._build_curated_block(mode="inicio")
                self.assertEqual(brain.generate_block.call_args.kwargs["voice_name"], "es-AR-ElenaNeural")
                sess2.speak_now()
                self.assertEqual(
                    brain.generate_live_intervention.call_args.kwargs["voice_name"],
                    "es-AR-ElenaNeural",
                )

                # Backoff de prefetch tras fallo
                sess2._prefetched_for_gen = -1
                sess2._prefetched_block = None
                sess2._build_curated_block = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
                sess2._maybe_start_prefetch(1)
                sess2._prefetch_done.wait(timeout=2.0)
                self.assertGreater(sess2._prefetch_retry_after, time.monotonic())
            finally:
                sess2.shutdown()

    def test_block_transition_abort_manual_seed_isolation_and_profile_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = dj_memory.DJMemory(path=Path(tmp) / "mem.json")
            tidal = MagicMock()
            audio = MagicMock()
            audio.is_playing = True
            audio.get_status.return_value = {"idle": False, "paused": False, "position": 10.0, "duration": 200.0}
            voice = MagicMock()
            voice.voice_name = "es-AR-ElenaNeural"
            voice.short_dj_name = "DJ Elena"
            voice.muted = True
            brain = MagicMock()
            tr_a = TrackMetadata(1, "Track A", "Artist A", "Alb", 180, None)
            tr_b = TrackMetadata(2, "Track B", "Artist B", "Alb", 180, None)

            tidal.get_taste_profile.return_value = {"artists": [], "secondary_artists": [], "tracks": [], "genres": []}
            tidal.sample_taste_profile.return_value = {"artists": [], "secondary_artists": [], "tracks": [], "genres": []}
            tidal.resolve_block_tracks.return_value = [tr_a]
            tidal.get_track_stream.return_value = StreamInfo("https://a", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_a)
            brain.generate_block.return_value = (
                dj_brain.CuratedBlockPlan(vibe_title="V", vibe_tag="TAG", script="Hola!", tracks=[dj_brain.TrackCandidate(artist="Artist A", title="Track A")]),
                "rotacion_y_afines",
            )

            sess = dj_session.DJSession(tidal=tidal, audio=audio, memory=mem, brain=brain, voice=voice, auto_dj=True)
            try:
                # 1. TTL 30 min en _ensure_taste_profile evita refresco repetido aunque pasen >= 5 sets
                sess._ensure_taste_profile()
                sess._sets_since_profile_refresh = 10
                sess._ensure_taste_profile()
                self.assertEqual(tidal.get_taste_profile.call_count, 1)

                # 2. _manual_seed_context separado de _active_prompt (play_manual_track no fuerza user_prompt)
                sess.play_manual_track(tr_b, source_title="Alb")
                self.assertEqual(sess._active_prompt, "")
                self.assertIn("Artist B - Track B", sess._manual_seed_context)
                sess._build_curated_block(mode="continuidad")
                self.assertEqual(brain.generate_block.call_args.kwargs["user_prompt"], "")
                self.assertIn("Artist B - Track B", brain.generate_block.call_args.kwargs["manual_seed_context"])

                # 3. _run_block_transition aborta antes de _activate_block si stop_session ocurre durante _build_curated_block
                in_build = threading.Event()
                release_build = threading.Event()

                def slow_build(*, mode: str, user_prompt: str = ""):
                    in_build.set()
                    release_build.wait(timeout=2.0)
                    return dj_session.CuratedBlock("V", "TAG", "rotacion_y_afines", "Hi", [tr_a], None, mode)

                sess._build_curated_block = slow_build  # type: ignore[method-assign]
                sess._activate_block = MagicMock()  # type: ignore[method-assign]
                res_holder: list[bool] = []
                t = threading.Thread(target=lambda: res_holder.append(sess._run_block_transition(mode="inicio")), daemon=True)
                t.start()
                in_build.wait(timeout=2.0)
                sess.stop_session()
                release_build.set()
                t.join(timeout=2.0)
                self.assertEqual(res_holder, [False])
                self.assertEqual(sess._activate_block.call_count, 0)

                # 4. _activate_block NO acredita set_started si ninguna pista tiene stream reproducible
                sess2 = dj_session.DJSession(tidal=tidal, audio=audio, memory=mem, brain=brain, voice=voice, auto_dj=True)
                try:
                    sets_before = mem.get_stats()["sets_started"]
                    tidal.get_track_stream.side_effect = RuntimeError("no stream")
                    fail_block = dj_session.CuratedBlock("Fail", "TAG", "rotacion_y_afines", "Hi", [tr_a, tr_b], None, "inicio")
                    with self.assertRaises(RuntimeError):
                        sess2._activate_block(fail_block)
                    self.assertEqual(mem.get_stats()["sets_started"], sets_before)

                    # 5. _play_index_in_current_block hace fallback si audio.play_music falla en la primera pista
                    tidal.get_track_stream.side_effect = lambda tid: StreamInfo(
                        f"https://{tid}", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr_a if tid == 1 else tr_b
                    )
                    audio.play_music.reset_mock()
                    audio.play_music.side_effect = [RuntimeError("mpv open failed"), None]
                    sess2._current_block = dj_session.CuratedBlock("Ok", "TAG", "rotacion_y_afines", "Hi", [tr_a, tr_b], None, "inicio")
                    sess2._block_generation = 1
                    sess2._play_index_in_current_block(0)
                    self.assertEqual(sess2.current_index, 1)
                    self.assertEqual(audio.play_music.call_count, 2)
                finally:
                    sess2.shutdown()
            finally:
                sess.shutdown()

    def test_delayed_voice_end_event_ignored_and_concurrent_voice_prune(self) -> None:
        from voice_engine import MAX_CACHED_MP3, VoiceEngine

        fake_mpv = SimpleNamespace(MPV=_FakeMpvPlayer, MpvEventEndFile=SimpleNamespace(EOF=0, STOP=2))
        with tempfile.TemporaryDirectory() as tmp:
            with patch("audio_engine._import_mpv", return_value=fake_mpv):
                eng = AudioEngine(initial_volume=100.0)
                try:
                    # 1. STOP (reason=2) rezagado con idle_active=False y _voice_armed_token=1 se ignora
                    eng._voice_finished.clear()
                    with eng._state_lock:
                        eng._voice_armed_token = 1
                    eng.voice_player.idle_active = False
                    eng.voice_player.emit("end-file", SimpleNamespace(data=SimpleNamespace(reason=2)))
                    self.assertFalse(eng._voice_finished.is_set())
                    self.assertEqual(eng._voice_armed_token, 1)

                    # 2. EOF (reason=0) con idle_active=False y _voice_armed_token=1 activa _voice_finished y resetea token
                    eng.voice_player.emit("end-file", SimpleNamespace(data=SimpleNamespace(reason=0)))
                    self.assertTrue(eng._voice_finished.is_set())
                    self.assertEqual(eng._voice_armed_token, 0)

                    # Concurrencia en VoiceEngine._prune_cache() sin FileNotFoundError
                    ve = VoiceEngine(eng, cache_dir=Path(tmp) / "vcache")
                    ve.cache_dir.mkdir(parents=True, exist_ok=True)
                    for i in range(MAX_CACHED_MP3 + 12):
                        (ve.cache_dir / f"v_{i}.mp3").write_bytes(b"MP3" * 100)
                    errors: list[Exception] = []

                    def pruner() -> None:
                        try:
                            for _ in range(10):
                                ve._prune_cache()
                        except Exception as exc:
                            errors.append(exc)

                    threads = [threading.Thread(target=pruner) for _ in range(6)]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=3.0)
                    self.assertEqual(errors, [])
                    self.assertLessEqual(len(list(ve.cache_dir.glob("*.mp3"))), MAX_CACHED_MP3)
                finally:
                    eng.close()

    def test_voice_engine_cache_hit_vs_prune_concurrency(self) -> None:
        import os
        from voice_engine import MAX_CACHED_MP3, VoiceEngine

        with tempfile.TemporaryDirectory(prefix="tf_voice_race_") as tmp:
            cache_dir = Path(tmp) / "vcache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            ve = VoiceEngine(MagicMock(), cache_dir=cache_dir)

            text = "Hola prueba concurrente"
            target = ve._cache_path_for(ve.voice_name, ve.rate, text)
            base_mtime = time.time() - 500.0
            for i in range(MAX_CACHED_MP3 + 10):
                p = cache_dir / f"stale_{i:02d}.mp3"
                p.write_bytes(b"MP3DATA" * 80)
                os.utime(p, (base_mtime + i, base_mtime + i))

            # El target tiene el mtime más reciente para permanecer en los top 16
            target.write_bytes(b"MP3TARGET" * 80)
            now = time.time() + 10.0
            os.utime(target, (now, now))

            errors: list[Exception] = []
            barrier = threading.Barrier(6)

            def synth_worker() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(25):
                        res = ve.synthesize(text)
                        if res != target:
                            raise AssertionError(f"Ruta inesperada: {res}")
                except Exception as exc:
                    errors.append(exc)

            def prune_worker() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(25):
                        ve._prune_cache()
                except Exception as exc:
                    errors.append(exc)

            with patch("voice_engine.edge_tts.Communicate") as mock_comm:
                threads = [
                    *[threading.Thread(target=synth_worker) for _ in range(3)],
                    *[threading.Thread(target=prune_worker) for _ in range(3)],
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10.0)
                self.assertEqual(errors, [])
                self.assertEqual(mock_comm.call_count, 0)
                self.assertTrue(target.is_file())
                self.assertLessEqual(len(list(cache_dir.glob("*.mp3"))), MAX_CACHED_MP3)


if __name__ == "__main__":
    unittest.main()
