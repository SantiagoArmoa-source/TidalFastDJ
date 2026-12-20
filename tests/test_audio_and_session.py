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
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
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
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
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

    def test_manual_queue_ordering_drain_before_block_and_peek_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            tidal = MagicMock()
            audio = MagicMock()
            audio.is_playing = True
            audio.get_status.return_value = {"idle": False, "paused": False, "position": 40.0, "duration": 200.0}
            voice = MagicMock()
            voice.muted = True

            tr_b1 = TrackMetadata(1, "Block 1", "A", "Alb", 180, None)
            tr_b2 = TrackMetadata(2, "Block 2", "B", "Alb", 180, None)
            tr_q1 = TrackMetadata(10, "Queue End", "Q1", "Alb", 180, None)
            tr_q2 = TrackMetadata(20, "Queue Next", "Q2", "Alb", 180, None)

            def _stream(tid: int) -> StreamInfo:
                mapping = {1: tr_b1, 2: tr_b2, 10: tr_q1, 20: tr_q2}
                return StreamInfo(f"https://{tid}", False, None, "audio/flac", "LOSSLESS", 16, 44100, mapping[tid])

            tidal.get_track_stream.side_effect = _stream
            tidal.preferred_quality_name = "LOSSLESS"

            queue_events: list[list[int]] = []
            sess = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=None,
                voice=voice,
                auto_dj=False,
                on_queue_change=lambda items: queue_events.append([t.track_id for t in items]),
            )
            try:
                block = dj_session.CuratedBlock("Mix", "TAG", "p", "Hi", [tr_b1, tr_b2], None, "inicio")
                sess._current_block = block
                sess._current_index = 0
                sess._current_stream = _stream(1)
                sess._block_generation = 1

                sess.enqueue_end(tr_q1)
                sess.enqueue_next(tr_q2)
                self.assertEqual([t.track_id for t in sess.get_manual_queue()], [20, 10])
                # _peek_next_track_unlocked prioriza la cola manual (preloader)
                self.assertEqual(sess._peek_next_track_unlocked().track_id, 20)

                # next_track drena primero Q2, luego Q1, sin mutar _current_block/_current_index
                sess.next_track()
                self.assertEqual(sess._current_stream.metadata.track_id, 20)
                self.assertEqual(sess._current_index, 0)
                self.assertIs(sess._current_block, block)

                sess._on_audio_eof()
                self.assertEqual(sess._current_stream.metadata.track_id, 10)
                self.assertEqual(sess._current_index, 0)
                self.assertEqual(sess.get_manual_queue(), [])

                # Una vez vacía la cola, retoma el índice siguiente del bloque activo (tr_b2)
                sess._on_audio_eof()
                self.assertEqual(sess._current_stream.metadata.track_id, 2)
                self.assertEqual(sess._current_index, 1)

                # remove_from_queue y clear_manual_queue
                sess.enqueue_end(tr_q1)
                sess.enqueue_end(tr_q2)
                removed = sess.remove_from_queue(0)
                self.assertEqual(removed.track_id, 10)
                self.assertEqual(sess.clear_manual_queue(), 1)
                self.assertEqual(sess.get_manual_queue(), [])
                self.assertTrue(queue_events)
            finally:
                sess.shutdown()

    def test_sleep_timer_time_and_end_of_block_fade_restore_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            tidal = MagicMock()
            audio = MagicMock()
            audio.is_playing = True
            audio.get_status.return_value = {"idle": False, "paused": False, "position": 10.0, "duration": 180.0}
            audio.fade_out_and_pause.return_value = True
            voice = MagicMock()
            voice.muted = True

            events: list[dict] = []
            sess = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=None,
                voice=voice,
                auto_dj=False,
                on_sleep_timer_change=lambda st: events.append(dict(st)),
            )
            try:
                # 1) Expiración por tiempo llama voice.stop_speaking() y fade_out_and_pause()
                sess.set_sleep_timer("15m", duration_seconds=0.05, fade_seconds=0.0)
                self.assertTrue(sess.get_sleep_timer_state()["active"])
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and sess.get_sleep_timer_state()["active"]:
                    time.sleep(0.01)
                self.assertFalse(sess.get_sleep_timer_state()["active"])
                voice.stop_speaking.assert_called()
                audio.fade_out_and_pause.assert_called()

                # 2) Cancelación explícita impide expiración
                audio.fade_out_and_pause.reset_mock()
                sess.set_sleep_timer("15m", duration_seconds=0.15, fade_seconds=0.0)
                sess.cancel_sleep_timer()
                self.assertFalse(sess.get_sleep_timer_state()["active"])
                time.sleep(0.2)
                audio.fade_out_and_pause.assert_not_called()

                # 3) Fin del bloque actual dispara fade-out al terminar el último tema
                tr1 = TrackMetadata(1, "Last Track", "Art", "Alb", 180, None)
                sess._current_block = dj_session.CuratedBlock("B", "TAG", "p", "Hi", [tr1], None, "inicio")
                sess._current_index = 0
                sess._block_generation = 1
                sess.set_sleep_timer("end_of_block", fade_seconds=0.0)
                sess._on_audio_eof()
                audio.fade_out_and_pause.assert_called_once()
                self.assertFalse(sess.get_sleep_timer_state()["active"])

                # 4) shutdown() cancela timer pendiente
                audio.fade_out_and_pause.reset_mock()
                sess.set_sleep_timer("30m", duration_seconds=0.15, fade_seconds=0.0)
                sess.shutdown()
                self.assertFalse(sess.get_sleep_timer_state()["active"])
                time.sleep(0.2)
                audio.fade_out_and_pause.assert_not_called()
            finally:
                sess.shutdown()

    def test_audio_engine_fade_out_and_pause_restores_base_volume_and_cancels(self) -> None:
        eng = AudioEngine.__new__(AudioEngine)
        eng._state_lock = threading.Lock()
        eng._closed = False
        eng._is_ducking = False
        eng._base_volume = 78.0
        eng.music_player = MagicMock()
        eng.music_player.volume = 78.0
        eng.music_player.pause = False

        # Fade normal: pausa y restaura _base_volume
        with patch("audio_engine.time.sleep", return_value=None):
            ok = eng.fade_out_and_pause(duration_seconds=0.05)
        self.assertTrue(ok)
        self.assertTrue(eng.music_player.pause)
        self.assertEqual(eng.music_player.volume, 78.0)

        # Fade cancelado: no pausa y restaura _base_volume
        eng.music_player.pause = False
        eng.music_player.volume = 78.0
        calls = {"n": 0}

        def _cancel() -> bool:
            calls["n"] += 1
            return calls["n"] >= 3

        with patch("audio_engine.time.sleep", return_value=None):
            ok2 = eng.fade_out_and_pause(duration_seconds=0.05, cancel_check=_cancel)
        self.assertFalse(ok2)
        self.assertFalse(eng.music_player.pause)
        self.assertEqual(eng.music_player.volume, 78.0)

    def test_sync_likes_to_tidal_opt_in_and_save_block_playlist(self) -> None:
        from tidal_engine import PlaylistSummary, TidalEngineError

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            tidal = MagicMock()
            audio = MagicMock()
            voice = MagicMock()
            tr1 = TrackMetadata(101, "Song One", "Artist One", "Alb", 180, None)
            tr2 = TrackMetadata(102, "Song Two", "Artist Two", "Alb", 180, None)
            stream1 = StreamInfo("https://1", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr1)

            sess = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=None,
                voice=voice,
                auto_dj=False,
                sync_likes_to_tidal=False,
            )
            try:
                sess._current_block = dj_session.CuratedBlock("Night Mix", "NIGHT", "p", "Hi", [tr1, tr2], None, "inicio")
                sess._current_stream = stream1

                # Off por defecto: suma XP local y NO llama TIDAL
                sess.like_current_track()
                time.sleep(0.05)
                self.assertEqual(mem.get_stats()["likes_count"], 1)
                tidal.add_favorite_track.assert_not_called()

                # On: llama add_favorite_track en segundo plano
                sync_done = threading.Event()
                tidal.add_favorite_track.side_effect = lambda _tid: (sync_done.set(), True)[1]
                sess.set_sync_likes_to_tidal(True)
                sess.like_current_track()
                self.assertTrue(sync_done.wait(timeout=2.0))
                tidal.add_favorite_track.assert_called_once_with(101)

                # Si la API falla, conserva XP local y no lanza excepción
                fail_done = threading.Event()
                statuses: list[str] = []
                sess.on_state_change = lambda _st, msg: statuses.append(msg)

                def _fail(_tid):
                    fail_done.set()
                    raise TidalEngineError("network down")

                tidal.add_favorite_track.side_effect = _fail
                xp_before = mem.xp
                sess.like_current_track()
                self.assertTrue(fail_done.wait(timeout=2.0))
                time.sleep(0.05)
                self.assertGreater(mem.xp, xp_before)
                self.assertTrue(any("sync TIDAL falló" in s for s in statuses))

                # Guardar bloque actual como playlist
                tidal.create_playlist_from_tracks.return_value = PlaylistSummary("pl-9", "Night Mix", "Me", 2)
                pl = sess.save_current_block_as_playlist()
                self.assertEqual(pl.playlist_id, "pl-9")
                tidal.create_playlist_from_tracks.assert_called_once_with(
                    "Night Mix",
                    "TidalFast AI DJ · NIGHT",
                    [101, 102],
                )
            finally:
                sess.shutdown()

    def test_replaygain_mapping_and_wasapi_exclusive_bit_perfect_bypass(self) -> None:
        fake_mpv = SimpleNamespace(MPV=_FakeMpvPlayer, MpvEventEndFile=SimpleNamespace(EOF=0))
        with tempfile.TemporaryDirectory() as tmp:
            mp3 = Path(tmp) / "voice.mp3"
            mp3.write_bytes(b"ID3test")
            with patch("audio_engine._import_mpv", return_value=fake_mpv):
                eng = AudioEngine(
                    initial_volume=90.0,
                    initial_wasapi_exclusive=False,
                    initial_replaygain_mode="track",
                )
                try:
                    self.assertEqual(eng.replaygain_mode, "track")
                    self.assertEqual(eng.music_player.replaygain, "track")
                    self.assertFalse(eng.replaygain_bypassed)

                    eng.set_replaygain_mode("album")
                    self.assertEqual(eng.music_player.replaygain, "album")

                    # Activar WASAPI Exclusivo fuerza replaygain="no" (Bit-Perfect)
                    eng.set_wasapi_exclusive(True)
                    self.assertEqual(eng.music_player.replaygain, "no")
                    self.assertTrue(eng.replaygain_bypassed)
                    self.assertTrue(eng.get_status()["replaygain_bypassed"])

                    # Cambiar modo en exclusivo conserva la preferencia pero sigue en "no"
                    eng.set_replaygain_mode("track")
                    self.assertEqual(eng.replaygain_mode, "track")
                    self.assertEqual(eng.music_player.replaygain, "no")

                    # Durante duck_and_speak con liberación temporal de exclusivo, replaygain sigue en "no"
                    seen_rg_during_duck: list[str] = []

                    def _spy_play(_src: str) -> None:
                        seen_rg_during_duck.append(eng.music_player.replaygain)
                        eng._voice_finished.set()

                    eng.voice_player.play = _spy_play
                    with patch("audio_engine.time.sleep", return_value=None):
                        eng.duck_and_speak(mp3, fade_down_seconds=0.0, fade_up_seconds=0.0)
                    self.assertEqual(seen_rg_during_duck, ["no"])
                    self.assertEqual(eng.music_player.replaygain, "no")

                    # Salir de exclusivo restaura el modo configurado
                    eng.set_wasapi_exclusive(False)
                    self.assertEqual(eng.music_player.replaygain, "track")
                    self.assertFalse(eng.replaygain_bypassed)

                    eng.set_replaygain_mode("off")
                    self.assertEqual(eng.music_player.replaygain, "no")
                finally:
                    eng.close()

    def test_transition_fade_out_order_restore_and_skip_guards(self) -> None:
        eng = AudioEngine.__new__(AudioEngine)
        eng._state_lock = threading.Lock()
        eng._closed = False
        eng._is_ducking = False
        eng._base_volume = 82.0
        eng.music_player = MagicMock()
        eng.music_player.volume = 82.0
        eng.music_player.idle_active = False
        eng.music_player.pause = False

        # Safeguard 1: on_faded() corre con volumen en 0.0 ANTES de restaurar _base_volume
        observed_vols: list[float] = []
        with patch("audio_engine.time.sleep", return_value=None):
            ok = eng.fade_out_for_transition(
                250,
                on_faded=lambda: observed_vols.append(float(eng.music_player.volume)),
            )
        self.assertTrue(ok)
        self.assertEqual(observed_vols, [0.0])
        self.assertEqual(eng.music_player.volume, 82.0)

        # Si on_faded lanza excepción, _base_volume igual se restaura
        def _boom() -> None:
            raise RuntimeError("switch failed")

        with patch("audio_engine.time.sleep", return_value=None):
            with self.assertRaises(RuntimeError):
                eng.fade_out_for_transition(250, on_faded=_boom)
        self.assertEqual(eng.music_player.volume, 82.0)

        # Con _is_ducking=True omite el fade y NO pisa el volumen ducked
        eng._is_ducking = True
        eng.music_player.volume = 18.0
        called_while_duck = []
        ok_duck = eng.fade_out_for_transition(250, on_faded=lambda: called_while_duck.append(True))
        self.assertFalse(ok_duck)
        self.assertEqual(called_while_duck, [True])
        self.assertEqual(eng.music_player.volume, 18.0)

        # Con cancel_check aborta sin llamar on_faded y restaura _base_volume
        eng._is_ducking = False
        eng.music_player.volume = 82.0
        n_checks = {"c": 0}

        def _cancel() -> bool:
            n_checks["c"] += 1
            return n_checks["c"] >= 3

        called_cancel = []
        with patch("audio_engine.time.sleep", return_value=None):
            ok_cancel = eng.fade_out_for_transition(
                500,
                on_faded=lambda: called_cancel.append(True),
                cancel_check=_cancel,
            )
        self.assertFalse(ok_cancel)
        self.assertEqual(called_cancel, [])
        self.assertEqual(eng.music_player.volume, 82.0)

        # Con _closed=True no hace nada y no llama on_faded
        eng._closed = True
        called_closed = []
        self.assertFalse(eng.fade_out_for_transition(250, on_faded=lambda: called_closed.append(True)))
        self.assertEqual(called_closed, [])

    def test_dj_session_transition_fade_and_device_profile_switch_order(self) -> None:
        import main_qt
        import user_prefs

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            tidal = MagicMock()
            audio = MagicMock()
            audio.is_playing = True
            audio.get_status.return_value = {
                "idle": False,
                "paused": False,
                "position": 10.0,
                "duration": 180.0,
                "time_remaining": 170.0,
                "base_volume": 90.0,
                "voice_volume": 100.0,
            }
            voice = MagicMock()
            voice.muted = True
            voice.voice_name = "es-AR-ElenaNeural"
            voice.short_dj_name = "DJ Elena"
            tr1 = TrackMetadata(1, "One", "A", "Alb", 180, None)
            tr2 = TrackMetadata(2, "Two", "B", "Alb", 180, None)
            tidal.get_track_stream.return_value = StreamInfo("https://2", False, None, "audio/flac", "LOSSLESS", 16, 44100, tr2)

            fade_calls: list[int] = []

            def _fake_fade(ms, *, on_faded=None, cancel_check=None):
                fade_calls.append(ms)
                if on_faded is not None:
                    on_faded()
                return True

            audio.fade_out_for_transition.side_effect = _fake_fade

            sess = dj_session.DJSession(
                tidal=tidal,
                audio=audio,
                memory=mem,
                brain=None,
                voice=voice,
                auto_dj=False,
                transition_fade_ms=500,
            )
            try:
                sess._current_block = dj_session.CuratedBlock("Mix", "MIX", "p", "Hi", [tr1, tr2], None, "inicio")
                sess._current_index = 0
                sess.next_track()
                audio.play_music.assert_called_once()
                self.assertEqual(fade_calls, [500])

                sess.stop_session()
                audio.stop_music.assert_called_once()
                self.assertEqual(fade_calls, [500, 500])
            finally:
                sess.shutdown()

            # Verificar orden seguro de aplicación de device_profiles en main_qt._handle_audio_device_change
            pfile = Path(tmp) / "prefs.json"
            prefs = user_prefs.UserPreferences(file_path=pfile)
            prefs.save_device_profile(
                "wasapi/dac",
                eq_enabled=False,
                eq_gains=[3.0] * 10,
                wasapi_exclusive=True,
                replaygain_mode="album",
                immediate=True,
            )
            call_order: list[tuple[str, Any]] = []
            app_ctrl = main_qt.TidalFastQtApp.__new__(main_qt.TidalFastQtApp)
            app_ctrl._closing = False
            app_ctrl.prefs = prefs
            app_ctrl.session = None
            app_ctrl.ui = MagicMock()
            fake_audio = MagicMock()
            fake_audio.audio_device = "auto"
            fake_audio.wasapi_exclusive = False
            fake_audio.replaygain_mode = "track"
            fake_audio.eq_enabled = True
            fake_audio.eq_gains = [0.0] * 10
            fake_audio.get_audio_device_label.return_value = "USB DAC"

            def _set_dev(d: str) -> str:
                fake_audio.audio_device = d
                return d

            def _set_excl(v: bool) -> bool:
                call_order.append(("wasapi_exclusive", v))
                fake_audio.wasapi_exclusive = v
                return v

            def _set_rg(m: str) -> str:
                call_order.append(("replaygain_mode", m))
                fake_audio.replaygain_mode = m
                return m

            def _set_eq_g(g: tuple[float, ...]) -> None:
                call_order.append(("eq_gains", list(g)))
                fake_audio.eq_gains = list(g)

            def _set_eq_e(e: bool) -> None:
                call_order.append(("eq_enabled", e))
                fake_audio.eq_enabled = e

            fake_audio.set_audio_device.side_effect = _set_dev
            fake_audio.set_wasapi_exclusive.side_effect = _set_excl
            fake_audio.set_replaygain_mode.side_effect = _set_rg
            fake_audio.set_eq_gains.side_effect = _set_eq_g
            fake_audio.set_eq_enabled.side_effect = _set_eq_e
            app_ctrl.audio = fake_audio

            try:
                app_ctrl._handle_audio_device_change("wasapi/dac")
                self.assertEqual(
                    [k for k, _ in call_order],
                    ["wasapi_exclusive", "replaygain_mode", "eq_gains", "eq_enabled"],
                )
                # Perfil saliente ("auto") se guardó antes de cambiar
                self.assertEqual(prefs.get_device_profile("auto")["replaygain_mode"], "track")
                self.assertEqual(prefs.get_device_profile("auto")["wasapi_exclusive"], False)
                # Dispositivo nuevo sin perfil previo: primera visita conserva estado actual y lo registra
                app_ctrl._handle_audio_device_change("wasapi/headphones")
                self.assertEqual(prefs.get_device_profile("wasapi/headphones")["replaygain_mode"], "album")
                self.assertTrue(prefs.get_device_profile("wasapi/headphones")["wasapi_exclusive"])
                app_ctrl.ui.set_audio_profile_state.assert_called()
            finally:
                prefs.close()


if __name__ == "__main__":
    unittest.main()
