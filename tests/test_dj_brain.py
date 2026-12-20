from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dj_brain
import dj_memory


class DJBrainTests(unittest.TestCase):
    def test_sanitize_script_and_vibe_tag_accents(self) -> None:
        cleaned = dj_brain._sanitize_tts_script(
            "Olha só *Daft Punk* tocando agora (risos) [pausa] com energia!"
        )
        self.assertIn("Daft Punk", cleaned)
        self.assertNotIn("risos", cleaned)
        self.assertNotIn("pausa", cleaned)
        self.assertNotIn("*", cleaned)

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            fake_plan = dj_brain.CuratedBlockPlan(
                vibe_title="Bossa y Groove",
                vibe_tag="Bossa Canção & Sábado",
                script="Tocando *Jobim* (sorriso) na sequência!",
                tracks=[dj_brain.TrackCandidate(artist="Tom Jobim", title="Wave")],
            )
            brain._call_gemini_structured = lambda **_kw: fake_plan  # type: ignore[method-assign]
            plan, _ = brain.generate_block(
                mode="inicio",
                taste_sample={"artists": ["Tom Jobim"], "tracks": [], "genres": []},
                voice_name="es-AR-ElenaNeural",
            )
            self.assertEqual(plan.vibe_tag, "BOSSA CANÇÃO & SÁBADO")
            self.assertIn("Jobim", plan.script)
            self.assertNotIn("sorriso", plan.script)

    def test_voice_persona_selection(self) -> None:
        p_pt, h_pt, live_pt = dj_brain._resolve_voice_persona("pt-BR-FranciscaNeural")
        p_ar, h_ar, live_ar = dj_brain._resolve_voice_persona("es-AR-ElenaNeural")
        p_mx, h_mx, live_mx = dj_brain._resolve_voice_persona("es-MX-DaliaNeural")
        p_es, h_es, live_es = dj_brain._resolve_voice_persona("es-ES-ElviraNeural")

        self.assertIn("brasileira", p_pt)
        self.assertEqual(live_pt, "")
        self.assertIs(h_pt, dj_brain.TIME_GREETING_HINTS)

        self.assertIn("argentina", p_ar)
        self.assertIn("argentino", live_ar)
        self.assertIs(h_ar, dj_brain.TIME_GREETING_HINTS_ES)

        self.assertIn("mexicana", p_mx)
        self.assertIn("mexicano", live_mx)
        self.assertIs(h_mx, dj_brain.TIME_GREETING_HINTS_ES)

        self.assertIn("hispanohablante", p_es)
        self.assertIn("español", live_es)
        self.assertIs(h_es, dj_brain.TIME_GREETING_HINTS_ES)

    def test_select_pillar_avoids_recent_4_and_rotation_on_vibe_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            mem._data["recent_pillars"] = [
                "descubrimiento_radar",
                "joyas_olvidadas",
                "sesion_inmersiva",
                "lado_b_favoritos",
            ]
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            for _ in range(25):
                picked = brain.select_pillar(mode="cambiar_vibe", time_slot="noche")
                self.assertNotIn(
                    picked,
                    {
                        "descubrimiento_radar",
                        "joyas_olvidadas",
                        "sesion_inmersiva",
                        "lado_b_favoritos",
                        "rotacion_y_afines",
                    },
                )

    def test_generate_block_prompt_anti_repetition_and_candidate_buffer(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            now = time.time()
            mem._data["played"] = [
                {"id": str(i), "title": f"Track {i}", "artist": f"PlayedArt {i}", "ts": now - (100 - i)}
                for i in range(30)
            ]
            mem._data["skipped"] = [
                {"id": "999", "title": "Bad Song", "artist": "SkipArt", "ts": now - 10}
            ]
            mem._data["artist_scores"] = {
                "blockedart": {"name": "BlockedArt", "score": 25.0, "ts": now},
                "freeart": {"name": "FreeArt", "score": 10.0, "ts": now},
            }
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            captured: dict[str, str] = {}

            def spy_call(*, user_message, schema, temperature, system_instruction):
                captured["msg"] = user_message
                return dj_brain.CuratedBlockPlan(
                    vibe_title="Test Block",
                    vibe_tag="TEST",
                    script="Suena el bloque.",
                    tracks=[dj_brain.TrackCandidate(artist="FreeArt", title="Song")],
                )

            brain._call_gemini_structured = spy_call  # type: ignore[method-assign]
            blocked_input = ["BlockedArt"] + [f"ZRecentArt_{i}" for i in range(40)]
            brain.generate_block(
                mode="continuidad",
                taste_sample={"artists": [], "tracks": [], "genres": []},
                tracks_count=5,
                blocked_artists=blocked_input,
                extra_played_labels=["ExtraArt - ExtraTrack"],
            )
            msg = captured["msg"]
            self.assertIn("exactamente 13 canciones", msg)
            self.assertIn("ZRecentArt_39", msg)
            self.assertIn("FreeArt", msg)
            self.assertNotIn("Artistas con alta afinidad aprendida: BlockedArt", msg)
            self.assertIn("ExtraArt - ExtraTrack", msg)
            self.assertIn("PlayedArt 0 - Track 0", msg)
            self.assertIn("SkipArt - Bad Song", msg)

    def test_genre_isolation_on_user_prompt_and_continuity_anchor(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            now = time.time()
            mem._data["artist_scores"] = {
                "mc hariel": {"name": "MC Hariel", "score": 25.0, "ts": now},
            }
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            captured: dict[str, str] = {}

            def spy_call(*, user_message, schema, temperature, system_instruction):
                captured["msg"] = user_message
                return dj_brain.CuratedBlockPlan(
                    genre_family="Rock Progresivo 70s",
                    vibe_title="Prog Rock Session",
                    vibe_tag="PROG ROCK",
                    script="Viaje progresivo.",
                    tracks=[dj_brain.TrackCandidate(artist="Pink Floyd", title="Time")],
                )

            brain._call_gemini_structured = spy_call  # type: ignore[method-assign]
            eclectic_taste = {
                "artists": ["Bad Bunny", "Américo"],
                "secondary_artists": ["Mc Kevinho"],
                "tracks": ["Bad Bunny - Tití Me Preguntó"],
                "genres": ["Cumbia Mix", "Funk Carioca"],
            }

            # 1. En pedido_manual y continuidad con user_prompt, no contamina con perfil ni afinidades
            for mode in ("pedido_manual", "continuidad"):
                _, pillar = brain.generate_block(
                    mode=mode,
                    taste_sample=eclectic_taste,
                    tracks_count=5,
                    user_prompt="Rock Progresivo 70s",
                    locked_genre_family="Rock Progresivo 70s",
                    current_block_tracks=["Pink Floyd - Time", "Yes - Roundabout"],
                )
                self.assertEqual(pillar, "pedido_usuario")
                msg = captured["msg"]
                self.assertNotIn("Bad Bunny", msg)
                self.assertNotIn("Américo", msg)
                self.assertNotIn("Cumbia Mix", msg)
                self.assertNotIn("MC Hariel", msg)

            # 2. En continuidad sin user_prompt: nunca elige giro_inesperado e inyecta ancla sonora
            mem._data["recent_pillars"] = []
            for _ in range(30):
                self.assertNotEqual(
                    brain.select_pillar(mode="continuidad", time_slot="noche", has_user_prompt=False),
                    "giro_inesperado",
                )
            brain.generate_block(
                mode="continuidad",
                taste_sample=eclectic_taste,
                tracks_count=5,
                locked_vibe_title="Deep Electronic",
                locked_vibe_tag="DEEP TECH",
                locked_genre_family="Melodic Techno & Progressive House",
                current_block_tracks=["Ben Böhmer - Beyond Beliefs", "Lane 8 - Road"],
            )
            msg = captured["msg"]
            self.assertIn("Melodic Techno & Progressive House", msg)
            self.assertIn("Ben Böhmer - Beyond Beliefs", msg)
            self.assertNotIn("Cumbia Mix", msg)

    def test_gemini_model_rotation_with_cooldown_on_429_503_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            brain = dj_brain.DJBrain(mem, api_key="fake-offline-key")
            called_models: list[str] = []

            def fake_generate_content(*, model, contents, config):
                called_models.append(model)
                if len(called_models) == 1:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")
                if len(called_models) == 2:
                    raise RuntimeError("404 NOT_FOUND")
                return SimpleNamespace(
                    parsed=dj_brain.LiveShoutout(script="Seguimos sonando en vivo."),
                    text="",
                )

            with patch.object(brain._client.models, "generate_content", side_effect=fake_generate_content):
                text = brain.generate_live_intervention(
                    current_track="Artist - Track",
                    vibe_title="Night Mix",
                    voice_name="es-MX-DaliaNeural",
                )

            self.assertEqual(len(called_models), 3)
            self.assertEqual(brain.active_model, called_models[-1])
            self.assertIn(called_models[0], brain._cooldowns)
            self.assertIn(called_models[1], brain._cooldowns)
            self.assertIn("Seguimos sonando", text)

    def test_sanitize_preserves_slash_vocalizes_amp_and_sets_http_timeout(self) -> None:
        es_clean = dj_brain._sanitize_tts_script(
            "Escuchamos AC/DC y R&B clásico!",
            voice_name="es-AR-ElenaNeural",
        )
        self.assertIn("AC/DC", es_clean)
        self.assertIn("R y B", es_clean)

        pt_clean = dj_brain._sanitize_tts_script(
            "Agora AC/DC e R&B na pista!",
            voice_name="pt-BR-FranciscaNeural",
        )
        self.assertIn("AC/DC", pt_clean)
        self.assertIn("R e B", pt_clean)

        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            with patch("dj_brain.genai.Client") as mock_client:
                dj_brain.DJBrain(mem, api_key="fake-offline-key")
                http_opts = mock_client.call_args.kwargs["http_options"]
                self.assertEqual(http_opts.timeout, 30_000)

    def test_text_model_filter_and_free_tier_priority_order(self) -> None:
        raw_api_models = [
            # Modelos 0/0 en plan gratuito (deben excluirse)
            "models/gemini-4-neon",
            "models/gemini-4-carbon",
            "models/gemini-4-argon",
            "models/gemini-3.1-pro",
            "models/gemini-3.1-pro-preview",
            "models/gemini-2.0-flash",
            "models/gemini-2.0-flash-lite",
            "models/gemini-2-flash",
            "models/gemini-2-flash-lite",
            "models/gemini-2.5-pro",
            "models/gemini-omni",
            "models/omni",
            "models/gemini-genie",
            "models/genie",
            # APIs no textuales / especializadas (deben excluirse)
            "models/gemini-2.5-flash-image",
            "models/imagen-3.0-generate-002",
            "models/nano-banana-pro",
            "models/veo-2.0-generate",
            "models/lyria-realtime-exp",
            "models/gemini-2.5-flash-preview-tts",
            "models/gemini-2.5-flash-live",
            "models/gemini-2.5-flash-native-audio",
            "models/gemini-transcribe-001",
            "models/text-embedding-004",
            "models/aqa",
            "models/gemini-robotics-er",
            "models/gemini-computer-use-preview",
            "models/deep-research-pro",
            "models/gemini-decision",
            "models/gemini-antigravity",
            # Cadena válida Free Tier (desordenada)
            "models/gemma-4-26b-a4b-it",
            "models/gemma-4-31b-it",
            "models/gemini-4-hydrogen",
            "models/gemini-3-flash",
            "models/gemini-3.6-flash",
            "models/gemini-3.8-flash",
            "models/gemini-2.5-flash-lite",
            "models/gemini-3.1-flash-lite",
            "models/gemini-3.5-flash-lite",
        ]
        sorted_models = dj_brain.sort_gemini_text_models(raw_api_models)
        self.assertEqual(
            sorted_models,
            [
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-2.5-flash-lite",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-3-flash",
                "gemini-4-hydrogen",
                "gemma-4-31b-it",
                "gemma-4-26b-a4b-it",
            ],
        )

        # fetch_gemini_models() con models.list() mockeado también filtra por supported_actions y ordena
        fake_api_items = [
            SimpleNamespace(name=m, supported_actions=["generateContent"]) for m in raw_api_models
        ] + [
            SimpleNamespace(name="models/gemini-3.5-flash-lite-embed", supported_actions=["embedContent"]),
        ]
        with patch("dj_brain.genai.Client") as mock_cli_cls:
            mock_cli_cls.return_value.models.list.return_value = fake_api_items
            fetched = dj_brain.fetch_gemini_models("fake-key")
        self.assertEqual(fetched, sorted_models)

    def test_auto_mode_429_404_fallback_gemma_compat_and_offline_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            brain = dj_brain.DJBrain(
                mem,
                api_key="fake-offline-key",
                primary_model="auto",
                auto_fallback=True,
                available_models=[
                    "gemini-3.5-flash-lite",
                    "gemini-3.1-flash-lite",
                    "gemini-2.5-flash-lite",
                    "gemma-4-31b-it",
                ],
            )
            self.assertEqual(brain.configured_model, "auto")
            self.assertEqual(brain.active_model, "gemini-3.5-flash-lite")

            called: list[str] = []
            seen_configs: list[tuple[str, object, object]] = []

            def fake_gen(*, model, contents, config):
                called.append(model)
                seen_configs.append((model, contents, config))
                if model == "gemini-3.5-flash-lite":
                    raise RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded per day")
                if model == "gemini-3.1-flash-lite":
                    raise RuntimeError("404 NOT_FOUND")
                if model == "gemini-2.5-flash-lite":
                    raise RuntimeError("503 UNAVAILABLE")
                # Responde gemma-4-31b-it con JSON envuelto en markdown y texto alrededor
                return SimpleNamespace(
                    parsed=None,
                    text='Here is your shoutout:\n```json\n{"script": "Gemma backup sounding live!"}\n```',
                )

            with patch.object(brain._client.models, "generate_content", side_effect=fake_gen):
                out = brain.generate_live_intervention(
                    current_track="M83 - Midnight City",
                    vibe_title="Synth Night",
                    language="en",
                )

            self.assertEqual(
                called,
                ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite", "gemma-4-31b-it"],
            )
            self.assertEqual(brain.active_model, "gemma-4-31b-it")
            self.assertTrue(brain.fallback_active)
            self.assertEqual(brain.effective_model_label(), "Auto → gemma-4-31b-it")
            self.assertIn("gemini-3.5-flash-lite", brain._cooldowns)
            self.assertIn("gemini-3.1-flash-lite", brain._disabled_models)
            self.assertIn("gemini-2.5-flash-lite", brain._cooldowns)
            self.assertIn("Gemma backup sounding live", out)

            # Verifica llamada compatible con gemma-*: sin system_instruction ni response_mime_type y prompt fusionado compacto
            gemma_model, gemma_contents, gemma_cfg = seen_configs[-1]
            self.assertEqual(gemma_model, "gemma-4-31b-it")
            self.assertIsNone(getattr(gemma_cfg, "system_instruction", None))
            self.assertIsNone(getattr(gemma_cfg, "response_mime_type", None))
            self.assertIn("[INSTRUCTIONS]", gemma_contents)
            self.assertIn("[REQUEST]", gemma_contents)
            self.assertLessEqual(len(gemma_contents), dj_brain.GEMMA_MAX_PROMPT_CHARS)

            # Gemma CuratedBlockPlan con JSON defensivo
            with patch.object(
                brain._client.models,
                "generate_content",
                return_value=SimpleNamespace(
                    parsed=None,
                    text=(
                        '```json\n{"genre_family":"Synthwave","vibe_title":"Night Pulse",'
                        '"vibe_tag":"SYNTH","script":"Pure analog energy tonight.",'
                        '"tracks":[{"artist":"Kavinsky","title":"Nightcall"}]}\n```'
                    ),
                ),
            ):
                plan_gemma, _ = brain.generate_block(
                    mode="inicio",
                    taste_sample={"artists": ["Kavinsky"], "tracks": [], "genres": []},
                    tracks_count=3,
                    language="en",
                )
            self.assertEqual(plan_gemma.vibe_tag, "SYNTH")
            self.assertEqual(plan_gemma.tracks[0].artist, "Kavinsky")

            # Si TODOS los modelos fallan, generate_block hace fallback local sin lanzar excepción
            brain.clear_cooldowns()
            with patch.object(
                brain._client.models,
                "generate_content",
                side_effect=RuntimeError("429 RESOURCE_EXHAUSTED"),
            ):
                plan, _pillar = brain.generate_block(
                    mode="inicio",
                    taste_sample={"artists": ["Daft Punk"], "tracks": ["Daft Punk - Instant Crush"], "genres": []},
                    tracks_count=3,
                    language="en",
                )
            self.assertEqual(plan.vibe_tag, "LOCAL MIX")
            self.assertGreaterEqual(len(plan.tracks), 1)
            self.assertEqual(plan.tracks[0].artist, "Daft Punk")

    def test_dj_brain_and_test_gemini_model_normalize_auto_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            for raw_auto in ("", "   ", "auto", "Auto (recommended)", "Auto (recomendado)"):
                brain = dj_brain.DJBrain(mem, api_key="fake-offline-key", primary_model=raw_auto)
                self.assertEqual(brain.configured_model, "auto")
                self.assertEqual(brain.active_model, dj_brain.DEFAULT_PRIORITY_MODELS[0])
                self.assertFalse(brain.fallback_active)

                brain.set_primary_model("gemini-2.5-pro")
                self.assertEqual(brain.configured_model, "gemini-2.5-pro")
                brain.set_primary_model(raw_auto)
                self.assertEqual(brain.configured_model, "auto")
                self.assertFalse(brain.fallback_active)

            called_models: list[str] = []

            def fake_gen(*, model, contents, config):
                called_models.append(model)
                return SimpleNamespace(text="OK")

            with patch("dj_brain.genai.Client") as mock_cli_cls:
                mock_cli_cls.return_value.models.generate_content.side_effect = fake_gen
                res = dj_brain.test_gemini_model("fake-key", "Auto (recommended)", auto_fallback=True)
            self.assertTrue(res["ok"])
            self.assertFalse(res["fallback_used"])
            self.assertEqual(called_models, [dj_brain.DEFAULT_PRIORITY_MODELS[0]])

    def test_dj_brain_fallback_active_locked_when_all_models_unavailable(self) -> None:
        import threading

        with tempfile.TemporaryDirectory(prefix="tf_brain_lock_") as tmp, dj_memory.DJMemory(path=Path(tmp) / "mem.json") as mem:
            with patch("dj_brain.genai.Client"):
                brain = dj_brain.DJBrain(mem, api_key="fake-offline-key", primary_model="auto")
            for m in list(brain._models):
                brain._mark_cooldown(m, 3600.0)
            self.assertFalse(brain.fallback_active)

            errors: list[Exception] = []
            barrier = threading.Barrier(4)

            def caller() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(5):
                        with self.assertRaises(dj_brain.BrainError):
                            brain._call_gemini_structured(
                                user_message="ping",
                                schema=dj_brain.CuratedBlockPlan,
                                temperature=0.5,
                            )
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=caller) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(errors, [])
            with brain._lock:
                self.assertTrue(brain.fallback_active)

    def test_live_intervention_context_and_personas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with dj_memory.DJMemory(path=Path(tmp) / "mem.db") as mem:
                brain = dj_brain.DJBrain(mem, api_key="test-key")

                captured: list[tuple[str, str]] = []

                def fake_call(*, user_message, schema, temperature, system_instruction):
                    captured.append((user_message, system_instruction))
                    return dj_brain.LiveShoutout(script="One two three four five six seven eight nine ten.")

                with patch.object(brain, "_call_gemini_structured", side_effect=fake_call):
                    out_rich = brain.generate_live_intervention(
                        current_track="Daft Punk - Voyager",
                        vibe_title="French Touch",
                        next_track="Justice - Genesis",
                        album="Discovery",
                        year=2001,
                        language="en",
                        persona="music_nerd",
                    )
                    out_min = brain.generate_live_intervention(
                        current_track="M83 - Outro",
                        vibe_title="Ambient",
                        next_track="",
                        album="",
                        year=None,
                        language="es",
                        persona="minimalist",
                    )

                self.assertIn("Discovery", captured[0][0])
                self.assertIn("2001", captured[0][0])
                self.assertIn("Justice - Genesis", captured[0][0])
                self.assertIn("music_nerd", captured[0][1])
                self.assertIn("ten", out_rich.lower())

                self.assertNotIn("Álbum:", captured[1][0])
                self.assertNotIn("Año:", captured[1][0])
                self.assertNotIn("Próximo tema:", captured[1][0])
                self.assertIn("minimalist", captured[1][1])
                self.assertTrue(len(out_min.split()) <= 20)

        for p_id in ("warm_fm", "minimalist", "music_nerd", "energetic"):
            self.assertIn(p_id, dj_brain.RADIO_PERSONAS)
            block_w, live_w = dj_brain.get_persona_word_limits(p_id)
            self.assertGreater(block_w, 0)
            self.assertGreater(live_w, 0)


if __name__ == "__main__":
    unittest.main()
