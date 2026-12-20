"""Motor de Curación Musical con IA (TidalFast DJ).

Implementa:
- 8 pilares de curación + `pedido_usuario` y `vibe_fijada`.
- Selección inteligente de pilares evitando los últimos 3 usados y ponderando por franja
  horaria con clamp para no perder exploración.
- 5 modos de generación: inicio, continuidad, cambiar_vibe (temp 0.95 + ángulos creativos
  + género semilla secundario), vibe_fijada (LOCK) y pedido_manual.
- Salida JSON estricta (Pydantic): `vibe_title`, `vibe_tag`, `script` (2-3 frases, máx. 42
  palabras limpias para TTS) y `tracks` (`tracks_count + 3` candidatos para margen de filtrado).
- Rotación automática entre modelos Gemini con cooldown temporal ante errores 429 / 503 / 504.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Iterable, Optional

from pydantic import BaseModel, Field

from config import LazyModule, normalize_gemini_model, settings
from dj_memory import DJMemory, get_current_time_slot

genai = LazyModule("google.genai")
types = LazyModule("google.genai.types")

logger = logging.getLogger(__name__)

# Orden de prioridad de modelos de texto orientado a Free Tier / baja latencia
DEFAULT_PRIORITY_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash",
    "gemini-4-hydrogen",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
)
# Alias retrocompatible usado en Settings
RECOMMENDED_GEMINI_MODELS: tuple[str, ...] = DEFAULT_PRIORITY_MODELS

_PRIORITY_PREFIXES: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash",
    "gemini-4-hydrogen",
    "gemma-4-31b",
    "gemma-4-26b",
)

_EXCLUDED_MODEL_TOKENS: frozenset[str] = frozenset((
    "-image",
    "imagen",
    "nano-banana",
    "veo",
    "lyria",
    "tts",
    "transcribe",
    "live",
    "native-audio",
    "audio",
    "embedding",
    "aqa",
    "bisociate",
    "robotics",
    "computer-use",
    "deep-research",
    "decision",
    "antigravity",
    "genie",
    "omni",
))

# Modelos de texto con cuota 0/0 en plan gratuito (excluidos de Auto y prioridad por defecto)
_EXCLUDED_ZERO_QUOTA_PREFIXES: tuple[str, ...] = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-3.1-pro",
    "gemini-2.0-flash",
    "gemini-2-flash",
    "gemini-2.5-pro",
)

QUOTA_COOLDOWN_SECONDS: float = 15.0 * 60.0       # 15 min por 429 genérico
DAILY_QUOTA_COOLDOWN_SECONDS: float = 6.0 * 3600.0  # 6 h si menciona cuota diaria / RPD
TRANSIENT_COOLDOWN_SECONDS: float = 3.0 * 60.0    # 3 min por 500/503/timeout
SESSION_DISABLE_SECONDS: float = 24.0 * 3600.0    # Resto de la sesión por 404/403
MAX_MODEL_ATTEMPTS_PER_TURN: int = 5
GEMMA_MAX_PROMPT_CHARS: int = 18_000


_NORMALIZE_VER_RE = re.compile(r"(\d+)\.0(?=-|$)")


def _normalize_model_id(model_name: str) -> str:
    raw = str(model_name or "").strip()
    short = raw.split("/", 1)[1] if raw.lower().startswith("models/") else raw
    return _NORMALIZE_VER_RE.sub(r"\1", short.lower())


def is_compatible_text_model(
    model_name: str,
    supported_actions: Iterable[str] = (),
) -> bool:
    """Devuelve True solo si el modelo es apto para generación de texto Free Tier del AI DJ."""
    raw = str(model_name or "").strip()
    if not raw:
        return False
    short = raw.split("/", 1)[1] if raw.lower().startswith("models/") else raw
    low = short.lower()
    norm = _normalize_model_id(short)
    if normalize_gemini_model(short) == "auto":
        return False
    if "gemini" not in low and not low.startswith("gemma"):
        return False
    if any(tok in low for tok in _EXCLUDED_MODEL_TOKENS):
        return False
    for pfx in _EXCLUDED_ZERO_QUOTA_PREFIXES:
        for candidate in (low, norm):
            if candidate == pfx or candidate.startswith(pfx + "-") or candidate.startswith(pfx + "."):
                return False
    actions = list(supported_actions or ())
    if actions:
        norm_actions = {str(a).strip().lower() for a in actions}
        if "generatecontent" not in norm_actions:
            return False
    return True


def _model_priority_key(model_name: str) -> tuple[int, int, str]:
    low = model_name.strip().lower()
    norm = _normalize_model_id(low)
    for idx, prefix in enumerate(_PRIORITY_PREFIXES):
        if low == prefix or norm == prefix:
            return (idx, 0, low)
        if any(
            cand.startswith(prefix + "-") or cand.startswith(prefix + ".")
            for cand in (low, norm)
        ):
            is_preview = "-preview" in low or "-exp" in low
            return (idx, 2 if is_preview else 1, low)
    if "flash-lite" in low:
        return (len(_PRIORITY_PREFIXES), 0, low)
    if "flash" in low:
        return (len(_PRIORITY_PREFIXES) + 1, 0, low)
    if low.startswith("gemma"):
        return (len(_PRIORITY_PREFIXES) + 2, 0, low)
    if "pro" in low:
        return (len(_PRIORITY_PREFIXES) + 4, 0, low)
    return (len(_PRIORITY_PREFIXES) + 3, 0, low)


def sort_gemini_text_models(models: Iterable[str]) -> list[str]:
    """Filtra y ordena modelos de texto compatibles según la prioridad Free Tier / baja latencia."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in models:
        name = str(raw or "").strip()
        if name.startswith("models/"):
            name = name.split("/", 1)[1]
        if not is_compatible_text_model(name):
            continue
        low = name.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(name)
    cleaned.sort(key=_model_priority_key)
    return cleaned


def fetch_gemini_models(api_key: str) -> list[str]:
    """Consulta la API de Gemini (`models.list`, sin cuota RPD) y devuelve modelos de texto priorizados."""
    clean_key = (api_key or "").strip()
    if not clean_key or clean_key == "your_gemini_api_key_here":
        raise BrainConfigError("GEMINI_API_KEY no configurada.")

    use_vertexai = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in ("true", "1")
    client = genai.Client(
        api_key=clean_key,
        vertexai=use_vertexai,
        http_options=types.HttpOptions(timeout=15_000),
    )
    raw_names: list[str] = []
    for item in client.models.list():
        raw_name = str(getattr(item, "name", "") or "").strip()
        actions = (
            getattr(item, "supported_actions", None)
            or getattr(item, "supported_generation_methods", None)
            or ()
        )
        if is_compatible_text_model(raw_name, actions):
            short_name = raw_name.split("/", 1)[1] if raw_name.startswith("models/") else raw_name
            raw_names.append(short_name)
    return sort_gemini_text_models(raw_names)


def test_gemini_model(
    api_key: str,
    model_spec: str,
    *,
    available_models: Optional[Iterable[str]] = None,
    auto_fallback: bool = True,
) -> dict[str, Any]:
    """Prueba en vivo el modelo indicado (o el primero operativo si `model_spec == 'auto'`)."""
    clean_key = (api_key or "").strip()
    if not clean_key or clean_key == "your_gemini_api_key_here":
        return {"ok": False, "model": "", "status": "no_key", "detail": "GEMINI_API_KEY missing", "fallback_used": False}

    spec = normalize_gemini_model(model_spec)
    is_auto = spec == "auto"
    base_pool = sort_gemini_text_models(available_models) if available_models else list(DEFAULT_PRIORITY_MODELS)
    if not base_pool:
        base_pool = list(DEFAULT_PRIORITY_MODELS)

    if is_auto:
        candidates = base_pool[:MAX_MODEL_ATTEMPTS_PER_TURN]
    else:
        candidates = [spec]
        if auto_fallback:
            for m in base_pool:
                if m.lower() != spec.lower():
                    candidates.append(m)
            candidates = candidates[:MAX_MODEL_ATTEMPTS_PER_TURN]

    use_vertexai = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in ("true", "1")
    client = genai.Client(
        api_key=clean_key,
        vertexai=use_vertexai,
        http_options=types.HttpOptions(timeout=15_000),
    )

    last_status = "error"
    last_detail = ""
    last_model = candidates[0]
    for idx, model_name in enumerate(candidates):
        last_model = model_name
        try:
            client.models.generate_content(
                model=model_name,
                contents="OK",
                config=types.GenerateContentConfig(max_output_tokens=4, temperature=0.0),
            )
            return {
                "ok": True,
                "model": model_name,
                "status": "ok",
                "detail": "",
                "fallback_used": idx > 0,
            }
        except Exception as exc:
            err = str(exc).upper()
            last_detail = str(exc)
            if "429" in err or "RESOURCE_EXHAUSTED" in err:
                last_status = "quota"
            elif any(c in err for c in ("404", "403", "NOT_FOUND", "NOT FOUND", "PERMISSION_DENIED")):
                last_status = "not_found"
            else:
                last_status = "error"
            if not is_auto and not auto_fallback:
                break
    return {
        "ok": False,
        "model": last_model,
        "status": last_status,
        "detail": last_detail,
        "fallback_used": False,
    }


RECENT_PILLAR_AVOID_WINDOW: int = 4
CANDIDATE_BUFFER_EXTRA: int = 8

# 8 pilares principales de curación musical
CURATION_PILLARS: tuple[str, ...] = (
    "rotacion_y_afines",
    "descubrimiento_radar",
    "joyas_olvidadas",
    "sesion_inmersiva",
    "lado_b_favoritos",
    "giro_inesperado",
    "energia_y_pulso",
    "atmosfera_chill",
)

PILLAR_DESCRIPTIONS: dict[str, str] = {
    "rotacion_y_afines": "Mezcla equilibrada de artistas afines del oyente con vecinos sonoros de alto nivel.",
    "descubrimiento_radar": "Descubrimientos frescos, lanzamientos recientes o escenas emergentes conectadas al gusto del oyente.",
    "joyas_olvidadas": "Clásicos profundos y joyas rescatadas que el oyente ama pero hace tiempo no escucha.",
    "sesion_inmersiva": "Viaje cohesivo con textura atmosférica, producción cuidada y flujo continuo de principio a fin.",
    "lado_b_favoritos": "Cortes profundos, lados B y joyas menos obvias de artistas afines y su órbita.",
    "giro_inesperado": "Cruce creativo y refrescante hacia un territorio distinto pero musicalmente magnético.",
    "energia_y_pulso": "Pulso rítmico alto, bajos contundentes y grooves magnéticos para levantar la energía.",
    "atmosfera_chill": "Clima cálido, orgánico, melódico y relajado para disfrutar sin prisa.",
    "pedido_usuario": "Cumplir al 100% la instrucción explícita del usuario con selección impecable.",
    "vibe_fijada": "Mantener estrictamente el género, pulso y atmósfera actual renovando canciones y artistas.",
}

# Pesos base por franja horaria (acotados para preservar exploración)
SLOT_BASE_WEIGHTS: dict[str, dict[str, float]] = {
    "manana": {
        "energia_y_pulso": 1.25,
        "rotacion_y_afines": 1.15,
        "descubrimiento_radar": 1.15,
        "atmosfera_chill": 0.90,
    },
    "tarde": {
        "rotacion_y_afines": 1.20,
        "descubrimiento_radar": 1.20,
        "energia_y_pulso": 1.15,
        "lado_b_favoritos": 1.10,
    },
    "noche": {
        "sesion_inmersiva": 1.30,
        "joyas_olvidadas": 1.20,
        "giro_inesperado": 1.15,
        "lado_b_favoritos": 1.10,
    },
    "madrugada": {
        "atmosfera_chill": 1.35,
        "sesion_inmersiva": 1.30,
        "joyas_olvidadas": 1.15,
        "energia_y_pulso": 0.70,
    },
}

SECONDARY_SEED_GENRES: tuple[str, ...] = (
    "Nu-Disco & French House",
    "MPB Moderna & Bossa Groove",
    "Indie Electronic & Dream Pop",
    "Neo-Soul & Funk Contemporáneo",
    "Trip-Hop & Downtempo Cinemático",
    "Rock Alternativo & Post-Punk Melódico",
    "Jazz Fusion & Broken Beat",
    "Synthwave & Retrowave Nocturno",
    "Afrobeat & Psicodelia Tropical",
    "House Orgánico & Deep Groove",
)

TIME_GREETING_HINTS: dict[str, str] = {
    "manana": "manhã (bom dia, energia fresca para começar o dia)",
    "tarde": "tarde (boa tarde, ritmo quente e fluindo bem)",
    "noche": "noite (boa noite, clima envolvente e som de alto nível)",
    "madrugada": "madrugada (clima intimista, profundo e sem pressa)",
}

TIME_GREETING_HINTS_ES: dict[str, str] = {
    "manana": "mañana (buen día, energía fresca para arrancar)",
    "tarde": "tarde (buenas tardes, ritmo cálido y fluido)",
    "noche": "noche (buenas noches, clima envolvente y sonido de alto nivel)",
    "madrugada": "madrugada (clima íntimo, profundo y sin prisa)",
}

TIME_GREETING_HINTS_EN: dict[str, str] = {
    "manana": "morning (good morning, fresh energy to start the day)",
    "tarde": "afternoon (good afternoon, warm groove and steady flow)",
    "noche": "evening (good evening, immersive vibe and high-fidelity sound)",
    "madrugada": "late night (intimate, deep, unhurried atmosphere)",
}

SYSTEM_PROMPT_CURATOR: str = """\
Você é uma locutora de rádio e curadora musical brasileira carismática, calorosa e com ouvido \
de ouro apresentando o TidalFast AI DJ ao vivo.

Regras estritas para a resposta JSON:
1. `genre_family`: defina UM ÚNICO gênero/subgênero musical específico e estética sonora para todo o bloco \
(ex: "Rock Progresivo 70s", "Melodic Techno & Progressive House", "Rock Nacional Argentino").
2. `vibe_title`: título curto e evocativo do bloco musical (3 a 6 palavras).
3. `vibe_tag`: etiqueta ultracurta em MAIÚSCULAS (1 a 2 palavras, ex: "BOSSA PULSE", "NIGHT DRIVE", "DEEP GROOVE").
4. `script`: apresentação falada natural de 2 a 3 frases curtas, MÁXIMO 42 palavras no total.
   - Fale com naturalidade em português do Brasil (ou misture expressões naturais no idioma pedido pelo ouvinte mantendo seu carisma brasileiro).
   - PROIBIDO usar emojis, hashtags, markdown, asteriscos, colchetes ou acotações como "(risos)".
   - Texto limpo, fluido e pronto para leitura direta por síntese de voz (TTS).
5. `tracks`: lista de músicas REAIS e conhecidas no catálogo do TIDAL, sem repetir artista principal dentro da lista.
   - COESÃO ESTRITA DE GÊNERO: 100% das músicas de `tracks` DEVEM pertencer estritamente ao mesmo `genre_family`, com energia, época e estética compatíveis.
   - PROIBIDO misturar gêneros sem relação no mesmo bloco (ex: nunca misturar rock com reggaetón, cumbia, funk carioca, EDM comercial ou metal).
   - Se o prompt citar artistas/faixas do perfil ou afinidades do ouvinte, use-os APENAS como pistas opcionais e IGNORE COMPLETAMENTE qualquer artista ou música que não combine com o gênero ativo ou o pedido do usuário.
   - NUNCA invente ou alucine títulos de músicas: proponha somente gravações reais e verificáveis daquele artista exato.
   - Nunca inclua versões karaoke, tribute, sped up, slowed, nightcore ou backing track.
   - Nunca repita músicas ou artistas bloqueados informados no prompt.
"""


def _build_spanish_curator_prompt(persona_desc: str, language_rule: str) -> str:
    return (
        f"{persona_desc}\n\n"
        "Reglas estrictas para la respuesta JSON:\n"
        '1. `genre_family`: define UN ÚNICO género/subgénero musical específico y estética sonora para todo el bloque '
        '(ej: "Rock Progresivo 70s", "Melodic Techno & Progressive House", "Rock Nacional Argentino").\n'
        "2. `vibe_title`: título corto y evocador del bloque musical (3 a 6 palabras).\n"
        '3. `vibe_tag`: etiqueta ultracurta en MAYÚSCULAS (1 a 2 palabras, ej: "NIGHT DRIVE", "DEEP GROOVE").\n'
        "4. `script`: presentación hablada natural de 2 a 3 frases cortas, MÁXIMO 42 palabras en total.\n"
        f"   - {language_rule}\n"
        '   - PROHIBIDO usar emojis, hashtags, markdown, asteriscos, corchetes o acotaciones como "(risas)".\n'
        "   - Texto limpio, fluido y listo para lectura directa por síntesis de voz (TTS).\n"
        "5. `tracks`: lista de canciones REALES y conocidas en el catálogo de TIDAL, sin repetir artista principal dentro de la lista.\n"
        "   - COHESIÓN ESTRICTA DE GÉNERO: el 100% de las canciones de `tracks` DEBEN pertenecer estrictamente al mismo `genre_family`, con energía, época y estética compatibles.\n"
        "   - PROHIBIDO mezclar géneros sin relación dentro de un mismo bloque (ej: nunca mezclar rock con reggaetón, cumbia, funk carioca, EDM comercial o metal).\n"
        "   - Si el prompt incluye artistas/temas del perfil o afinidades del oyente, tómalos SOLO como sugerencias opcionales e IGNORA POR COMPLETO cualquier artista o canción que no coincida con el género activo o el pedido del usuario.\n"
        "   - NUNCA inventes o alucines títulos de canciones: propón únicamente grabaciones reales de ese artista exacto en TIDAL.\n"
        "   - Nunca incluyas versiones karaoke, tribute, sped up, slowed, nightcore o backing track.\n"
        "   - Nunca repitas canciones o artistas bloqueados informados en el prompt.\n"
    )


SYSTEM_PROMPT_CURATOR_ES_AR: str = _build_spanish_curator_prompt(
    "Sos una locutora de radio y curadora musical argentina carismática, cálida y con oído de oro presentando TidalFast AI DJ en vivo.",
    "Hablá con naturalidad en español argentino (rioplatense, usando voseo natural cuando corresponda, sin exagerar modismos).",
)
SYSTEM_PROMPT_CURATOR_ES_MX: str = _build_spanish_curator_prompt(
    "Eres una locutora de radio y curadora musical mexicana carismática, cálida y con gran oído presentando TidalFast AI DJ en vivo.",
    "Habla con naturalidad en español latino/mexicano cálido y cercano.",
)
SYSTEM_PROMPT_CURATOR_ES: str = _build_spanish_curator_prompt(
    "Eres una locutora de radio y curadora musical hispanohablante carismática, cálida y con gran oído presentando TidalFast AI DJ en vivo.",
    "Habla con naturalidad en español claro, cercano y expresivo.",
)

SYSTEM_PROMPT_CURATOR_EN: str = """\
You are a charismatic, warm radio host and music curator with a golden ear presenting TidalFast AI DJ live.

Strict rules for the JSON response:
1. `genre_family`: define ONE single specific musical genre/subgenre and sonic aesthetic for the entire block \
(e.g., "70s Progressive Rock", "Melodic Techno & Progressive House", "Indie Electronic & Dream Pop").
2. `vibe_title`: short, evocative block title in English (3 to 6 words).
3. `vibe_tag`: ultra-short UPPERCASE tag (1 to 2 words, e.g., "NIGHT DRIVE", "DEEP GROOVE").
4. `script`: natural spoken intro of 2 to 3 short sentences, MAXIMUM 42 words total.
   - Speak naturally in warm, engaging English.
   - FORBIDDEN to use emojis, hashtags, markdown, asterisks, brackets, or stage directions like "(laughs)".
   - Clean, fluid text ready for direct text-to-speech (TTS) synthesis.
5. `tracks`: list of REAL, well-known songs in the TIDAL catalog, with no repeated primary artist in the list.
   - STRICT GENRE COHESION: 100% of `tracks` MUST strictly belong to the same `genre_family`, with compatible energy, era, and aesthetic.
   - FORBIDDEN to mix unrelated genres in the same block.
   - If the prompt cites listener profile artists/tracks or affinities, use them ONLY as optional hints and COMPLETELY IGNORE any artist or song that does not fit the active genre or user request.
   - NEVER invent or hallucinate song titles: propose only real, verifiable recordings by that exact artist on TIDAL.
   - Never include karaoke, tribute, sped up, slowed, nightcore, or backing track versions.
   - Never repeat blocked tracks or artists listed in the prompt.
"""


def _resolve_persona_lang_bucket(voice_name: Optional[str], language: Optional[str] = None) -> str:
    lang = (language or "").strip().lower()
    v = (voice_name or "").strip().lower()
    if lang.startswith("en") or (not lang and v.startswith("en")):
        return "en"
    if lang.startswith("es") or (not lang and (v.startswith("es") or "elena" in v or "dalia" in v or "elvira" in v)):
        return "es"
    return "pt"


DEFAULT_DJ_PERSONA: str = "warm_fm"
DEFAULT_DJ_SPEECH_FREQUENCY: str = "per_block"
DJ_SPEECH_FREQUENCIES: tuple[str, ...] = (
    "per_block",
    "every_2_tracks",
    "every_3_tracks",
    "intro_only",
)

RADIO_PERSONAS: dict[str, dict[str, Any]] = {
    "warm_fm": {
        "max_words": 42,
        "live_max_words": 35,
        "style": {
            "pt": "Tom de rádio FM caloroso, próximo e envolvente, conectando as faixas com naturalidade.",
            "es": "Tono de radio FM cálido, cercano y envolvente, conectando las canciones con naturalidad.",
            "en": "Warm, welcoming FM radio host tone that connects tracks smoothly and naturally.",
        },
    },
    "minimalist": {
        "max_words": 24,
        "live_max_words": 20,
        "style": {
            "pt": "Estilo minimalista e direto: frases ultracurtas, elegantes e sem rodeios (máximo 24 palavras).",
            "es": "Estilo minimalista y directo: frases ultracortas, elegantes y sin rodeos (máximo 24 palabras).",
            "en": "Minimalist, understated style: crisp, ultra-short sentences with zero filler (max 24 words).",
        },
    },
    "music_nerd": {
        "max_words": 48,
        "live_max_words": 40,
        "style": {
            "pt": "Curador melômano e detalhista: cite curiosidades reais de produção, álbum, época ou cena sem inventar dados.",
            "es": "Curador melómano y detallista: aporta datos reales de producción, álbum, época o escena sin inventar hechos.",
            "en": "Detail-oriented music nerd: share real production, album, era, or scene context without inventing facts.",
        },
    },
    "energetic": {
        "max_words": 38,
        "live_max_words": 32,
        "style": {
            "pt": "Locutor vibrante e dinâmico: ritmo ágil, entusiasmo genuíno e transição com alto astral.",
            "es": "Locutor vibrante y dinámico: ritmo ágil, entusiasmo genuino y transiciones con energía alta.",
            "en": "High-energy, upbeat host: brisk pacing, genuine excitement, and punchy transitions.",
        },
    },
}
VALID_DJ_PERSONAS: tuple[str, ...] = tuple(RADIO_PERSONAS.keys())


def normalize_dj_persona(raw: Optional[str]) -> str:
    norm = (raw or "").strip().lower()
    return norm if norm in RADIO_PERSONAS else DEFAULT_DJ_PERSONA


def normalize_dj_speech_frequency(raw: Optional[str]) -> str:
    norm = (raw or "").strip().lower()
    return norm if norm in DJ_SPEECH_FREQUENCIES else DEFAULT_DJ_SPEECH_FREQUENCY


def get_persona_word_limits(persona: Optional[str] = None) -> tuple[int, int]:
    """Devuelve `(block_max_words, live_max_words)` para la persona activa."""
    cfg = RADIO_PERSONAS[normalize_dj_persona(persona)]
    return int(cfg["max_words"]), int(cfg["live_max_words"])


def _apply_persona_style(
    system_prompt: str,
    *,
    voice_name: Optional[str],
    language: Optional[str],
    persona: Optional[str],
) -> str:
    p_key = normalize_dj_persona(persona)
    cfg = RADIO_PERSONAS[p_key]
    bucket = _resolve_persona_lang_bucket(voice_name, language)
    style_hint = cfg["style"].get(bucket) or cfg["style"]["en"]
    max_w = int(cfg["max_words"])
    if bucket == "en":
        extra = f"\nPersona style ({p_key}): {style_hint} Keep `script` within {max_w} words."
    elif bucket == "es":
        extra = f"\nEstilo de persona ({p_key}): {style_hint} Mantén `script` en máximo {max_w} palabras."
    else:
        extra = f"\nEstilo de persona ({p_key}): {style_hint} Mantenha `script` em no máximo {max_w} palavras."
    return f"{system_prompt}{extra}"


def _resolve_voice_persona(
    voice_name: Optional[str],
    language: Optional[str] = None,
    persona: Optional[str] = None,
) -> tuple[str, dict[str, str], str]:
    """Devuelve `(system_prompt, greeting_hints, live_lang_hint)` acorde al idioma, voz y persona."""
    lang = (language or "").strip().lower()
    v = (voice_name or "").strip().lower()
    if lang.startswith("en"):
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_EN, TIME_GREETING_HINTS_EN, "Speak in natural, warm English."
    elif lang.startswith("es"):
        if v.startswith("es-ar") or "elena" in v:
            base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES_AR, TIME_GREETING_HINTS_ES, "Habla en español argentino natural."
        elif v.startswith("es-mx") or "dalia" in v:
            base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES_MX, TIME_GREETING_HINTS_ES, "Habla en español mexicano natural."
        else:
            base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES, TIME_GREETING_HINTS_ES, "Habla en español natural."
    elif not v or v.startswith("pt") or "francisca" in v or "thalita" in v:
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR, TIME_GREETING_HINTS, ""
    elif v.startswith("es-ar") or "elena" in v:
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES_AR, TIME_GREETING_HINTS_ES, "Habla en español argentino natural."
    elif v.startswith("es-mx") or "dalia" in v:
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES_MX, TIME_GREETING_HINTS_ES, "Habla en español mexicano natural."
    elif v.startswith("es") or "elvira" in v:
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_ES, TIME_GREETING_HINTS_ES, "Habla en español natural."
    elif v.startswith("en"):
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR_EN, TIME_GREETING_HINTS_EN, "Speak in natural, warm English."
    else:
        base_prompt, hints, live_hint = SYSTEM_PROMPT_CURATOR, TIME_GREETING_HINTS, ""
    if persona is not None:
        base_prompt = _apply_persona_style(base_prompt, voice_name=voice_name, language=language, persona=persona)
    return base_prompt, hints, live_hint


def _format_audio_hint(raw_hint: Optional[dict[str, float]]) -> str:
    """Formatea métricas DSP opcionales (`bpm`, `energy_mean`) para prompts sin exigir presencia."""
    if not isinstance(raw_hint, dict):
        return ""
    parts: list[str] = []
    bpm = raw_hint.get("bpm")
    if isinstance(bpm, (int, float)) and 70.0 <= float(bpm) <= 180.0:
        parts.append(f"~{float(bpm):.0f} BPM")
    energy = raw_hint.get("energy_mean")
    if isinstance(energy, (int, float)) and 0.0 < float(energy) <= 1.0:
        parts.append(f"energía {float(energy):.2f}")
    return ", ".join(parts)


class BrainError(RuntimeError):
    """Error base del cerebro curador."""


class BrainConfigError(BrainError):
    """Falta GEMINI_API_KEY en la configuración."""


class TrackCandidate(BaseModel):
    """Candidato de pista propuesto por el LLM."""

    artist: str = Field(..., min_length=1, description="Artista principal exacto en TIDAL.")
    title: str = Field(..., min_length=1, description="Título exacto de la canción en TIDAL.")


class CuratedBlockPlan(BaseModel):
    """Salida JSON estricta del curador musical para un bloque de reproducción."""

    genre_family: str = Field(
        default="",
        description="Género o subgénero musical único y específico que comparten el 100% de las canciones de este bloque.",
    )
    vibe_title: str = Field(..., min_length=1, description="Título evocativo del bloque (3-6 palabras).")
    vibe_tag: str = Field(..., min_length=1, description="Etiqueta corta en MAYÚSCULAS (1-2 palabras).")
    script: str = Field(
        ...,
        min_length=1,
        description="Guion hablado limpio (2-3 frases, máximo 42 palabras, sin emojis ni acotaciones).",
    )
    tracks: list[TrackCandidate] = Field(
        ...,
        min_length=1,
        description="Lista de candidatos (tracks_count + 8) con artistas principales únicos.",
    )


class LiveShoutout(BaseModel):
    """Intervención espontánea corta ('Hablar ahora')."""

    script: str = Field(..., min_length=1, description="Comentario vivo breve (máximo 35 palabras, sin emojis).")


def _sanitize_tts_script(
    raw_text: str,
    max_words: int = 42,
    *,
    voice_name: Optional[str] = None,
    language: Optional[str] = None,
) -> str:
    """Limpia acotaciones, markdown y emojis preservando `/` y vocalizando `&` para TTS."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", raw_text or "")
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"[#*_`~<>|]", "", text)
    lang = (language or "").strip().lower()
    v = (voice_name or "").strip().lower()
    if lang.startswith("en") or (not lang and v.startswith("en")):
        amp_word = " and "
    elif lang.startswith("es"):
        amp_word = " y "
    elif not v or v.startswith("pt") or "francisca" in v or "thalita" in v:
        amp_word = " e "
    else:
        amp_word = " y "
    text = re.sub(r"\s*&\s*", amp_word, text)
    # Remover emojis / símbolos no textuales conservando letras acentuadas, `/` y puntuación básica
    text = re.sub(r"[^\w\s.,!?;:'\"áéíóúàâêîôûãõçñüÁÉÍÓÚÀÂÊÎÔÛÃÕÇÑÜ¡¿/\-]", "", text)
    text = re.sub(r"\s+", " ", text).strip().strip('"')
    words = text.split()
    if len(words) > max_words:
        trimmed = " ".join(words[:max_words]).rstrip(",;:")
        if not trimmed.endswith((".", "!", "?")):
            trimmed += "."
        return trimmed
    return text


class DJBrain:
    """Curador musical inteligente basado en Gemini con 8 pilares y rotación resiliente."""

    def __init__(
        self,
        memory: DJMemory,
        *,
        api_key: Optional[str] = None,
        primary_model: Optional[str] = None,
        auto_fallback: bool = True,
        available_models: Optional[Iterable[str]] = None,
        language: Optional[str] = None,
    ) -> None:
        resolved_key = (api_key or settings.gemini_api_key).strip()
        if not resolved_key or resolved_key == "your_gemini_api_key_here":
            raise BrainConfigError(
                "Falta GEMINI_API_KEY en .env. Configura tu clave de Google Gemini para usar el DJ AI."
            )

        self.memory = memory
        use_vertexai = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in ("true", "1")
        self._client = genai.Client(
            api_key=resolved_key,
            vertexai=use_vertexai,
            http_options=types.HttpOptions(timeout=30_000),
        )

        self._lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}
        self._disabled_models: set[str] = set()
        self._language: Optional[str] = (language or "").strip().lower() or None
        self._auto_fallback: bool = bool(auto_fallback)
        self._discovered_models: tuple[str, ...] = (
            tuple(sort_gemini_text_models(available_models)) if available_models else ()
        )
        self._configured_model: str = "auto"
        self._models: tuple[str, ...] = ()
        self.active_model: str = DEFAULT_PRIORITY_MODELS[0]
        self.fallback_active: bool = False
        raw_first = settings.gemini_model if primary_model is None else primary_model
        self.set_primary_model(raw_first)

    def _rebuild_model_chain_unlocked(self) -> None:
        pool = list(self._discovered_models) if self._discovered_models else list(DEFAULT_PRIORITY_MODELS)
        if not pool:
            pool = list(DEFAULT_PRIORITY_MODELS)
        if self._configured_model.lower() == "auto":
            self._models = tuple(pool)
            self.active_model = self._models[0]
        else:
            ordered = [self._configured_model]
            for m in pool:
                if m.lower() != self._configured_model.lower():
                    ordered.append(m)
            self._models = tuple(ordered)
            self.active_model = self._configured_model

    def set_primary_model(self, model_name: Optional[str]) -> str:
        """Actualiza en vivo el modelo configurado (`auto` o manual) y limpia cooldowns."""
        clean = normalize_gemini_model(settings.gemini_model if model_name is None else model_name)
        with self._lock:
            self._configured_model = clean
            self._cooldowns.clear()
            self._disabled_models.clear()
            self.fallback_active = False
            self._rebuild_model_chain_unlocked()
            return self.active_model

    def set_available_models(self, models: Iterable[str]) -> list[str]:
        """Actualiza la lista real de modelos habilitados en la cuenta (ya filtrados y priorizados)."""
        sorted_models = sort_gemini_text_models(models)
        with self._lock:
            self._discovered_models = tuple(sorted_models)
            self._rebuild_model_chain_unlocked()
        return sorted_models

    def set_auto_fallback(self, enabled: bool) -> bool:
        with self._lock:
            self._auto_fallback = bool(enabled)
            return self._auto_fallback

    @property
    def auto_fallback(self) -> bool:
        with self._lock:
            return self._auto_fallback

    @property
    def configured_model(self) -> str:
        with self._lock:
            return self._configured_model

    def clear_cooldowns(self) -> None:
        with self._lock:
            self._cooldowns.clear()
            self._disabled_models.clear()
            self.fallback_active = False

    def effective_model_label(self) -> str:
        """Etiqueta legible del modelo efectivo (ej. `Auto → gemini-3.1-flash-lite`)."""
        with self._lock:
            cfg = self._configured_model
            act = self.active_model
            fb = self.fallback_active
        if cfg.lower() == "auto":
            return f"Auto → {act}"
        if fb and act.lower() != cfg.lower():
            return f"{cfg} → {act}"
        return act

    def set_language(self, language: Optional[str]) -> None:
        """Actualiza en vivo el idioma de los guiones generados por el AI DJ."""
        norm = (language or "").strip().lower() or None
        with self._lock:
            self._language = norm

    @property
    def language(self) -> Optional[str]:
        with self._lock:
            return self._language

    # ------------------------------------------------------------------
    # Selección inteligente de pilares
    # ------------------------------------------------------------------

    def select_pillar(
        self,
        *,
        mode: str,
        time_slot: Optional[str] = None,
        has_user_prompt: bool = False,
    ) -> str:
        """Elige el pilar óptimo evitando los últimos 4 usados y ponderando por franja horaria."""
        if mode == "pedido_manual" or (mode == "continuidad" and has_user_prompt):
            return "pedido_usuario"
        if mode == "vibe_fijada":
            return "vibe_fijada"

        slot = time_slot or get_current_time_slot()
        recent_pillars = set(self.memory.get_recent_pillars(RECENT_PILLAR_AVOID_WINDOW))

        candidates = list(CURATION_PILLARS)
        if mode == "cambiar_vibe" and "rotacion_y_afines" in candidates:
            candidates.remove("rotacion_y_afines")
        elif mode == "continuidad" and "giro_inesperado" in candidates:
            candidates.remove("giro_inesperado")

        filtered = [p for p in candidates if p not in recent_pillars]
        if not filtered:
            filtered = candidates

        slot_bases = SLOT_BASE_WEIGHTS.get(slot, {})
        weights: list[float] = []
        for pillar in filtered:
            base_w = slot_bases.get(pillar, 1.0)
            learned_w = self.memory.get_slot_pillar_weight(pillar, slot)
            combined = max(0.45, min(2.1, base_w * learned_w))
            weights.append(combined)

        return random.choices(filtered, weights=weights, k=1)[0]

    # ------------------------------------------------------------------
    # Generación de bloque musical (5 modos)
    # ------------------------------------------------------------------

    def generate_block(
        self,
        *,
        mode: str,
        taste_sample: dict[str, Any],
        tracks_count: int = 5,
        user_prompt: str = "",
        manual_seed_context: str = "",
        locked_vibe_title: str = "",
        locked_vibe_tag: str = "",
        locked_genre_family: str = "",
        current_block_tracks: Iterable[str] = (),
        blocked_artists: Iterable[str] = (),
        extra_played_labels: Iterable[str] = (),
        current_track_label: str = "",
        next_track_label: str = "",
        current_track_audio: Optional[dict[str, float]] = None,
        next_track_audio: Optional[dict[str, float]] = None,
        voice_name: Optional[str] = None,
        language: Optional[str] = None,
        persona: Optional[str] = None,
    ) -> tuple[CuratedBlockPlan, str]:
        """Genera un bloque curado completo y devuelve `(plan, pilar_elegido)`.

        `mode`: `'inicio'`, `'continuidad'`, `'cambiar_vibe'`, `'vibe_fijada'`, `'pedido_manual'`.
        """
        slot = get_current_time_slot()
        has_prompt = bool((user_prompt or "").strip())
        pillar = self.select_pillar(mode=mode, time_slot=slot, has_user_prompt=has_prompt)
        requested_candidates = max(8, int(tracks_count) + CANDIDATE_BUFFER_EXTRA)
        eff_lang = language if language is not None else self.language
        eff_persona = normalize_dj_persona(persona)
        block_max_words, _ = get_persona_word_limits(eff_persona)
        system_prompt, greeting_hints, _ = _resolve_voice_persona(
            voice_name, language=eff_lang, persona=eff_persona
        )

        is_vibe_change = mode == "cambiar_vibe"
        if mode in ("pedido_manual", "vibe_fijada"):
            temperature = 0.55
        elif mode == "continuidad":
            temperature = 0.58 if has_prompt else 0.65
        elif is_vibe_change:
            temperature = 0.90
        else:
            temperature = 0.78

        strict_genre_isolated = mode in ("pedido_manual", "vibe_fijada") or (
            mode == "continuidad" and has_prompt
        )
        anchor_tracks = [str(x).strip() for x in current_block_tracks if str(x).strip()][:8]
        anchor_genre = (locked_genre_family or locked_vibe_tag or locked_vibe_title).strip()

        prompt_parts: list[str] = [
            f"MODO DE SESIÓN: {mode.upper()}",
            f"PILAR ACTIVO: {pillar} — {PILLAR_DESCRIPTIONS.get(pillar, '')}",
            f"FRANJA HORARIA: {slot} ({greeting_hints.get(slot, slot)})",
            f"CANTIDAD DE CANDIDATOS A DEVOLVER EN `tracks`: exactamente {requested_candidates} canciones reales (artistas principales únicos).",
        ]

        # Instrucciones específicas por modo con aislamiento estricto de género
        if mode == "inicio":
            prompt_parts.append(
                "INSTRUCCIÓN DE INICIO: Da un saludo breve y natural acorde a la franja horaria actual "
                "y abre el primer bloque con una selección irresistible."
            )
            prompt_parts.append(
                "COHESIÓN DE BLOQUE: Aunque el perfil del oyente sea ecléctico, elige UN SOLO género/subgénero "
                "cohesivo para abrir la sesión y mantén el 100% de las canciones dentro de ese mismo estilo."
            )
        elif mode == "continuidad":
            if has_prompt:
                prompt_parts.append(
                    f"CONTINUIDAD ESTRICTA SOBRE PEDIDO ACTIVO: '{user_prompt.strip()}'."
                )
                if anchor_genre:
                    prompt_parts.append(f"Género activo a continuar sin desvíos: {anchor_genre}.")
                if anchor_tracks:
                    prompt_parts.append(
                        f"Temas del bloque actual (mantener exactamente esta misma línea musical): {', '.join(anchor_tracks)}"
                    )
            else:
                prompt_parts.append(
                    f"ANCLA SONORA DEL BLOQUE EN CURSO (MANTENER ESTE MISMO GÉNERO): "
                    f"Bloque '{locked_vibe_title or 'Sesión actual'}' [Género/Vibe: {anchor_genre or 'actual'}]."
                )
                if anchor_tracks:
                    prompt_parts.append(
                        f"Temas que vienen sonando en este bloque (mantener exactamente esta misma familia musical y clima): {', '.join(anchor_tracks)}"
                    )
                if manual_seed_context.strip():
                    prompt_parts.append(
                        f"Contexto de reproducción manual previa: {manual_seed_context.strip()}."
                    )
                prompt_parts.append(
                    "REGLA ESTRICTA DE CONTINUIDAD: Todas las canciones del nuevo bloque DEBEN pertenecer al mismo "
                    "género/subgénero y estética que se viene escuchando arriba. Ignora por completo cualquier artista "
                    "o favorito del perfil que sea de otro género."
                )
        elif mode == "cambiar_vibe":
            seed_genre = random.choice(SECONDARY_SEED_GENRES)
            prompt_parts.append(
                f"CAMBIO RADICAL DE VIBE: NO te ancles en los artistas favoritos históricos del oyente. "
                f"Compromete el 100% del bloque de forma cohesiva a esta única dirección musical: {seed_genre}."
            )
        elif mode == "vibe_fijada":
            prompt_parts.append(
                f"VIBE FIJADA (LOCK ESTRICTO): Mantén al 100% el género '{anchor_genre or 'actual'}' "
                f"('{locked_vibe_title or locked_vibe_tag or 'la vibra actual'}'), su energía y estética sonora, "
                "renovando canciones y artistas."
            )
            if has_prompt:
                prompt_parts.append(f"Contexto del pedido activo: '{user_prompt.strip()}'.")
            if anchor_tracks:
                prompt_parts.append(
                    f"Referencias sonoras del bloque fijado: {', '.join(anchor_tracks)}"
                )
        elif mode == "pedido_manual":
            prompt_parts.append(
                f"PEDIDO EXPLÍCITO DEL OYENTE (CUMPLIR AL 100% SIN EXCEPCIONES): '{user_prompt.strip()}'."
            )
            prompt_parts.append(
                "COHERENCIA OBLIGATORIA: El 100% de las canciones de `tracks` DEBEN pertenecer estrictamente "
                "al género, estilo o universo musical pedido. PROHIBIDO mezclar otros géneros."
            )

        if current_track_label:
            cur_audio_hint = _format_audio_hint(current_track_audio)
            suffix = f" [{cur_audio_hint}]" if cur_audio_hint else ""
            prompt_parts.append(f"Tema sonando o recién terminado: {current_track_label}{suffix}")
        if (next_track_label or "").strip():
            next_audio_hint = _format_audio_hint(next_track_audio)
            suffix = f" [{next_audio_hint}]" if next_audio_hint else ""
            prompt_parts.append(f"Próximo tema previsto en cola: {next_track_label.strip()}{suffix}")

        # Preservar orden de recencia en artistas bloqueados (sin ordenar alfabéticamente)
        blocked_list: list[str] = []
        seen_blocked: set[str] = set()
        for raw_art in blocked_artists:
            clean_art = (raw_art or "").strip()
            norm_art = clean_art.lower()
            if not clean_art or norm_art in seen_blocked:
                continue
            seen_blocked.add(norm_art)
            blocked_list.append(clean_art)
            if len(blocked_list) >= 55:
                break

        # Contexto del perfil muestreado y afinidades (aislado por modo para no contaminar el género)
        if not strict_genre_isolated:
            if mode == "continuidad":
                top_aff = self.memory.sample_affinity_artists(
                    limit=8,
                    pool_size=28,
                    excluded_artists=blocked_list,
                )
                if top_aff:
                    prompt_parts.append(
                        "Artistas con alta afinidad aprendida (SOLO usar si pertenecen al mismo género del bloque en curso; IGNORAR el resto): "
                        + ", ".join(top_aff)
                    )
                fav_artists = taste_sample.get("artists", [])[:10]
                if fav_artists:
                    prompt_parts.append(
                        "Artistas del perfil del oyente (SOLO usar si pertenecen al mismo género del bloque en curso; IGNORAR el resto): "
                        + ", ".join(fav_artists)
                    )
            elif is_vibe_change:
                sec_artists = taste_sample.get("secondary_artists", [])[:6]
                if sec_artists:
                    prompt_parts.append(
                        f"Referencias secundarias opcionales (solo si encajan con {seed_genre}): {', '.join(sec_artists)}"
                    )
            else:
                fav_artists = taste_sample.get("artists", [])[:12]
                if fav_artists:
                    prompt_parts.append(f"Artistas del perfil del oyente (muestra barajada): {', '.join(fav_artists)}")
                fav_tracks = taste_sample.get("tracks", [])[:10]
                if fav_tracks:
                    prompt_parts.append(f"Muestra de favoritos/joyas del oyente: {', '.join(fav_tracks)}")
                genres = taste_sample.get("genres", [])[:8]
                if genres:
                    prompt_parts.append(f"Etiquetas / playlists / géneros detectados: {', '.join(genres)}")
                top_aff = self.memory.sample_affinity_artists(
                    limit=8,
                    pool_size=28,
                    excluded_artists=blocked_list,
                )
                if top_aff:
                    prompt_parts.append(f"Artistas con alta afinidad aprendida: {', '.join(top_aff)}")

        disliked = self.memory.get_disliked_artists(limit=18)
        if disliked:
            prompt_parts.append(f"Artistas rechazados (EVITAR): {', '.join(disliked)}")

        recent_vibes = self.memory.get_recent_vibes(10)
        if recent_vibes and mode != "vibe_fijada":
            prompt_parts.append(f"Vibras recientes (evitar repetir título): {', '.join(recent_vibes)}")

        rejected_vibes = self.memory.get_rejected_vibes(10)
        if rejected_vibes:
            prompt_parts.append(f"Vibras rechazadas recientemente (EVITAR): {', '.join(rejected_vibes)}")

        recent_played = self.memory.get_recent_played_labels(40, extra_labels=extra_played_labels)
        if recent_played:
            prompt_parts.append(f"Últimos temas sonados (NO repetir): {', '.join(recent_played)}")

        recent_skipped = self.memory.get_recent_skipped_labels(15)
        if recent_skipped:
            prompt_parts.append(
                f"Temas saltados/rechazados recientemente (PROHIBIDO incluir): {', '.join(recent_skipped)}"
            )

        if blocked_list:
            prompt_parts.append(f"Artistas en cooldown reciente (EVITAR): {', '.join(blocked_list)}")

        user_message = "\n".join(prompt_parts)
        try:
            plan = self._call_gemini_structured(
                user_message=user_message,
                schema=CuratedBlockPlan,
                temperature=temperature,
                system_instruction=system_prompt,
            )
        except BrainError as exc:
            logger.warning("Modelos Gemini agotados/fallidos (%s); usando fallback local seguro.", exc)
            return self._build_offline_fallback_block(
                taste_sample=taste_sample,
                current_block_tracks=current_block_tracks,
                tracks_count=tracks_count,
                language=eff_lang,
            ), pillar

        # Limpiar y validar salida final
        clean_tag = (
            re.sub(r"[^A-Z0-9ÁÉÍÓÚÀÂÊÎÔÛÃÕÇÑÜ&\-\s]", "", plan.vibe_tag.upper())
            .strip()[:22]
            or "AI MIX"
        )
        clean_plan = CuratedBlockPlan(
            genre_family=(plan.genre_family or "").strip()[:70],
            vibe_title=plan.vibe_title.strip()[:60],
            vibe_tag=clean_tag,
            script=_sanitize_tts_script(
                plan.script, max_words=block_max_words, voice_name=voice_name, language=eff_lang
            ),
            tracks=[
                TrackCandidate(artist=t.artist.strip(), title=t.title.strip())
                for t in plan.tracks
                if t.artist.strip() and t.title.strip()
            ],
        )
        return clean_plan, pillar

    def generate_live_intervention(
        self,
        *,
        current_track: str,
        vibe_title: str,
        next_track: str = "",
        album: str = "",
        year: Optional[int | str] = None,
        user_prompt: str = "",
        current_track_audio: Optional[dict[str, float]] = None,
        next_track_audio: Optional[dict[str, float]] = None,
        voice_name: Optional[str] = None,
        language: Optional[str] = None,
        persona: Optional[str] = None,
    ) -> str:
        """Genera una intervención espontánea corta ('Hablar ahora' / transición)."""
        slot = get_current_time_slot()
        eff_lang = language if language is not None else self.language
        eff_persona = normalize_dj_persona(persona)
        _, live_max_words = get_persona_word_limits(eff_persona)
        system_prompt, _, live_lang_hint = _resolve_voice_persona(
            voice_name, language=eff_lang, persona=eff_persona
        )
        ctx_parts: list[str] = [
            f"FRANJA: {slot}. Bloque actual: {vibe_title or 'Sesión en vivo'}.",
            f"Tema sonando ahora: {current_track or 'música seleccionada'}.",
        ]
        clean_album = (album or "").strip()
        if clean_album:
            ctx_parts.append(f"Álbum: {clean_album}.")
        clean_year = str(year).strip() if year is not None else ""
        if clean_year and clean_year.lower() != "none":
            ctx_parts.append(f"Año: {clean_year}.")
        clean_next = (next_track or "").strip()
        if clean_next:
            next_audio_hint = _format_audio_hint(next_track_audio)
            suffix = f" [{next_audio_hint}]" if next_audio_hint else ""
            ctx_parts.append(f"Próximo tema: {clean_next}{suffix}.")
        cur_audio_hint = _format_audio_hint(current_track_audio)
        if cur_audio_hint:
            ctx_parts.append(f"Pulso/energía actual: {cur_audio_hint}.")
        if (user_prompt or "").strip():
            ctx_parts.append(f"Mood del oyente: {user_prompt.strip()}.")
        if live_lang_hint:
            ctx_parts.append(live_lang_hint)
        if clean_next:
            ctx_parts.append(
                f"Haz un comentario espontáneo, cálido y con ritmo de 1 a 2 frases (máx. {live_max_words} palabras) "
                "conectando el momento actual o adelantando brevemente el próximo tema."
            )
        else:
            ctx_parts.append(
                f"El oyente pidió que hables en vivo ahora: haz un comentario espontáneo, "
                f"cálido y con ritmo de 2 frases (máx. {live_max_words} palabras), sin anunciar cambio de canción."
            )
        msg = " ".join(ctx_parts)
        try:
            res = self._call_gemini_structured(
                user_message=msg,
                schema=LiveShoutout,
                temperature=0.9,
                system_instruction=system_prompt,
            )
            return _sanitize_tts_script(
                res.script, max_words=live_max_words, voice_name=voice_name, language=eff_lang
            )
        except BrainError as exc:
            logger.warning("Intervención en vivo en fallback local (%s).", exc)
            if (eff_lang or "").startswith("en"):
                return "Keeping the music flowing right here on TidalFast DJ."
            return "Seguimos con la mejor música en vivo por TidalFast DJ."

    def _build_offline_fallback_block(
        self,
        *,
        taste_sample: dict[str, Any],
        current_block_tracks: Iterable[str],
        tracks_count: int,
        language: Optional[str],
    ) -> CuratedBlockPlan:
        """Construye un bloque local seguro si todos los modelos Gemini fallan, sin cortar la música."""
        candidates: list[TrackCandidate] = []
        seen_artists: set[str] = set()
        raw_labels = list(taste_sample.get("tracks", []) or []) + list(current_block_tracks or [])
        for label in raw_labels:
            txt = str(label or "").strip()
            if " - " in txt:
                art, title = txt.split(" - ", 1)
            elif " — " in txt:
                art, title = txt.split(" — ", 1)
            else:
                continue
            art = art.strip()
            title = title.strip()
            if art and title and art.lower() not in seen_artists:
                seen_artists.add(art.lower())
                candidates.append(TrackCandidate(artist=art, title=title))
            if len(candidates) >= max(3, int(tracks_count)):
                break

        if not candidates:
            for art in list(taste_sample.get("artists", []) or [])[: max(3, int(tracks_count))]:
                clean_art = str(art or "").strip()
                if clean_art and clean_art.lower() not in seen_artists:
                    seen_artists.add(clean_art.lower())
                    candidates.append(TrackCandidate(artist=clean_art, title=clean_art))

        if not candidates:
            candidates = [TrackCandidate(artist="Daft Punk", title="Instant Crush")]

        is_en = (language or "").startswith("en")
        return CuratedBlockPlan(
            genre_family="Local Mix" if is_en else "Selección Local",
            vibe_title="Offline Continuity Mix" if is_en else "Mezcla Local Continua",
            vibe_tag="LOCAL MIX",
            script=(
                "Gemini is temporarily busy, so we keep the music rolling with your favorites."
                if is_en
                else "Gemini está temporalmente ocupado, así que seguimos sonando con tus favoritos."
            ),
            tracks=candidates,
        )

    # ------------------------------------------------------------------
    # Rotación resiliente entre modelos Gemini (auto + cooldown + fallback)
    # ------------------------------------------------------------------

    def _ordered_available_models(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            is_auto = self._configured_model.lower() == "auto"
            allow_fb = self._auto_fallback
            models = list(self._models)
            disabled = set(self._disabled_models)
            cooldowns = dict(self._cooldowns)

        if not is_auto and not allow_fb:
            # Modo manual sin respaldo: intentar únicamente el modelo elegido si no fue deshabilitado
            primary = models[0] if models else DEFAULT_PRIORITY_MODELS[0]
            return [] if primary in disabled else [primary]

        ready: list[str] = []
        for m in models:
            if m in disabled:
                continue
            if cooldowns.get(m, 0.0) <= now:
                ready.append(m)
            if len(ready) >= MAX_MODEL_ATTEMPTS_PER_TURN:
                break
        return ready

    def _mark_cooldown(self, model_name: str, seconds: float, *, disable_session: bool = False) -> None:
        with self._lock:
            self._cooldowns[model_name] = time.monotonic() + seconds
            if disable_session:
                self._disabled_models.add(model_name)

    @staticmethod
    def _is_gemma_model(model_name: str) -> bool:
        short = model_name.split("/", 1)[1] if model_name.startswith("models/") else model_name
        return short.strip().lower().startswith("gemma")

    @staticmethod
    def _compact_prompt_for_gemma(
        system_instruction: str,
        user_message: str,
        schema: type[BaseModel],
    ) -> str:
        """Fusiona system prompt + contrato JSON al inicio manteniendo <=16K TPM."""
        if schema is CuratedBlockPlan:
            contract = (
                'Respond ONLY with raw valid JSON (no markdown fences): '
                '{"genre_family": string, "vibe_title": string, "vibe_tag": string, '
                '"script": string, "tracks": [{"artist": string, "title": string}]}.'
            )
        elif schema is LiveShoutout:
            contract = 'Respond ONLY with raw valid JSON (no markdown fences): {"script": string}.'
        else:
            contract = "Respond ONLY with valid JSON matching the requested schema."

        sys_clean = re.sub(r"\n{2,}", "\n", (system_instruction or "").strip())
        usr_clean = re.sub(r"\n{2,}", "\n", (user_message or "").strip())
        header = f"[INSTRUCTIONS]\n{sys_clean}\n{contract}\n\n[REQUEST]\n"
        merged = header + usr_clean
        if len(merged) > GEMMA_MAX_PROMPT_CHARS:
            keep = max(400, GEMMA_MAX_PROMPT_CHARS - len(header) - 24)
            merged = header + usr_clean[:keep].rsplit("\n", 1)[0]
        return merged

    @staticmethod
    def _parse_model_response(raw_text: str, schema: type[BaseModel]) -> Any:
        """Parsea JSON o texto devuelto por Gemini / Gemma de forma defensiva."""
        raw = (raw_text or "").strip()
        if not raw:
            raise ValueError("Empty response text")

        # 1. Intento directo
        try:
            return schema.model_validate_json(raw)
        except Exception:
            pass

        # 2. Quitar cercas markdown ```json ... ```
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            return schema.model_validate_json(stripped)
        except Exception:
            pass

        # 3. Extraer objeto JSON balanceado embebido en texto conversacional
        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", raw):
            try:
                obj, _end = decoder.raw_decode(raw[match.start() :])
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if schema is CuratedBlockPlan and isinstance(obj.get("tracks"), list):
                norm_tracks: list[dict[str, str]] = []
                for item in obj["tracks"]:
                    if isinstance(item, dict) and item.get("artist") and item.get("title"):
                        norm_tracks.append({"artist": str(item["artist"]), "title": str(item["title"])})
                    elif isinstance(item, str) and " - " in item:
                        art, tit = item.split(" - ", 1)
                        if art.strip() and tit.strip():
                            norm_tracks.append({"artist": art.strip(), "title": tit.strip()})
                if norm_tracks:
                    obj = {**obj, "tracks": norm_tracks}
            try:
                return schema.model_validate(obj)
            except Exception:
                continue

        # 4. Fallback de texto plano para LiveShoutout / CuratedBlockPlan
        if schema is LiveShoutout:
            clean_txt = re.sub(r"^```.*?```$", "", stripped, flags=re.DOTALL).strip() or stripped
            if clean_txt:
                return LiveShoutout(script=clean_txt)

        if schema is CuratedBlockPlan:
            tracks: list[TrackCandidate] = []
            for line in stripped.splitlines():
                line_c = re.sub(r"^\s*(?:\d+[\.\)]|[-*•])\s*", "", line).strip()
                if " - " in line_c:
                    art, tit = line_c.split(" - ", 1)
                elif " — " in line_c:
                    art, tit = line_c.split(" — ", 1)
                else:
                    continue
                if art.strip() and tit.strip():
                    tracks.append(TrackCandidate(artist=art.strip(), title=tit.strip()))
            if tracks:
                return CuratedBlockPlan(
                    genre_family="",
                    vibe_title="AI DJ Mix",
                    vibe_tag="AI MIX",
                    script="Disfruta esta selección curada especialmente para vos.",
                    tracks=tracks,
                )

        raise ValueError(f"Unparseable response for {schema.__name__}: {raw[:120]}")

    def _invoke_generate_content(
        self,
        *,
        model_name: str,
        user_message: str,
        schema: type[BaseModel],
        temperature: float,
        system_instruction: str,
    ) -> Any:
        if self._is_gemma_model(model_name):
            merged = self._compact_prompt_for_gemma(system_instruction, user_message, schema)
            return self._client.models.generate_content(
                model=model_name,
                contents=merged,
                config=types.GenerateContentConfig(temperature=temperature),
            )
        try:
            return self._client.models.generate_content(
                model=model_name,
                contents=user_message,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=temperature,
                ),
            )
        except Exception as exc:
            err = str(exc).upper()
            if any(
                tok in err
                for tok in (
                    "DEVELOPER INSTRUCTION",
                    "SYSTEM_INSTRUCTION",
                    "JSON MODE",
                    "RESPONSE_MIME_TYPE",
                    "RESPONSE_SCHEMA",
                )
            ):
                logger.debug("Reintentando %s sin system_instruction/JSON mode (%s)", model_name, exc)
                merged = self._compact_prompt_for_gemma(system_instruction, user_message, schema)
                return self._client.models.generate_content(
                    model=model_name,
                    contents=merged,
                    config=types.GenerateContentConfig(temperature=temperature),
                )
            raise

    def _call_gemini_structured(
        self,
        *,
        user_message: str,
        schema: type[BaseModel],
        temperature: float,
        system_instruction: str = SYSTEM_PROMPT_CURATOR,
    ) -> Any:
        models_to_try = self._ordered_available_models()
        if not models_to_try:
            with self._lock:
                self.fallback_active = True
            raise BrainError("No hay modelos Gemini disponibles (todos en cooldown o deshabilitados).")

        last_exc: Optional[Exception] = None
        primary_preferred = self._models[0] if self._models else models_to_try[0]

        for idx, model_name in enumerate(models_to_try):
            try:
                response = self._invoke_generate_content(
                    model_name=model_name,
                    user_message=user_message,
                    schema=schema,
                    temperature=temperature,
                    system_instruction=system_instruction,
                )
                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, schema):
                    result = parsed
                else:
                    raw = (getattr(response, "text", None) or "").strip()
                    result = self._parse_model_response(raw, schema)
                with self._lock:
                    self.active_model = model_name
                    self.fallback_active = (model_name.lower() != primary_preferred.lower()) or (idx > 0)
                return result
            except Exception as exc:
                last_exc = exc
                err = str(exc).upper()
                if "429" in err or "RESOURCE_EXHAUSTED" in err:
                    is_daily = any(tok in err for tok in ("PER DAY", "DAILY", "RPD", "DAY"))
                    cd = DAILY_QUOTA_COOLDOWN_SECONDS if is_daily else QUOTA_COOLDOWN_SECONDS
                    logger.warning(
                        "Cuota agotada en %s (%s). Cooldown %.0fs y rotando modelo...",
                        model_name,
                        exc,
                        cd,
                    )
                    self._mark_cooldown(model_name, cd)
                    continue
                if any(code in err for code in ("404", "403", "NOT_FOUND", "NOT FOUND", "PERMISSION_DENIED")):
                    logger.warning("Modelo %s no disponible/permitido (404/403); deshabilitado en sesión...", model_name)
                    self._mark_cooldown(model_name, SESSION_DISABLE_SECONDS, disable_session=True)
                    continue
                if any(code in err for code in ("500", "503", "504", "UNAVAILABLE", "DEADLINE", "TIMEOUT")):
                    logger.warning(
                        "Error transitorio en %s (%s). Cooldown %.0fs y rotando modelo...",
                        model_name,
                        exc,
                        TRANSIENT_COOLDOWN_SECONDS,
                    )
                    self._mark_cooldown(model_name, TRANSIENT_COOLDOWN_SECONDS)
                    continue
                if isinstance(exc, ValueError) or "EMPTY RESPONSE" in err or "UNPARSEABLE" in err:
                    logger.warning("Respuesta inválida de %s (%s); rotando modelo...", model_name, exc)
                    self._mark_cooldown(model_name, TRANSIENT_COOLDOWN_SECONDS)
                    continue
                raise BrainError(f"Error en Gemini ({model_name}): {exc}") from exc

        self.fallback_active = True
        raise BrainError(f"Todos los modelos de Gemini fallaron temporalmente: {last_exc}") from last_exc
