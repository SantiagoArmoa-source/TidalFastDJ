"""Memoria y aprendizaje a largo plazo del DJ AI (TidalFast DJ).

Características:
- Persistencia portable en SQLite (`dj_memory.db`, modo `WAL` con transacciones explícitas).
- Migración automática de una sola vez desde `dj_memory.json` (sin borrar el archivo legado).
- Exportación/importación JSON versionada (`export_json` / `import_json`) compatible con Room/Android.
- Historiales rodantes acotados:
  played (2000), skipped (500), completed (500), rejected_vibes (60),
  recent_vibes (36), recent_pillars (20).
- Cooldowns anti-repetición:
  * Temas reproducidos excluidos por 21 días (504 h).
  * Temas saltados excluidos por 45 días (1080 h).
  * Artistas recientes bloqueados (últimas 50 canciones / 48 h + bloque actual).
- Puntajes con decaimiento temporal exponencial (vida media de 45 días):
  `artist_scores` (máx. 600) y `vibe_scores` (máx. 300).
- Preferencias por franja horaria (`manana`, `tarde`, `noche`, `madrugada`).
- Sistema de feedback implícito/explícito y progresión RPG: `nivel = 1 + floor(sqrt(xp / 45))`.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import random
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from config import BASE_DIR, atomic_write_text

logger = logging.getLogger(__name__)

DEFAULT_MEMORY_FILE: Path = BASE_DIR / "dj_memory.db"

METADATA_KEYS: tuple[str, ...] = (
    "version",
    "xp",
    "sets_started",
    "likes_count",
    "dislikes_count",
    "completed_count",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value_int INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS track_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('played', 'skipped', 'completed')),
    track_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_track_events_kind_ts ON track_events(kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_track_events_kind_track ON track_events(kind, track_id);

CREATE TABLE IF NOT EXISTS rejected_vibes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vibe TEXT NOT NULL,
    pillar TEXT NOT NULL,
    slot TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rejected_vibes_ts ON rejected_vibes(ts DESC);

CREATE TABLE IF NOT EXISTS recent_vibes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vibe TEXT NOT NULL,
    tag TEXT NOT NULL,
    pillar TEXT NOT NULL,
    slot TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recent_vibes_ts ON recent_vibes(ts DESC);

CREATE TABLE IF NOT EXISTS recent_pillars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pillar TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artist_scores (
    norm_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    score REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artist_scores_ts ON artist_scores(ts DESC);

CREATE TABLE IF NOT EXISTS vibe_scores (
    norm_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    score REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vibe_scores_ts ON vibe_scores(ts DESC);

CREATE TABLE IF NOT EXISTS slot_scores (
    kind TEXT NOT NULL CHECK (kind IN ('pillar', 'vibe')),
    slot TEXT NOT NULL,
    norm_key TEXT NOT NULL,
    score REAL NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (kind, slot, norm_key)
);
CREATE INDEX IF NOT EXISTS idx_slot_scores_kind_slot_ts ON slot_scores(kind, slot, ts DESC);
"""

# Límites rodantes
MAX_PLAYED = 2000
MAX_SKIPPED = 500
MAX_COMPLETED = 500
MAX_REJECTED_VIBES = 60
MAX_RECENT_VIBES = 36
MAX_RECENT_PILLARS = 20
MAX_ARTIST_SCORES = 600
MAX_VIBE_SCORES = 300

# Ventanas de cooldown (segundos)
PLAYED_COOLDOWN_SECONDS = 21 * 24 * 3600       # 21 días (504 h)
SKIPPED_COOLDOWN_SECONDS = 45 * 24 * 3600     # 45 días (1080 h)
RECENT_ARTIST_HOURS = 48
RECENT_ARTIST_TRACK_WINDOW = 50

# Vida media de decaimiento exponencial (45 días)
HALF_LIFE_DAYS = 45.0
HALF_LIFE_SECONDS = HALF_LIFE_DAYS * 24 * 3600
LN2 = math.log(2.0)

TIME_SLOTS: tuple[str, ...] = ("manana", "tarde", "noche", "madrugada")


def get_current_time_slot(now: Optional[datetime] = None) -> str:
    """Clasifica la hora actual en `manana`, `tarde`, `noche` o `madrugada`."""
    hour = (now or datetime.now()).hour
    if 6 <= hour < 12:
        return "manana"
    if 12 <= hour < 19:
        return "tarde"
    if 19 <= hour < 24:
        return "noche"
    return "madrugada"


def normalize_key(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def primary_artist_name(artist_field: str) -> str:
    """Extrae el artista principal de cadenas como 'Artist A, Artist B feat. C'."""
    raw = (artist_field or "").strip()
    for sep in (",", " feat.", " ft.", " & ", " x ", " / ", ";"):
        idx = raw.lower().find(sep)
        if idx > 0:
            raw = raw[:idx]
    return raw.strip() or "Artista desconocido"


_EDITION_TAG_RE = re.compile(
    r"\b(?:remaster(?:ed|izado)?|deluxe|edition|edici[oó]n|version|versi[oó]n|mono|stereo"
    r"|radio\s+edit|single\s+edit|album\s+version|single\s+version|original\s+mix"
    r"|extended\s+mix|club\s+mix|anniversary|expanded|bonus(?:\s+track)?|explicit|clean"
    r"|live|ao\s+vivo|en\s+vivo|unplugged|acoustic|ac[uú]stico|(?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_FEAT_PAREN_RE = re.compile(r"\(\s*(?:feat\.?|ft\.?|featuring)\b[^)]*\)", re.IGNORECASE)
_FEAT_BRACKET_RE = re.compile(r"\[\s*(?:feat\.?|ft\.?|featuring)\b[^\]]*\]", re.IGNORECASE)
_FEAT_TAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\b.+$", re.IGNORECASE)
_PAREN_OR_BRACKET_RE = re.compile(r"\(([^)]*)\)|\[([^\]]*)\]")


def canonical_track_title(title: str) -> str:
    """Normaliza un título quitando etiquetas de remaster/edición/featuring sin borrar el título."""
    raw = (title or "").strip()
    if not raw:
        return ""
    s = _FEAT_PAREN_RE.sub(" ", raw)
    s = _FEAT_BRACKET_RE.sub(" ", s)
    s = _FEAT_TAIL_RE.sub("", s)

    def _strip_edition_bracket(match: re.Match[str]) -> str:
        inner = match.group(1) if match.group(1) is not None else (match.group(2) or "")
        if _EDITION_TAG_RE.search(inner):
            return " "
        return f" {inner} "

    s = _PAREN_OR_BRACKET_RE.sub(_strip_edition_bracket, s)
    parts = re.split(r"\s+[-–—]\s+", s)
    while len(parts) > 1 and _EDITION_TAG_RE.search(parts[-1]):
        parts.pop()
    s = " ".join(parts)
    s = re.sub(r"[^\w\s]", " ", s.lower())
    cleaned = " ".join(s.split())
    return cleaned or normalize_key(raw)


def canonical_track_key(artist: str, title: str) -> str:
    """Devuelve clave canónica `'artista_principal|titulo_base'` o `''` si falta alguno."""
    if not (artist or "").strip() or not (title or "").strip():
        return ""
    p_art = normalize_key(primary_artist_name(artist))
    c_title = canonical_track_title(title)
    if not p_art or not c_title:
        return ""
    return f"{p_art}|{c_title}"


def _decay_value(score: float, last_ts: float, now_ts: float) -> float:
    try:
        s = float(score)
        lt = float(last_ts)
        nt = float(now_ts)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(s):
        return 0.0
    if not (math.isfinite(lt) and math.isfinite(nt)):
        return s
    elapsed = nt - lt
    if elapsed <= 0.0 or not math.isfinite(elapsed):
        return s if elapsed <= 0.0 else 0.0
    exponent = -LN2 * (elapsed / HALF_LIFE_SECONDS)
    if exponent < -700.0:
        return 0.0
    result = s * math.exp(exponent)
    return result if math.isfinite(result) else 0.0


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


class DJMemory:
    """Almacén persistente thread-safe de memoria musical, afinidades y progresión XP."""

    def __init__(self, path: Optional[Path] = None) -> None:
        raw_path = Path(path) if path else DEFAULT_MEMORY_FILE
        if raw_path.suffix.lower() == ".json":
            self._legacy_json_path: Path = raw_path
            self.db_path: Path = raw_path.with_suffix(".db")
        else:
            self.db_path = raw_path
            self._legacy_json_path = raw_path.with_suffix(".json")
        self.path: Path = self.db_path
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._closed: bool = False
        self._conn: Optional[sqlite3.Connection] = None
        self._data: dict[str, Any] = self._empty_state()
        self._init_and_load()

    def __enter__(self) -> DJMemory:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Cierra la conexión SQLite esperando cualquier escritura en curso."""
        with self._io_lock:
            self._closed = True
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error as exc:
                    logger.warning("Error cerrando %s: %s", self.db_path, exc)

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "version": 1,
            "xp": 0,
            "sets_started": 0,
            "likes_count": 0,
            "dislikes_count": 0,
            "completed_count": 0,
            "played": [],          # [{"id", "title", "artist", "ts"}]
            "skipped": [],         # [{"id", "title", "artist", "ts"}]
            "completed": [],       # [{"id", "title", "artist", "ts"}]
            "rejected_vibes": [],  # [{"vibe", "pillar", "slot", "ts"}]
            "recent_vibes": [],    # [{"vibe", "tag", "pillar", "ts"}]
            "recent_pillars": [],  # ["rotacion_y_afines", ...]
            "artist_scores": {},   # {norm_artist: {"name", "score", "ts"}}
            "vibe_scores": {},     # {norm_vibe: {"label", "score", "ts"}}
            "slot_pillars": {slot: {} for slot in TIME_SLOTS},  # {slot: {pillar: {"score", "ts"}}}
            "slot_vibes": {slot: {} for slot in TIME_SLOTS},    # {slot: {vibe: {"score", "ts"}}}
        }

    # ------------------------------------------------------------------
    # Persistencia atómica JSON
    # ------------------------------------------------------------------

    @classmethod
    def _sanitize_loaded_state(cls, raw: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Sanitiza estructura y elementos internos cargados desde JSON descartando entradas corruptas."""
        base = cls._empty_state()
        dropped = 0

        for int_key in ("version", "xp", "sets_started", "likes_count", "dislikes_count", "completed_count"):
            if int_key in raw:
                val = raw[int_key]
                if isinstance(val, int) and not isinstance(val, bool):
                    min_val = 1 if int_key == "version" else 0
                    base[int_key] = max(min_val, val)
                else:
                    dropped += 1

        for list_key, max_len in (
            ("played", MAX_PLAYED),
            ("skipped", MAX_SKIPPED),
            ("completed", MAX_COMPLETED),
        ):
            raw_list = raw.get(list_key)
            if list_key in raw:
                if isinstance(raw_list, list):
                    clean_tracks: list[dict[str, Any]] = []
                    for item in raw_list:
                        if not isinstance(item, dict):
                            dropped += 1
                            continue
                        raw_id = item.get("id")
                        title = item.get("title")
                        artist = item.get("artist")
                        ts = _finite_float(item.get("ts"))
                        if (
                            isinstance(raw_id, bool)
                            or not isinstance(raw_id, (str, int))
                            or not str(raw_id).strip()
                            or not isinstance(title, str)
                            or not isinstance(artist, str)
                            or ts is None
                        ):
                            dropped += 1
                            continue
                        clean_tracks.append(
                            {"id": str(raw_id), "title": title, "artist": artist, "ts": ts}
                        )
                    base[list_key] = clean_tracks[-max_len:]
                else:
                    dropped += 1

        if "rejected_vibes" in raw:
            raw_rej = raw.get("rejected_vibes")
            if isinstance(raw_rej, list):
                clean_rej: list[dict[str, Any]] = []
                for item in raw_rej:
                    if not isinstance(item, dict):
                        dropped += 1
                        continue
                    vibe = item.get("vibe")
                    pillar = item.get("pillar", "")
                    slot = item.get("slot", "")
                    ts = _finite_float(item["ts"]) if "ts" in item else 0.0
                    if (
                        not isinstance(vibe, str)
                        or not vibe.strip()
                        or not isinstance(pillar, str)
                        or not isinstance(slot, str)
                        or ts is None
                    ):
                        dropped += 1
                        continue
                    clean_rej.append({"vibe": vibe, "pillar": pillar, "slot": slot, "ts": ts})
                base["rejected_vibes"] = clean_rej[-MAX_REJECTED_VIBES:]
            else:
                dropped += 1

        if "recent_vibes" in raw:
            raw_rv = raw.get("recent_vibes")
            if isinstance(raw_rv, list):
                clean_rv: list[dict[str, Any]] = []
                for item in raw_rv:
                    if not isinstance(item, dict):
                        dropped += 1
                        continue
                    vibe = item.get("vibe")
                    tag = item.get("tag", "")
                    pillar = item.get("pillar", "")
                    slot = item.get("slot", "")
                    ts = _finite_float(item["ts"]) if "ts" in item else 0.0
                    if (
                        not isinstance(vibe, str)
                        or not isinstance(tag, str)
                        or not isinstance(pillar, str)
                        or not isinstance(slot, str)
                        or ts is None
                    ):
                        dropped += 1
                        continue
                    clean_rv.append({"vibe": vibe, "tag": tag, "pillar": pillar, "slot": slot, "ts": ts})
                base["recent_vibes"] = clean_rv[-MAX_RECENT_VIBES:]
            else:
                dropped += 1

        if "recent_pillars" in raw:
            raw_rp = raw.get("recent_pillars")
            if isinstance(raw_rp, list):
                clean_rp: list[str] = []
                for item in raw_rp:
                    if isinstance(item, str) and item.strip():
                        clean_rp.append(item)
                    else:
                        dropped += 1
                base["recent_pillars"] = clean_rp[-MAX_RECENT_PILLARS:]
            else:
                dropped += 1

        for bucket_key, label_field, max_items in (
            ("artist_scores", "name", MAX_ARTIST_SCORES),
            ("vibe_scores", "label", MAX_VIBE_SCORES),
        ):
            if bucket_key in raw:
                raw_bucket = raw.get(bucket_key)
                if isinstance(raw_bucket, dict):
                    clean_bucket: dict[str, dict[str, Any]] = {}
                    for k, entry in raw_bucket.items():
                        if not isinstance(k, str) or not k.strip() or not isinstance(entry, dict):
                            dropped += 1
                            continue
                        label = entry.get(label_field)
                        score = _finite_float(entry.get("score"))
                        ts = _finite_float(entry.get("ts"))
                        if not isinstance(label, str) or not label.strip() or score is None or ts is None:
                            dropped += 1
                            continue
                        clean_bucket[k] = {label_field: label, "score": score, "ts": ts}
                        if len(clean_bucket) >= max_items:
                            break
                    base[bucket_key] = clean_bucket
                else:
                    dropped += 1

        for slot_key in ("slot_pillars", "slot_vibes"):
            if slot_key in raw:
                raw_slots = raw.get(slot_key)
                if isinstance(raw_slots, dict):
                    clean_slots: dict[str, dict[str, dict[str, float]]] = {slot: {} for slot in TIME_SLOTS}
                    for slot_name, sub in raw_slots.items():
                        if not isinstance(slot_name, str) or not slot_name.strip() or not isinstance(sub, dict):
                            dropped += 1
                            continue
                        clean_sub: dict[str, dict[str, float]] = {}
                        for k, entry in sub.items():
                            if not isinstance(k, str) or not k.strip() or not isinstance(entry, dict):
                                dropped += 1
                                continue
                            score = _finite_float(entry.get("score"))
                            ts = _finite_float(entry.get("ts"))
                            if score is None or ts is None:
                                dropped += 1
                                continue
                            clean_sub[k] = {"score": score, "ts": ts}
                        clean_slots[slot_name] = clean_sub
                    base[slot_key] = clean_slots
                else:
                    dropped += 1

        return base, dropped

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript(_SCHEMA_SQL)
        return conn

    def _write_state_tx(self, conn: sqlite3.Connection, state: dict[str, Any]) -> None:
        # Phase 0A: sincronización transaccional completa desde _data para diff mínimo y
        # compatibilidad con tests existentes (en Phase 1 se puede pasar a inserts incrementales
        # si el churn de AUTOINCREMENT llegara a importar).
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM metadata")
            conn.executemany(
                "INSERT INTO metadata (key, value_int) VALUES (?, ?)",
                [(k, int(state.get(k, 1 if k == "version" else 0))) for k in METADATA_KEYS],
            )

            conn.execute("DELETE FROM track_events")
            track_rows: list[tuple[str, str, str, str, float]] = []
            for kind, max_len in (
                ("played", MAX_PLAYED),
                ("skipped", MAX_SKIPPED),
                ("completed", MAX_COMPLETED),
            ):
                for item in state.get(kind, [])[-max_len:]:
                    track_rows.append(
                        (
                            kind,
                            str(item["id"]),
                            str(item["title"]),
                            str(item["artist"]),
                            float(item["ts"]),
                        )
                    )
            if track_rows:
                conn.executemany(
                    "INSERT INTO track_events (kind, track_id, title, artist, ts) VALUES (?, ?, ?, ?, ?)",
                    track_rows,
                )

            conn.execute("DELETE FROM rejected_vibes")
            rej_rows = [
                (str(item["vibe"]), str(item.get("pillar", "")), str(item.get("slot", "")), float(item["ts"]))
                for item in state.get("rejected_vibes", [])[-MAX_REJECTED_VIBES:]
            ]
            if rej_rows:
                conn.executemany(
                    "INSERT INTO rejected_vibes (vibe, pillar, slot, ts) VALUES (?, ?, ?, ?)",
                    rej_rows,
                )

            conn.execute("DELETE FROM recent_vibes")
            rv_rows = [
                (
                    str(item["vibe"]),
                    str(item.get("tag", "")),
                    str(item.get("pillar", "")),
                    str(item.get("slot", "")),
                    float(item["ts"]),
                )
                for item in state.get("recent_vibes", [])[-MAX_RECENT_VIBES:]
            ]
            if rv_rows:
                conn.executemany(
                    "INSERT INTO recent_vibes (vibe, tag, pillar, slot, ts) VALUES (?, ?, ?, ?, ?)",
                    rv_rows,
                )

            conn.execute("DELETE FROM recent_pillars")
            rp_rows = [(str(p),) for p in state.get("recent_pillars", [])[-MAX_RECENT_PILLARS:]]
            if rp_rows:
                conn.executemany("INSERT INTO recent_pillars (pillar) VALUES (?)", rp_rows)

            conn.execute("DELETE FROM artist_scores")
            art_rows = [
                (str(k), str(v["name"]), float(v["score"]), float(v["ts"]))
                for k, v in state.get("artist_scores", {}).items()
            ]
            if art_rows:
                conn.executemany(
                    "INSERT INTO artist_scores (norm_key, name, score, ts) VALUES (?, ?, ?, ?)",
                    art_rows,
                )

            conn.execute("DELETE FROM vibe_scores")
            vibe_rows = [
                (str(k), str(v["label"]), float(v["score"]), float(v["ts"]))
                for k, v in state.get("vibe_scores", {}).items()
            ]
            if vibe_rows:
                conn.executemany(
                    "INSERT INTO vibe_scores (norm_key, label, score, ts) VALUES (?, ?, ?, ?)",
                    vibe_rows,
                )

            conn.execute("DELETE FROM slot_scores")
            slot_rows: list[tuple[str, str, str, float, float]] = []
            for bucket_key, kind in (("slot_pillars", "pillar"), ("slot_vibes", "vibe")):
                raw_slots = state.get(bucket_key, {})
                for slot_name, sub in raw_slots.items():
                    for k, v in sub.items():
                        slot_rows.append((kind, str(slot_name), str(k), float(v["score"]), float(v["ts"])))
            if slot_rows:
                conn.executemany(
                    "INSERT INTO slot_scores (kind, slot, norm_key, score, ts) VALUES (?, ?, ?, ?, ?)",
                    slot_rows,
                )

            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _read_state_from_db(self, conn: sqlite3.Connection) -> dict[str, Any]:
        state = self._empty_state()

        for key, value_int in conn.execute("SELECT key, value_int FROM metadata"):
            if key in METADATA_KEYS:
                min_val = 1 if key == "version" else 0
                state[key] = max(min_val, int(value_int))

        for kind, max_len in (
            ("played", MAX_PLAYED),
            ("skipped", MAX_SKIPPED),
            ("completed", MAX_COMPLETED),
        ):
            rows = conn.execute(
                "SELECT track_id, title, artist, ts FROM track_events WHERE kind = ? ORDER BY ts ASC, id ASC",
                (kind,),
            ).fetchall()
            state[kind] = [
                {"id": str(tid), "title": str(title), "artist": str(artist), "ts": float(ts)}
                for tid, title, artist, ts in rows[-max_len:]
            ]

        rej_rows = conn.execute(
            "SELECT vibe, pillar, slot, ts FROM rejected_vibes ORDER BY ts ASC, id ASC"
        ).fetchall()
        state["rejected_vibes"] = [
            {"vibe": str(vibe), "pillar": str(pillar), "slot": str(slot), "ts": float(ts)}
            for vibe, pillar, slot, ts in rej_rows[-MAX_REJECTED_VIBES:]
        ]

        rv_rows = conn.execute(
            "SELECT vibe, tag, pillar, slot, ts FROM recent_vibes ORDER BY ts ASC, id ASC"
        ).fetchall()
        state["recent_vibes"] = [
            {
                "vibe": str(vibe),
                "tag": str(tag),
                "pillar": str(pillar),
                "slot": str(slot),
                "ts": float(ts),
            }
            for vibe, tag, pillar, slot, ts in rv_rows[-MAX_RECENT_VIBES:]
        ]

        rp_rows = conn.execute("SELECT pillar FROM recent_pillars ORDER BY id ASC").fetchall()
        state["recent_pillars"] = [str(p) for (p,) in rp_rows[-MAX_RECENT_PILLARS:]]

        for norm_key, name, score, ts in conn.execute(
            "SELECT norm_key, name, score, ts FROM artist_scores"
        ):
            state["artist_scores"][str(norm_key)] = {
                "name": str(name),
                "score": float(score),
                "ts": float(ts),
            }

        for norm_key, label, score, ts in conn.execute(
            "SELECT norm_key, label, score, ts FROM vibe_scores"
        ):
            state["vibe_scores"][str(norm_key)] = {
                "label": str(label),
                "score": float(score),
                "ts": float(ts),
            }

        for kind, slot, norm_key, score, ts in conn.execute(
            "SELECT kind, slot, norm_key, score, ts FROM slot_scores"
        ):
            bucket_key = "slot_pillars" if kind == "pillar" else "slot_vibes"
            state[bucket_key].setdefault(str(slot), {})[str(norm_key)] = {
                "score": float(score),
                "ts": float(ts),
            }

        return state

    def _init_and_load(self) -> None:
        # Comprobar existencia ANTES de sqlite3.connect(), que crea el archivo vacío.
        db_existed = self.db_path.is_file() and self.db_path.stat().st_size > 0
        with self._io_lock:
            try:
                conn = self._open_connection()
                self._conn = conn
            except (sqlite3.Error, OSError) as exc:
                logger.warning("No se pudo abrir %s (%s); iniciando memoria en RAM.", self.db_path, exc)
                return

            if db_existed:
                try:
                    loaded = self._read_state_from_db(conn)
                    with self._lock:
                        self._data = loaded
                except sqlite3.Error as exc:
                    logger.warning("No se pudo leer %s (%s); iniciando memoria limpia.", self.db_path, exc)
                return

            # Migración única JSON -> SQLite dejando el JSON original intacto como respaldo.
            if not self._legacy_json_path.is_file():
                return
            try:
                raw = json.loads(self._legacy_json_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    logger.warning(
                        "JSON legado inválido en %s (raíz no es objeto); iniciando memoria limpia.",
                        self._legacy_json_path,
                    )
                    return
                sanitized, dropped = self._sanitize_loaded_state(raw)
                if dropped > 0:
                    logger.warning(
                        "Descartadas %d entradas malformadas al migrar %s.",
                        dropped,
                        self._legacy_json_path,
                    )
                self._write_state_tx(conn, sanitized)
                with self._lock:
                    self._data = sanitized
            except Exception as exc:
                logger.warning(
                    "No se pudo migrar %s a %s (%s); iniciando memoria limpia.",
                    self._legacy_json_path,
                    self.db_path,
                    exc,
                )

    def save(self) -> None:
        """Persiste el estado en SQLite de forma transaccional sin retener `_lock` durante la E/S."""
        with self._io_lock:
            if self._closed or self._conn is None:
                return
            with self._lock:
                snapshot = copy.deepcopy(self._data)
            try:
                self._write_state_tx(self._conn, snapshot)
            except (sqlite3.Error, OSError) as exc:
                logger.warning("No se pudo guardar %s: %s", self.db_path, exc)

    def export_json(self, target_path: Path | str) -> Path:
        """Exporta el estado completo a un JSON versionado (v1) de forma atómica."""
        target = Path(target_path)
        with self._lock:
            snapshot = copy.deepcopy(self._data)
        snapshot["version"] = 1
        payload = json.dumps(snapshot, ensure_ascii=False, indent=2)
        atomic_write_text(target, payload)
        return target

    def import_json(self, source_path: Path | str) -> int:
        """Importa y valida un JSON versionado en una sola transacción sin borrar datos ante errores.

        Devuelve la cantidad de entradas malformadas descartadas durante la sanitización.
        """
        src = Path(source_path)
        raw = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("El archivo JSON de memoria debe contener un objeto en la raíz.")
        sanitized, dropped = self._sanitize_loaded_state(raw)
        if dropped > 0:
            logger.warning("Descartadas %d entradas malformadas al importar %s.", dropped, src)
        with self._io_lock:
            if self._closed or self._conn is None:
                logger.warning("Ignorando import_json en DJMemory cerrado (%s).", self.db_path)
                return dropped
            self._write_state_tx(self._conn, sanitized)
            with self._lock:
                self._data = sanitized
        return dropped

    # ------------------------------------------------------------------
    # Progresión RPG (XP y Nivel)
    # ------------------------------------------------------------------

    @property
    def xp(self) -> int:
        with self._lock:
            return int(self._data["xp"])

    @property
    def level(self) -> int:
        return 1 + math.floor(math.sqrt(max(0, self.xp) / 45.0))

    def level_progress(self) -> tuple[int, int, float]:
        """Devuelve `(nivel, xp_total, progreso_0_a_1_en_nivel_actual)`."""
        xp_val = self.xp
        lvl = 1 + math.floor(math.sqrt(max(0, xp_val) / 45.0))
        cur_floor = 45 * ((lvl - 1) ** 2)
        next_floor = 45 * (lvl ** 2)
        span = max(1, next_floor - cur_floor)
        ratio = min(1.0, max(0.0, (xp_val - cur_floor) / span))
        return lvl, xp_val, ratio

    def _add_xp(self, amount: int) -> None:
        self._data["xp"] = max(0, int(self._data["xp"]) + int(amount))

    # ------------------------------------------------------------------
    # Puntajes con decaimiento exponencial (vida media 45 días)
    # ------------------------------------------------------------------

    def _update_decayed_bucket(
        self,
        bucket: dict[str, dict[str, Any]],
        raw_key: str,
        delta: float,
        *,
        label_field: str,
        max_items: int,
        now_ts: float,
    ) -> None:
        norm = normalize_key(raw_key)
        if not norm:
            return
        entry = bucket.get(norm)
        if entry is not None:
            current = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
            new_score = max(-15.0, min(30.0, current + delta))
            entry["score"] = round(new_score, 3)
            entry["ts"] = now_ts
            entry[label_field] = raw_key.strip()
        else:
            bucket[norm] = {
                label_field: raw_key.strip(),
                "score": round(max(-15.0, min(30.0, delta)), 3),
                "ts": now_ts,
            }

        if len(bucket) > max_items:
            # Podar las entradas de menor relevancia absoluta tras decaimiento
            scored = sorted(
                bucket.items(),
                key=lambda kv: abs(_decay_value(float(kv[1].get("score", 0.0)), float(kv[1].get("ts", now_ts)), now_ts)),
                reverse=True,
            )
            bucket.clear()
            bucket.update(scored[:max_items])

    def _update_slot_score(
        self,
        slot_map: dict[str, dict[str, dict[str, float]]],
        slot: str,
        key: str,
        delta: float,
        now_ts: float,
        max_per_slot: int = 80,
    ) -> None:
        norm = normalize_key(key)
        if not norm:
            return
        sub = slot_map.setdefault(slot, {})
        entry = sub.get(norm)
        if entry is not None:
            cur = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
            sub[norm] = {"score": round(max(-10.0, min(20.0, cur + delta)), 3), "ts": now_ts}
        else:
            sub[norm] = {"score": round(max(-10.0, min(20.0, delta)), 3), "ts": now_ts}

        if len(sub) > max_per_slot:
            ordered = sorted(
                sub.items(),
                key=lambda kv: abs(_decay_value(float(kv[1].get("score", 0.0)), float(kv[1].get("ts", now_ts)), now_ts)),
                reverse=True,
            )
            slot_map[slot] = dict(ordered[:max_per_slot])

    # ------------------------------------------------------------------
    # Señales de feedback (implícitas y explícitas)
    # ------------------------------------------------------------------

    def record_set_started(
        self,
        *,
        vibe_title: str,
        vibe_tag: str,
        pillar: str,
        time_slot: Optional[str] = None,
    ) -> None:
        """Inicio de set: +10 XP y registro en historial rodante de vibras/pilares."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        with self._lock:
            self._add_xp(10)
            self._data["sets_started"] = int(self._data["sets_started"]) + 1
            self._data["recent_vibes"].append(
                {"vibe": vibe_title, "tag": vibe_tag, "pillar": pillar, "slot": slot, "ts": now_ts}
            )
            self._data["recent_vibes"] = self._data["recent_vibes"][-MAX_RECENT_VIBES:]
            self._data["recent_pillars"].append(pillar)
            self._data["recent_pillars"] = self._data["recent_pillars"][-MAX_RECENT_PILLARS:]
        self.save()

    def record_track_played(self, track_id: int | str, title: str, artist: str) -> None:
        """Registra que un tema comenzó a sonar (cooldown de 7 días)."""
        now_ts = time.time()
        p_artist = primary_artist_name(artist)
        with self._lock:
            self._data["played"].append(
                {"id": str(track_id), "title": title, "artist": p_artist, "ts": now_ts}
            )
            self._data["played"] = self._data["played"][-MAX_PLAYED:]
        self.save()

    def record_track_completed(
        self,
        track_id: int | str,
        title: str,
        artist: str,
        *,
        vibe_tag: str = "",
        pillar: str = "",
        time_slot: Optional[str] = None,
    ) -> None:
        """Tema escuchado ≥72%: +15 XP, +1.6 artista, +0.9 vibe/franja."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        p_artist = primary_artist_name(artist)
        with self._lock:
            self._add_xp(15)
            self._data["completed_count"] = int(self._data["completed_count"]) + 1
            self._data["completed"].append(
                {"id": str(track_id), "title": title, "artist": p_artist, "ts": now_ts}
            )
            self._data["completed"] = self._data["completed"][-MAX_COMPLETED:]
            self._update_decayed_bucket(
                self._data["artist_scores"], p_artist, +1.6, label_field="name", max_items=MAX_ARTIST_SCORES, now_ts=now_ts
            )
            if vibe_tag:
                self._update_decayed_bucket(
                    self._data["vibe_scores"], vibe_tag, +0.9, label_field="label", max_items=MAX_VIBE_SCORES, now_ts=now_ts
                )
                self._update_slot_score(self._data["slot_vibes"], slot, vibe_tag, +0.9, now_ts)
            if pillar:
                self._update_slot_score(self._data["slot_pillars"], slot, pillar, +0.9, now_ts)
        self.save()

    def record_early_skip(
        self,
        track_id: int | str,
        title: str,
        artist: str,
        *,
        vibe_tag: str = "",
        pillar: str = "",
        time_slot: Optional[str] = None,
    ) -> None:
        """Skip temprano (<26 s): +4 XP, -1.8 artista, -0.7 vibe/franja, cooldown 14 días."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        p_artist = primary_artist_name(artist)
        with self._lock:
            self._add_xp(4)
            self._data["skipped"].append(
                {"id": str(track_id), "title": title, "artist": p_artist, "ts": now_ts}
            )
            self._data["skipped"] = self._data["skipped"][-MAX_SKIPPED:]
            self._update_decayed_bucket(
                self._data["artist_scores"], p_artist, -1.8, label_field="name", max_items=MAX_ARTIST_SCORES, now_ts=now_ts
            )
            if vibe_tag:
                self._update_decayed_bucket(
                    self._data["vibe_scores"], vibe_tag, -0.7, label_field="label", max_items=MAX_VIBE_SCORES, now_ts=now_ts
                )
                self._update_slot_score(self._data["slot_vibes"], slot, vibe_tag, -0.7, now_ts)
            if pillar:
                self._update_slot_score(self._data["slot_pillars"], slot, pillar, -0.7, now_ts)
        self.save()

    def record_like(
        self,
        track_id: int | str,
        title: str,
        artist: str,
        *,
        vibe_tag: str = "",
        pillar: str = "",
        time_slot: Optional[str] = None,
    ) -> None:
        """Like explícito (♥ +XP): +30 XP, +3.2 artista, +2.4 vibe/franja."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        p_artist = primary_artist_name(artist)
        with self._lock:
            self._add_xp(30)
            self._data["likes_count"] = int(self._data["likes_count"]) + 1
            self._update_decayed_bucket(
                self._data["artist_scores"], p_artist, +3.2, label_field="name", max_items=MAX_ARTIST_SCORES, now_ts=now_ts
            )
            if vibe_tag:
                self._update_decayed_bucket(
                    self._data["vibe_scores"], vibe_tag, +2.4, label_field="label", max_items=MAX_VIBE_SCORES, now_ts=now_ts
                )
                self._update_slot_score(self._data["slot_vibes"], slot, vibe_tag, +2.4, now_ts)
            if pillar:
                self._update_slot_score(self._data["slot_pillars"], slot, pillar, +2.4, now_ts)
        self.save()

    def record_dislike(
        self,
        track_id: int | str,
        title: str,
        artist: str,
        *,
        vibe_tag: str = "",
        pillar: str = "",
        time_slot: Optional[str] = None,
    ) -> None:
        """Dislike / NOPE explícito: +10 XP, -3.0 artista, -2.0 vibe/franja, cooldown 14 días."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        p_artist = primary_artist_name(artist)
        with self._lock:
            self._add_xp(10)
            self._data["dislikes_count"] = int(self._data["dislikes_count"]) + 1
            self._data["skipped"].append(
                {"id": str(track_id), "title": title, "artist": p_artist, "ts": now_ts}
            )
            self._data["skipped"] = self._data["skipped"][-MAX_SKIPPED:]
            self._update_decayed_bucket(
                self._data["artist_scores"], p_artist, -3.0, label_field="name", max_items=MAX_ARTIST_SCORES, now_ts=now_ts
            )
            if vibe_tag:
                self._update_decayed_bucket(
                    self._data["vibe_scores"], vibe_tag, -2.0, label_field="label", max_items=MAX_VIBE_SCORES, now_ts=now_ts
                )
                self._update_slot_score(self._data["slot_vibes"], slot, vibe_tag, -2.0, now_ts)
            if pillar:
                self._update_slot_score(self._data["slot_pillars"], slot, pillar, -2.0, now_ts)
        self.save()

    def record_rejected_vibe(
        self,
        vibe_tag: str,
        pillar: str,
        *,
        time_slot: Optional[str] = None,
    ) -> None:
        """Vibe rechazada (cambiar vibe antes de 75 s del inicio del set): +5 XP, -2.2 vibe/franja."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        with self._lock:
            self._add_xp(5)
            self._data["rejected_vibes"].append(
                {"vibe": vibe_tag, "pillar": pillar, "slot": slot, "ts": now_ts}
            )
            self._data["rejected_vibes"] = self._data["rejected_vibes"][-MAX_REJECTED_VIBES:]
            if vibe_tag:
                self._update_decayed_bucket(
                    self._data["vibe_scores"], vibe_tag, -2.2, label_field="label", max_items=MAX_VIBE_SCORES, now_ts=now_ts
                )
                self._update_slot_score(self._data["slot_vibes"], slot, vibe_tag, -2.2, now_ts)
            if pillar:
                self._update_slot_score(self._data["slot_pillars"], slot, pillar, -2.2, now_ts)
        self.save()

    # ------------------------------------------------------------------
    # Consultas de cooldowns, bloqueos, afinidades y estadísticas
    # ------------------------------------------------------------------

    def get_excluded_track_ids(self, extra_ids: Iterable[int | str] = ()) -> set[str]:
        """IDs bloqueados: reproducidos en últimos 21 días, saltados en últimos 45 días o extra."""
        now_ts = time.time()
        excluded: set[str] = {str(x) for x in extra_ids if x is not None and str(x).strip()}
        with self._lock:
            for item in self._data["played"]:
                if now_ts - float(item.get("ts", 0.0)) <= PLAYED_COOLDOWN_SECONDS:
                    excluded.add(str(item.get("id", "")))
            for item in self._data["skipped"]:
                if now_ts - float(item.get("ts", 0.0)) <= SKIPPED_COOLDOWN_SECONDS:
                    excluded.add(str(item.get("id", "")))
        excluded.discard("")
        return excluded

    def get_excluded_track_keys(
        self,
        extra_tracks: Iterable[tuple[str, str]] = (),
    ) -> set[str]:
        """Claves canónicas `(artista, título base)` bloqueadas por cooldown o bloque actual."""
        now_ts = time.time()
        excluded: set[str] = set()
        with self._lock:
            for item in self._data["played"]:
                if now_ts - float(item.get("ts", 0.0)) <= PLAYED_COOLDOWN_SECONDS:
                    key = canonical_track_key(str(item.get("artist", "")), str(item.get("title", "")))
                    if key:
                        excluded.add(key)
            for item in self._data["skipped"]:
                if now_ts - float(item.get("ts", 0.0)) <= SKIPPED_COOLDOWN_SECONDS:
                    key = canonical_track_key(str(item.get("artist", "")), str(item.get("title", "")))
                    if key:
                        excluded.add(key)
        for art, tit in extra_tracks:
            key = canonical_track_key(str(art), str(tit))
            if key:
                excluded.add(key)
        excluded.discard("")
        return excluded

    def get_recent_artists(self, extra_block_artists: Iterable[str] = ()) -> set[str]:
        """Artistas bloqueados: últimas 50 canciones / últimas 48 h + artistas del bloque actual."""
        now_ts = time.time()
        cutoff = now_ts - RECENT_ARTIST_HOURS * 3600
        blocked: set[str] = set()
        with self._lock:
            played = self._data["played"]
            for item in played[-RECENT_ARTIST_TRACK_WINDOW:]:
                blocked.add(normalize_key(primary_artist_name(item.get("artist", ""))))
            for item in played:
                if float(item.get("ts", 0.0)) >= cutoff:
                    blocked.add(normalize_key(primary_artist_name(item.get("artist", ""))))
        for art in extra_block_artists:
            blocked.add(normalize_key(primary_artist_name(art)))
        blocked.discard("")
        return blocked

    def get_recent_artists_ordered(
        self,
        extra_block_artists: Iterable[str] = (),
        *,
        limit: Optional[int] = None,
    ) -> list[str]:
        """Devuelve artistas en cooldown ordenados del más reciente al más antiguo (sin repetir)."""
        now_ts = time.time()
        cutoff = now_ts - RECENT_ARTIST_HOURS * 3600
        seen: set[str] = set()
        ordered: list[str] = []

        def _push(raw_art: str) -> None:
            if not (raw_art or "").strip():
                return
            p_art = primary_artist_name(raw_art)
            norm = normalize_key(p_art)
            if not norm or norm in seen:
                return
            seen.add(norm)
            ordered.append(p_art)

        for art in extra_block_artists:
            _push(str(art))
            if limit is not None and len(ordered) >= limit:
                return ordered

        with self._lock:
            played = self._data["played"]
            min_window_idx = max(0, len(played) - RECENT_ARTIST_TRACK_WINDOW)
            for idx in range(len(played) - 1, -1, -1):
                item = played[idx]
                in_window = idx >= min_window_idx
                in_hours = float(item.get("ts", 0.0)) >= cutoff
                if not in_window and not in_hours:
                    continue
                _push(str(item.get("artist", "")))
                if limit is not None and len(ordered) >= limit:
                    break
        return ordered

    def sample_affinity_artists(
        self,
        *,
        limit: int = 8,
        pool_size: int = 28,
        excluded_artists: Iterable[str] = (),
    ) -> list[str]:
        """Muestreo aleatorio ponderado de artistas afines excluyendo los que están en cooldown."""
        if limit <= 0:
            return []
        excluded_norm = {
            normalize_key(primary_artist_name(str(a)))
            for a in excluded_artists
            if str(a).strip()
        }
        top_pool = self.get_top_affinity_artists(limit=pool_size)
        candidates = [
            (name, score)
            for name, score in top_pool
            if normalize_key(primary_artist_name(name)) not in excluded_norm
        ]
        if len(candidates) <= limit:
            return [name for name, _ in candidates]

        remaining = list(candidates)
        picked: list[str] = []
        while remaining and len(picked) < limit:
            weights = [max(0.2, math.sqrt(max(0.05, sc))) for _, sc in remaining]
            chosen = random.choices(remaining, weights=weights, k=1)[0]
            picked.append(chosen[0])
            remaining.remove(chosen)
        return picked

    def get_recent_pillars(self, count: int = 3) -> list[str]:
        with self._lock:
            return list(self._data["recent_pillars"][-count:])

    def get_recent_vibes(self, count: int = 6) -> list[str]:
        with self._lock:
            return [str(v.get("vibe", "")) for v in self._data["recent_vibes"][-count:] if v.get("vibe")]

    def get_rejected_vibes(self, count: int = 8) -> list[str]:
        with self._lock:
            return [str(v.get("vibe", "")) for v in self._data["rejected_vibes"][-count:] if v.get("vibe")]

    def get_recent_played_labels(
        self,
        count: int = 40,
        *,
        extra_labels: Iterable[str] = (),
    ) -> list[str]:
        """Devuelve etiquetas recientes únicas (más nuevas primero) para no repetir en prompt."""
        seen_keys: set[str] = set()
        labels: list[str] = []

        def _push_label(raw_artist: str, raw_title: str, formatted: str) -> None:
            ckey = canonical_track_key(raw_artist, raw_title) or normalize_key(formatted)
            if not ckey or ckey in seen_keys:
                return
            seen_keys.add(ckey)
            labels.append(formatted)

        for raw in extra_labels:
            txt = str(raw or "").strip()
            if not txt:
                continue
            if " - " in txt:
                art, tit = txt.split(" - ", 1)
                _push_label(art, tit, txt)
            else:
                _push_label("", "", txt)
            if len(labels) >= count:
                return labels

        with self._lock:
            for item in reversed(self._data["played"]):
                art = str(item.get("artist", "")).strip()
                tit = str(item.get("title", "")).strip()
                if not art or not tit:
                    continue
                _push_label(art, tit, f"{art} - {tit}")
                if len(labels) >= count:
                    break
        return labels

    def get_recent_skipped_labels(self, count: int = 15) -> list[str]:
        """Devuelve temas saltados/rechazados dentro del cooldown (más recientes primero)."""
        now_ts = time.time()
        seen_keys: set[str] = set()
        labels: list[str] = []
        with self._lock:
            for item in reversed(self._data["skipped"]):
                if now_ts - float(item.get("ts", 0.0)) > SKIPPED_COOLDOWN_SECONDS:
                    continue
                art = str(item.get("artist", "")).strip()
                tit = str(item.get("title", "")).strip()
                if not art or not tit:
                    continue
                ckey = canonical_track_key(art, tit) or normalize_key(f"{art} - {tit}")
                if ckey in seen_keys:
                    continue
                seen_keys.add(ckey)
                labels.append(f"{art} - {tit}")
                if len(labels) >= count:
                    break
        return labels

    def get_slot_pillar_weight(self, pillar: str, time_slot: Optional[str] = None) -> float:
        """Devuelve un peso multiplicador acotado (clamp [0.55, 1.75]) por franja horaria."""
        now_ts = time.time()
        slot = time_slot or get_current_time_slot()
        with self._lock:
            entry = self._data["slot_pillars"].get(slot, {}).get(normalize_key(pillar))
            if not entry:
                return 1.0
            decayed = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
        # Clamp estricto para nunca matar la exploración ni sobre-concentrar un pilar
        return max(0.55, min(1.75, 1.0 + decayed * 0.12))

    def get_top_affinity_artists(self, limit: int = 12) -> list[tuple[str, float]]:
        """Devuelve artistas con puntaje positivo tras decaimiento temporal."""
        now_ts = time.time()
        result: list[tuple[str, float]] = []
        with self._lock:
            for entry in self._data["artist_scores"].values():
                val = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
                if val > 0.25:
                    result.append((str(entry.get("name", "")), round(val, 2)))
        result.sort(key=lambda kv: kv[1], reverse=True)
        return result[:limit]

    def get_disliked_artists(self, limit: int = 12) -> list[str]:
        now_ts = time.time()
        result: list[tuple[str, float]] = []
        with self._lock:
            for entry in self._data["artist_scores"].values():
                val = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
                if val < -1.0:
                    result.append((str(entry.get("name", "")), val))
        result.sort(key=lambda kv: kv[1])
        return [name for name, _ in result[:limit]]

    def get_top_vibes(self, limit: int = 6) -> list[str]:
        now_ts = time.time()
        result: list[tuple[str, float]] = []
        with self._lock:
            for entry in self._data["vibe_scores"].values():
                val = _decay_value(float(entry.get("score", 0.0)), float(entry.get("ts", now_ts)), now_ts)
                if val > 0.25:
                    result.append((str(entry.get("label", "")), val))
        result.sort(key=lambda kv: kv[1], reverse=True)
        return [lbl for lbl, _ in result[:limit]]

    def get_stats(self) -> dict[str, Any]:
        """Resumen de estadísticas para el HUD y el panel CFG."""
        lvl, xp_val, progress = self.level_progress()
        affinities = self.get_top_affinity_artists(limit=MAX_ARTIST_SCORES)
        excluded_count = len(self.get_excluded_track_ids())
        with self._lock:
            return {
                "level": lvl,
                "xp": xp_val,
                "level_progress": progress,
                "sets_started": int(self._data["sets_started"]),
                "completed_count": int(self._data["completed_count"]),
                "likes_count": int(self._data["likes_count"]),
                "dislikes_count": int(self._data["dislikes_count"]),
                "affinity_count": len(affinities),
                "played_history_count": len(self._data["played"]),
                "excluded_tracks_count": excluded_count,
                "top_artists": affinities[:8],
                "top_vibes": self.get_top_vibes(limit=5),
                "time_slot": get_current_time_slot(),
            }

    # ------------------------------------------------------------------
    # Inspector de cooldowns y resumen por franja horaria (SQLite WAL)
    # ------------------------------------------------------------------

    def get_active_cooldowns(self, now_ts: Optional[float] = None) -> dict[str, list[dict[str, Any]]]:
        """Devuelve pistas bloqueadas (21d played / 45d skipped) y artistas recientes (48h / 50 pistas)."""
        now = time.time() if now_ts is None else float(now_ts)
        played_cutoff = now - PLAYED_COOLDOWN_SECONDS
        skipped_cutoff = now - SKIPPED_COOLDOWN_SECONDS
        artist_cutoff = now - RECENT_ARTIST_HOURS * 3600

        with self._io_lock:
            if self._closed or self._conn is None:
                return {"tracks": [], "artists": []}
            track_rows = self._conn.execute(
                """
                SELECT kind, track_id, title, artist, MAX(ts) AS last_ts
                FROM track_events
                WHERE (kind = 'played' AND ts >= ?)
                   OR (kind = 'skipped' AND ts >= ?)
                GROUP BY kind, track_id
                ORDER BY last_ts DESC
                """,
                (played_cutoff, skipped_cutoff),
            ).fetchall()
            recent_window_rows = self._conn.execute(
                """
                SELECT artist, ts
                FROM track_events
                WHERE kind = 'played'
                ORDER BY id DESC
                LIMIT ?
                """,
                (RECENT_ARTIST_TRACK_WINDOW,),
            ).fetchall()
            recent_hours_rows = self._conn.execute(
                """
                SELECT artist, MAX(ts) AS last_ts
                FROM track_events
                WHERE kind = 'played' AND ts >= ?
                GROUP BY artist
                ORDER BY last_ts DESC
                """,
                (artist_cutoff,),
            ).fetchall()

        tracks_by_id: dict[str, dict[str, Any]] = {}
        for kind, tid, title, artist, last_ts in track_rows:
            tid_str = str(tid or "").strip()
            if not tid_str:
                continue
            ts_val = float(last_ts or 0.0)
            window = SKIPPED_COOLDOWN_SECONDS if kind == "skipped" else PLAYED_COOLDOWN_SECONDS
            rem = max(0, int(window - (now - ts_val)))
            existing = tracks_by_id.get(tid_str)
            if existing is None or rem > existing["remaining_seconds"]:
                tracks_by_id[tid_str] = {
                    "track_id": tid_str,
                    "title": str(title or ""),
                    "artist": str(artist or ""),
                    "reason": str(kind),
                    "remaining_seconds": rem,
                    "ts": ts_val,
                }
        tracks_out = sorted(tracks_by_id.values(), key=lambda x: x["ts"], reverse=True)

        artists_by_key: dict[str, dict[str, Any]] = {}
        for raw_artist, last_ts in recent_hours_rows:
            p_art = primary_artist_name(str(raw_artist or ""))
            norm = normalize_key(p_art)
            if not norm:
                continue
            ts_val = float(last_ts or 0.0)
            rem = max(0, int(RECENT_ARTIST_HOURS * 3600 - (now - ts_val)))
            prev = artists_by_key.get(norm)
            if prev is None or ts_val > prev["ts"]:
                artists_by_key[norm] = {
                    "artist": p_art,
                    "reason": "recent_48h",
                    "remaining_seconds": rem,
                    "ts": ts_val,
                }
        for raw_artist, ts_raw in recent_window_rows:
            p_art = primary_artist_name(str(raw_artist or ""))
            norm = normalize_key(p_art)
            if not norm or norm in artists_by_key:
                continue
            artists_by_key[norm] = {
                "artist": p_art,
                "reason": "recent_50_window",
                "remaining_seconds": 0,
                "ts": float(ts_raw or 0.0),
            }
        artists_out = sorted(artists_by_key.values(), key=lambda x: x["ts"], reverse=True)
        return {"tracks": tracks_out, "artists": artists_out}

    def unblock_track(self, track_id: int | str) -> int:
        """Elimina filas de cooldown (`played`, `skipped`) para `track_id` preservando `completed`."""
        tid = str(track_id or "").strip()
        if not tid:
            return 0
        with self._io_lock:
            if self._closed or self._conn is None:
                return 0
            try:
                self._conn.execute("BEGIN")
                cur = self._conn.execute(
                    "DELETE FROM track_events WHERE track_id = ? AND kind IN ('played', 'skipped')",
                    (tid,),
                )
                deleted = int(cur.rowcount or 0)
                self._conn.commit()
            except sqlite3.Error as exc:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                logger.warning("Error desbloqueando pista %s: %s", tid, exc)
                return 0
            with self._lock:
                self._data["played"] = [x for x in self._data["played"] if str(x.get("id", "")) != tid]
                self._data["skipped"] = [x for x in self._data["skipped"] if str(x.get("id", "")) != tid]
        return deleted

    def unblock_artist(self, artist_name: str) -> int:
        """Elimina filas de cooldown (`played`, `skipped`) para `artist_name` preservando `completed`."""
        norm_target = normalize_key(primary_artist_name(artist_name or ""))
        if not norm_target:
            return 0
        with self._io_lock:
            if self._closed or self._conn is None:
                return 0
            try:
                rows = self._conn.execute(
                    "SELECT id, artist FROM track_events WHERE kind IN ('played', 'skipped')"
                ).fetchall()
                row_ids = [
                    int(rid)
                    for rid, raw_art in rows
                    if normalize_key(primary_artist_name(str(raw_art or ""))) == norm_target
                ]
                deleted = 0
                if row_ids:
                    self._conn.execute("BEGIN")
                    for idx in range(0, len(row_ids), 500):
                        chunk = row_ids[idx : idx + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        cur = self._conn.execute(
                            f"DELETE FROM track_events WHERE id IN ({placeholders}) AND kind IN ('played', 'skipped')",
                            chunk,
                        )
                        deleted += int(cur.rowcount or 0)
                    self._conn.commit()
            except sqlite3.Error as exc:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                logger.warning("Error desbloqueando artista %s: %s", artist_name, exc)
                return 0
            with self._lock:
                self._data["played"] = [
                    x
                    for x in self._data["played"]
                    if normalize_key(primary_artist_name(str(x.get("artist", "")))) != norm_target
                ]
                self._data["skipped"] = [
                    x
                    for x in self._data["skipped"]
                    if normalize_key(primary_artist_name(str(x.get("artist", "")))) != norm_target
                ]
        return deleted

    def get_slot_summary(
        self,
        slot: Optional[str] = None,
        *,
        limit: int = 8,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Devuelve top artistas, vibras y pilares por franja horaria desde SQLite."""
        req_slot = (slot or get_current_time_slot()).strip().lower()
        eff_slot = req_slot if req_slot in TIME_SLOTS else get_current_time_slot()
        now = time.time() if now_ts is None else float(now_ts)
        lim = max(1, int(limit))

        with self._io_lock:
            if self._closed or self._conn is None:
                return {"slot": eff_slot, "top_artists": [], "top_vibes": [], "top_pillars": []}
            artist_rows = self._conn.execute("SELECT name, score, ts FROM artist_scores").fetchall()
            slot_rows = self._conn.execute(
                "SELECT kind, norm_key, score, ts FROM slot_scores WHERE slot = ?",
                (eff_slot,),
            ).fetchall()
            vibe_rows = self._conn.execute("SELECT norm_key, label, score, ts FROM vibe_scores").fetchall()

        top_artists: list[tuple[str, float]] = []
        for name, score, ts in artist_rows:
            val = _decay_value(float(score), float(ts), now)
            if val > 0.25:
                top_artists.append((str(name), round(val, 2)))
        top_artists.sort(key=lambda kv: kv[1], reverse=True)

        vibe_labels = {str(nk): str(lbl) for nk, lbl, _, _ in vibe_rows}
        top_vibes: list[tuple[str, float]] = []
        top_pillars: list[tuple[str, float]] = []
        for kind, nk, score, ts in slot_rows:
            val = _decay_value(float(score), float(ts), now)
            if val <= 0.15:
                continue
            key_str = str(nk)
            if kind == "vibe":
                top_vibes.append((vibe_labels.get(key_str, key_str), round(val, 2)))
            elif kind == "pillar":
                top_pillars.append((key_str, round(val, 2)))
        top_vibes.sort(key=lambda kv: kv[1], reverse=True)
        top_pillars.sort(key=lambda kv: kv[1], reverse=True)

        return {
            "slot": eff_slot,
            "top_artists": top_artists[:lim],
            "top_vibes": top_vibes[:lim],
            "top_pillars": top_pillars[:lim],
        }
