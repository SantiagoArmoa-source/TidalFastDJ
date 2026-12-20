from __future__ import annotations

import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import audio_analyzer
import build_exe
import dj_brain
import dj_memory
import dj_session
from tidal_engine import StreamInfo, TrackMetadata


class _FakeMPV:
    def __init__(self, **kwargs) -> None:
        self.kwargs = dict(kwargs)
        self.terminated = False
        self.stopped = False
        self.played_source: str | None = None
        self._callbacks: dict[str, list] = {}

    def event_callback(self, name: str):
        def _decorator(fn):
            self._callbacks.setdefault(name, []).append(fn)
            return fn

        return _decorator

    def play(self, source: str) -> None:
        self.played_source = source
        pcm_file = Path(self.kwargs["ao_pcm_file"])
        # Escribir 2 muestras float32 little-endian para simular salida PCM
        pcm_file.write_bytes(b"\x00\x00\x00\x00\x00\x00\x80?")
        for cb in self._callbacks.get("end-file", []):
            cb({"event": "end-file"})

    def stop(self) -> None:
        self.stopped = True

    def terminate(self) -> None:
        self.terminated = True


class _FakeAudio:
    def __init__(self, *, position: float = 0.0, duration: float = 200.0, ducking: bool = False) -> None:
        self.position = position
        self.duration = duration
        self.ducking = ducking
        self.is_playing = True
        self._cbs = []

    def get_status(self) -> dict:
        return {
            "paused": False,
            "idle": False,
            "position": self.position,
            "duration": self.duration,
            "time_remaining": max(0.0, self.duration - self.position),
            "volume": 100.0,
            "base_volume": 100.0,
            "voice_volume": 100.0,
            "ducking": self.ducking,
        }

    def register_track_end_callback(self, cb) -> None:
        self._cbs.append(cb)

    def unregister_track_end_callback(self, cb) -> None:
        if cb in self._cbs:
            self._cbs.remove(cb)


class _FakeVoice:
    def __init__(self, *, muted: bool = False) -> None:
        self.muted = muted
        self.voice_name = "es-AR-ElenaNeural"
        self.short_dj_name = "DJ Elena"
        self.spoken: list[Path] = []

    def synthesize(self, script: str) -> Path:
        return Path("fake_voice.mp3")

    def speak_file(self, path: Path) -> None:
        self.spoken.append(path)

    def stop_speaking(self) -> None:
        return


class _FakeTidal:
    preferred_quality_name = "LOSSLESS"

    def get_track_stream(self, track_id: int) -> StreamInfo:
        raise RuntimeError("unused in unit test")


class AudioAnalyzerTests(unittest.TestCase):
    def test_graceful_fallback_when_dsp_module_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            analyzer = audio_analyzer.AudioAnalyzer(
                stream_resolver=lambda _tid: None,
                cache_path=Path(tmp) / "audio_analysis_cache.json",
                dsp_module=None,
            )
            try:
                self.assertFalse(analyzer.is_available)
                self.assertFalse(analyzer.schedule(12345, 200.0))
                self.assertIsNone(analyzer.analyze_samples(12345, [0.1, 0.2], total_duration_sec=200.0))
                self.assertEqual(analyzer.get_prompt_hint(12345), {})
                self.assertIsNone(analyzer.get_outro_cue_sec(12345, 200.0))
            finally:
                analyzer.close()

    def test_cache_persistence_corrupt_tolerance_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "audio_analysis_cache.json"
            cache_file.write_text("{not valid json", encoding="utf-8")

            cache = audio_analyzer.AudioAnalysisCache(path=cache_file, max_entries=5, max_bytes=1024)
            self.assertEqual(len(cache), 0)

            for i in range(10):
                cache.put(
                    audio_analyzer.TrackAudioAnalysis(
                        track_id=str(100 + i),
                        bpm=120.0 + i,
                        bpm_confidence=0.85,
                        energy_mean=0.45,
                        energy_profile=tuple(0.5 for _ in range(16)),
                        intro_start_sec=0.5,
                        outro_tail_sec=4.0,
                        outro_cue_sec=196.0,
                        analyzed_duration_sec=40.0,
                        total_duration_sec=200.0,
                        updated_at=1000.0 + i,
                    )
                )

            self.assertLessEqual(len(cache), 5)
            self.assertLessEqual(cache_file.stat().st_size, 1024)
            # Las entradas más recientes se conservan
            self.assertIsNotNone(cache.get("109"))
            self.assertIsNone(cache.get("100"))

            reloaded = audio_analyzer.AudioAnalysisCache(path=cache_file, max_entries=5, max_bytes=1024)
            self.assertEqual(len(reloaded), len(cache))
            parsed = reloaded.get("109")
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertAlmostEqual(parsed.bpm, 129.0, places=2)
            self.assertAlmostEqual(parsed.outro_cue_sec or 0.0, 196.0, places=2)

            # Validar límites de byte estrictos
            tiny_cache = audio_analyzer.AudioAnalysisCache(
                path=Path(tmp) / "tiny.json", max_entries=500, max_bytes=550
            )
            for i in range(25):
                tiny_cache.put(
                    audio_analyzer.TrackAudioAnalysis(
                        track_id=f"track-{i}",
                        bpm=118.0,
                        bpm_confidence=0.75,
                        energy_mean=0.4,
                        energy_profile=tuple(0.1234 for _ in range(16)),
                        total_duration_sec=180.0,
                        updated_at=float(i),
                    )
                )
            self.assertLessEqual(tiny_cache.path.stat().st_size, 550)
            self.assertGreater(len(tiny_cache), 0)

    def test_validate_outro_cue_sec(self) -> None:
        self.assertIsNone(audio_analyzer.validate_outro_cue_sec(None, 200.0))
        self.assertIsNone(audio_analyzer.validate_outro_cue_sec(math.nan, 200.0))
        self.assertIsNone(audio_analyzer.validate_outro_cue_sec(40.0, 45.0))  # pista corta
        self.assertIsNone(audio_analyzer.validate_outro_cue_sec(50.0, 200.0))  # < 50% duración
        self.assertIsNone(audio_analyzer.validate_outro_cue_sec(199.0, 200.0))  # muy cerca de EOF
        self.assertEqual(audio_analyzer.validate_outro_cue_sec(194.5, 200.0), 194.5)

    def test_decode_pcm_with_libmpv_sets_headless_flags_and_cleans_temp_files(self) -> None:
        instances: list[_FakeMPV] = []

        def _make_mpv(**kwargs):
            inst = _FakeMPV(**kwargs)
            instances.append(inst)
            return inst

        fake_mpv_mod = SimpleNamespace(MPV=_make_mpv)
        cancel_ev = threading.Event()
        with patch("audio_engine._import_mpv", return_value=fake_mpv_mod):
            samples = audio_analyzer.decode_pcm_with_libmpv(
                "https://example.invalid/audio.flac",
                is_dash=True,
                manifest_xml="<MPD/>",
                start_seconds=0.0,
                duration_seconds=5.0,
                sample_rate=22050,
                cancel_event=cancel_ev,
                timeout_sec=2.0,
            )

        self.assertEqual(len(instances), 1)
        inst = instances[0]
        self.assertFalse(inst.kwargs["video"])
        self.assertEqual(inst.kwargs["vid"], "no")
        self.assertEqual(inst.kwargs["vo"], "null")
        self.assertFalse(inst.kwargs["ytdl"])
        self.assertTrue(inst.terminated)
        self.assertFalse(Path(inst.kwargs["ao_pcm_file"]).exists())
        self.assertIsNotNone(inst.played_source)
        assert inst.played_source is not None
        self.assertFalse(Path(inst.played_source).exists())
        self.assertEqual(len(samples), 2)
        self.assertAlmostEqual(samples[1], 1.0, places=5)

    def test_mocked_analyzer_intro_and_tail_outro_cue(self) -> None:
        def _fake_analyze(samples, sample_rate, total_duration_sec, buckets):
            # Intro tiene tail=0; ventana final (len == 4) tiene tail=6.0
            tail_val = 6.0 if len(samples) == 4 else 0.0
            return SimpleNamespace(
                bpm=124.2,
                bpm_confidence=0.81,
                energy_mean=0.52,
                energy_profile=[0.4] * buckets,
                intro_start_sec=0.8,
                outro_tail_sec=tail_val,
                outro_cue_sec=max(0.0, total_duration_sec - tail_val),
                analyzed_duration_sec=len(samples) / float(sample_rate),
                total_duration_sec=total_duration_sec,
            )

        fake_dsp = SimpleNamespace(analyze_pcm=_fake_analyze)
        with tempfile.TemporaryDirectory() as tmp:
            analyzer = audio_analyzer.AudioAnalyzer(
                cache_path=Path(tmp) / "cache.json",
                dsp_module=fake_dsp,
            )
            try:
                res = analyzer.analyze_samples(
                    "777",
                    [0.2, 0.3, 0.4, 0.5, 0.6],
                    total_duration_sec=180.0,
                    tail_samples=[0.2, 0.1, 0.0, 0.0],
                )
                self.assertIsNotNone(res)
                assert res is not None
                self.assertAlmostEqual(res.outro_cue_sec or 0.0, 174.0, places=2)
                self.assertEqual(analyzer.get_prompt_hint("777"), {"bpm": 124.2, "bpm_confidence": 0.81, "energy_mean": 0.52})

                # Final abrupto (tail < 1.5s) no fija outro_cue_sec
                hard_res = analyzer.analyze_samples(
                    "778",
                    [0.2, 0.3, 0.4],
                    total_duration_sec=180.0,
                    tail_samples=[0.4, 0.4, 0.4],
                )
                self.assertIsNotNone(hard_res)
                assert hard_res is not None
                self.assertIsNone(hard_res.outro_cue_sec)
            finally:
                analyzer.close()

    def test_real_tidalfast_dsp_binding_when_available(self) -> None:
        if not audio_analyzer.is_dsp_available():
            self.skipTest("tidalfast_dsp .pyd not built in this environment")

        import tidalfast_dsp

        sr = 22050
        dur = 10.0
        total = int(sr * dur)
        beat = 60.0 / 120.0
        samples = [
            math.exp(-((i / sr) % beat) / 0.045) * math.sin(2.0 * math.pi * 110.0 * (i / sr)) * 0.8
            for i in range(total)
        ]
        res = tidalfast_dsp.analyze_pcm(samples, sr, dur, 16)
        self.assertAlmostEqual(res.bpm, 120.0, delta=2.0)
        self.assertGreaterEqual(res.bpm_confidence, 0.45)
        self.assertEqual(len(res.energy_profile), 16)
        self.assertGreater(res.energy_mean, 0.05)

    def test_dj_brain_includes_optional_bpm_and_energy_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            captured: list[str] = []

            def _spy_call(*, user_message, schema, temperature, system_instruction):
                captured.append(user_message)
                if schema is dj_brain.CuratedBlockPlan:
                    return dj_brain.CuratedBlockPlan(
                        vibe_title="Late Groove",
                        vibe_tag="GROOVE",
                        script="Seguimos.",
                        tracks=[dj_brain.TrackCandidate(artist="Artist A", title="Track A")],
                    )
                return dj_brain.LiveShoutout(script="Ahí vamos con otro temazo.")

            brain._call_gemini_structured = _spy_call  # type: ignore[method-assign]

            brain.generate_block(
                mode="continuidad",
                taste_sample={"artists": [], "tracks": [], "genres": []},
                current_track_label="A - Now",
                next_track_label="B - Next",
                current_track_audio={"bpm": 122.4, "energy_mean": 0.61},
                next_track_audio={"bpm": 124.0, "energy_mean": 0.65},
            )
            self.assertIn("~122 BPM", captured[-1])
            self.assertIn("energía 0.61", captured[-1])
            self.assertIn("~124 BPM", captured[-1])

            # Sin hints mantiene el prompt limpio y resiliente
            brain.generate_block(
                mode="continuidad",
                taste_sample={"artists": [], "tracks": [], "genres": []},
                current_track_label="A - Now",
                next_track_label="B - Next",
            )
            self.assertNotIn("BPM", captured[-1])

            brain.generate_live_intervention(
                current_track="A - Now",
                vibe_title="Late Groove",
                next_track="B - Next",
                current_track_audio={"bpm": 118.0, "energy_mean": 0.42},
                next_track_audio={"bpm": 120.0, "energy_mean": 0.50},
            )
            self.assertIn("~118 BPM", captured[-1])
            self.assertIn("~120 BPM", captured[-1])

    def test_dj_session_outro_cue_guards_and_single_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
            cache = audio_analyzer.AudioAnalysisCache(path=Path(tmp) / "cache.json")
            cache.put(
                audio_analyzer.TrackAudioAnalysis(
                    track_id="501",
                    bpm=120.0,
                    bpm_confidence=0.9,
                    energy_mean=0.55,
                    outro_tail_sec=6.0,
                    outro_cue_sec=194.0,
                    total_duration_sec=200.0,
                    updated_at=time.time(),
                )
            )
            analyzer = audio_analyzer.AudioAnalyzer(cache=cache, dsp_module=None)
            audio = _FakeAudio(position=195.0, duration=200.0, ducking=False)
            voice = _FakeVoice(muted=False)
            brain_stub = SimpleNamespace()
            session = dj_session.DJSession(
                tidal=_FakeTidal(),  # type: ignore[arg-type]
                audio=audio,  # type: ignore[arg-type]
                memory=mem,
                brain=brain_stub,  # type: ignore[arg-type]
                voice=voice,  # type: ignore[arg-type]
                auto_dj=True,
                dj_speech_frequency="every_2_tracks",
                audio_analyzer=analyzer,
            )
            try:
                t1 = TrackMetadata(
                    track_id=501, title="Song 1", artist="Artist 1", album="Album 1", duration=200, cover_url=""
                )
                t2 = TrackMetadata(
                    track_id=502, title="Song 2", artist="Artist 2", album="Album 2", duration=210, cover_url=""
                )
                block = dj_session.CuratedBlock(
                    vibe_title="Night Flow",
                    vibe_tag="FLOW",
                    pillar="sesion_inmersiva",
                    script="Intro.",
                    tracks=[t1, t2],
                    voice_path=None,
                    mode="continuidad",
                )
                stream = StreamInfo(
                    metadata=t1,
                    url="https://example.invalid/501.flac",
                    audio_quality="LOSSLESS",
                    is_dash=False,
                    manifest_xml=None,
                    mime_type="audio/flac",
                    bit_depth=16,
                    sample_rate=44100,
                )
                session._current_block = block
                session._current_index = 0
                session._current_stream = stream

                calls: list[dict] = []
                fired = threading.Event()

                def _spy_speak(**kwargs):
                    calls.append(kwargs)
                    fired.set()

                session._speak_track_transition = _spy_speak  # type: ignore[method-assign]

                # Bloqueado durante ducking
                audio.ducking = True
                session._monitor_tick()
                self.assertEqual(len(calls), 0)

                # Bloqueado con voz silenciada
                audio.ducking = False
                voice.muted = True
                session._monitor_tick()
                self.assertEqual(len(calls), 0)

                # Bloqueado con intro_only
                voice.muted = False
                session._dj_speech_frequency = "intro_only"
                session._monitor_tick()
                self.assertEqual(len(calls), 0)

                # Disparo válido una sola vez (ticks duplicados se ignoran)
                session._dj_speech_frequency = "every_2_tracks"
                session._monitor_tick()
                self.assertTrue(fired.wait(timeout=2.0))
                session._monitor_tick()
                time.sleep(0.05)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["current_track_audio"]["bpm"], 120.0)
                self.assertEqual(calls[0]["current_track"], "Artist 1 - Song 1")
                self.assertEqual(calls[0]["next_track"], "Artist 2 - Song 2")
            finally:
                session.shutdown()

    def test_clean_build_excludes_audio_analysis_cache(self) -> None:
        self.assertNotIn("audio_analysis_cache.json", build_exe.USER_DATA_FILES)
        pyd_path = build_exe._find_tidalfast_dsp_pyd()
        self.assertTrue(pyd_path is None or pyd_path.is_file())


if __name__ == "__main__":
    unittest.main()
