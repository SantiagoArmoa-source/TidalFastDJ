"""Motor de conexión y streaming para TIDAL (TidalFast DJ).

Responsabilidades:
- Autenticación OAuth Device Flow con persistencia en `session.json`.
- Configuración de calidad `HI_RES_LOSSLESS` con fallback automático a `LOSSLESS`.
- Búsqueda de canciones, extracción de metadatos y resolución de streams
  (URLs directas BTS y manifiestos MPEG-DASH para Hi-Res FLAC).
"""

from __future__ import annotations

import base64
import difflib
import json
import logging
import random
import re
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from config import BASE_DIR, LazyModule, atomic_write_text, save_env_setting, settings
from dj_memory import (
    canonical_track_key,
    canonical_track_title,
    normalize_key,
    primary_artist_name,
)
from i18n import localize_home_title, tr as i18n_tr

tidalapi = LazyModule("tidalapi")
Quality = LazyModule("tidalapi", "Quality")

logger = logging.getLogger(__name__)

DEFAULT_TRACK_CACHE_FILE: Path = BASE_DIR / "track_cache.json"
DEFAULT_MEMORY_FILE: Path = BASE_DIR / "dj_memory.db"
MAX_TRACK_CACHE_ENTRIES: int = 2000
NAV_CACHE_TTL_SECONDS: float = 180.0
HOME_CACHE_TTL_SECONDS: float = 30 * 60.0
EXPIRY_REFRESH_MARGIN_SECONDS: float = 120.0

_TRASH_KEYWORDS: tuple[str, ...] = (
    "karaoke",
    "tribute",
    "sped up",
    "speed up",
    "slowed",
    "nightcore",
    "reverb",
    "backing track",
    "instrumental cover",
    "8d audio",
    "ringtone",
    "made famous by",
    "in the style of",
    "8-bit",
    "8 bit",
    "lullaby",
    "music box",
    "piano cover",
    "guitar cover",
    "metal cover",
    "metal version",
    "rock version",
    "80s version",
    "synthwave version",
    "acoustic cover",
)

_GENERIC_ARTIST_TOKENS: frozenset[str] = frozenset(
    {"mc", "dj", "the", "los", "las", "el", "la", "official", "band"}
)
_LEADING_ARTICLES: frozenset[str] = frozenset(
    {"the", "a", "an", "el", "la", "los", "las", "o", "os", "as"}
)
_TITLE_STOPWORDS: frozenset[str] = frozenset(
    {"a", "e", "i", "o", "u", "y", "de", "do", "da", "el", "la", "al", "en", "in", "of", "to", "on", "the"}
)
_FEAT_CLAUSE_RE = re.compile(
    r"\(\s*(?:feat\.?|ft\.?|featuring)\b[^)]*\)|\[\s*(?:feat\.?|ft\.?|featuring)\b[^\]]*\]|\s+(?:feat\.?|ft\.?|featuring)\b.+$",
    re.IGNORECASE,
)
_ARTIST_SPLIT_RE = re.compile(
    r"(?:,|&|;|/|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b|\bx\b|\bvs\.?\b)",
    re.IGNORECASE,
)


def _fold_tokens(text: str) -> str:
    """Normaliza Unicode/diacríticos y puntuación a tokens ASCII-friendly en minúsculas."""
    s = (text or "").strip().lower()
    if not s:
        return ""
    s = s.replace("ø", "o").replace("æ", "ae").replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def _strip_feat_clause(text: str) -> str:
    return _FEAT_CLAUSE_RE.sub(" ", text or "").strip()


def _compute_artist_match_score(target_artist: str, candidate_artist: str) -> float:
    t_full = _fold_tokens(_strip_feat_clause(target_artist))
    t_prim = _fold_tokens(primary_artist_name(target_artist))
    if not t_prim:
        return 0.0

    c_full = _fold_tokens(candidate_artist)
    c_prim = _fold_tokens(primary_artist_name(candidate_artist))
    c_parts = [_fold_tokens(p) for p in _ARTIST_SPLIT_RE.split(candidate_artist or "") if _fold_tokens(p)]

    if t_full and (t_full == c_full or t_full == c_prim or t_full in c_parts):
        return 12.0
    if t_prim == c_prim or (len(t_prim) >= 3 and t_prim in c_parts):
        return 11.0

    t_words = t_prim.split()
    c_words = c_full.split()
    t_core = [w for w in t_words if w not in _GENERIC_ARTIST_TOKENS] or t_words
    c_core = [w for w in c_words if w not in _GENERIC_ARTIST_TOKENS] or c_words
    if t_core and t_core == c_core:
        return 9.5
    if len(" ".join(t_core)) >= 4 and set(t_core).issubset(set(c_core)):
        return 8.5

    if len(t_prim) >= 5 and c_prim:
        if difflib.SequenceMatcher(None, t_prim, c_prim).ratio() >= 0.86:
            return 8.0
        if any(difflib.SequenceMatcher(None, t_prim, cp).ratio() >= 0.88 for cp in c_parts):
            return 8.0
    return 0.0


def _compute_title_match_score(target_title: str, candidate_title: str) -> float:
    t_can = _fold_tokens(canonical_track_title(target_title))
    c_can = _fold_tokens(canonical_track_title(candidate_title))
    if not t_can or not c_can:
        return 0.0

    t_raw = _fold_tokens(target_title)
    c_raw = _fold_tokens(candidate_title)
    if t_can == c_can or t_raw == c_raw:
        return 12.0

    def _strip_lead(txt: str) -> str:
        ws = txt.split()
        if len(ws) > 1 and ws[0] in _LEADING_ARTICLES:
            return " ".join(ws[1:])
        return txt

    t_no_art = _strip_lead(t_can)
    c_no_art = _strip_lead(c_can)
    if t_no_art and t_no_art == c_no_art:
        return 11.5

    t_head = _fold_tokens(re.split(r"[\(\[]|\s+[-–—]\s+", target_title or "", maxsplit=1)[0])
    c_head = _fold_tokens(re.split(r"[\(\[]|\s+[-–—]\s+", candidate_title or "", maxsplit=1)[0])
    if t_head and c_head and t_head == c_head:
        return 10.5

    if len(t_can) >= 4 and (
        c_can.startswith(t_can + " ") or (len(c_can) >= 4 and t_can.startswith(c_can + " "))
    ):
        return 8.5

    t_words = t_can.split()
    c_words = c_can.split()
    t_sig = [w for w in t_words if w not in _TITLE_STOPWORDS] or t_words
    c_sig = [w for w in c_words if w not in _TITLE_STOPWORDS] or c_words
    if len(t_sig) >= 2 and set(t_sig).issubset(set(c_sig)):
        return 7.5

    union_len = max(1, len(set(t_sig) | set(c_sig)))
    overlap = len(set(t_sig) & set(c_sig)) / union_len
    seq_ratio = difflib.SequenceMatcher(None, t_can, c_can).ratio()
    if seq_ratio >= 0.80 or overlap >= 0.60:
        return 7.5
    return 0.0


def _is_valid_track_match(
    target_artist: str,
    target_title: str,
    candidate_artist: str,
    candidate_title: str,
) -> bool:
    if _compute_artist_match_score(target_artist, candidate_artist) < 6.0:
        return False
    if _compute_title_match_score(target_title, candidate_title) < 6.5:
        return False
    t_fold = _fold_tokens(target_title)
    c_fold = _fold_tokens(candidate_title)
    for trash in _TRASH_KEYWORDS:
        trash_fold = _fold_tokens(trash)
        if trash_fold and trash_fold in c_fold and trash_fold not in t_fold:
            return False
    return True

# Opciones visibles en UI para calidad de audio estilo TIDAL: (quality_id, short_tag, display_label)
AUDIO_QUALITY_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("HI_RES_LOSSLESS", "MAX", "MAX (Hi-Res FLAC 24-bit/192kHz)"),
    ("LOSSLESS", "CD", "CD (FLAC 16-bit/44.1kHz)"),
    ("HIGH", "ALTA", "ALTA (320 kbps)"),
    ("LOW", "BAJA", "BAJA (96 kbps)"),
)

QUALITY_FALLBACK_ORDER: tuple[str, ...] = ("HI_RES_LOSSLESS", "LOSSLESS", "HIGH", "LOW")

# Mapeo defensivo de nombres de calidad entre versiones de tidalapi (0.7.x / 0.8.x)
_QUALITY_ATTR_ALIASES: dict[str, tuple[str, ...]] = {
    "HI_RES_LOSSLESS": ("hi_res_lossless", "HI_RES_LOSSLESS"),
    "LOSSLESS": ("high_lossless", "lossless", "LOSSLESS"),
    "HIGH": ("low_320k", "high", "HIGH"),
    "LOW": ("low_96k", "low", "LOW"),
}


class TidalEngineError(RuntimeError):
    """Error base para operaciones del motor de TIDAL."""


class TidalAuthError(TidalEngineError):
    """Error de autenticación o sesión inválida en TIDAL."""


class TidalStreamError(TidalEngineError):
    """Error al obtener o decodificar el stream de una pista."""


@dataclass(frozen=True, slots=True)
class TrackMetadata:
    """Metadatos ultraligeros de una pista de TIDAL."""

    track_id: int
    title: str
    artist: str
    album: str
    duration: int  # Duración en segundos
    cover_url: Optional[str]
    audio_quality: Optional[str] = None
    explicit: bool = False
    artist_id: Optional[int] = None
    artists: tuple[tuple[Optional[int], str], ...] = ()

    @property
    def duration_formatted(self) -> str:
        minutes, seconds = divmod(max(0, self.duration), 60)
        return f"{minutes:02d}:{seconds:02d}"


@dataclass(frozen=True, slots=True)
class AlbumSummary:
    """Resumen ultraligero de un álbum de TIDAL para el explorador."""

    album_id: int
    title: str
    artist: str
    num_tracks: int = 0
    year: Optional[int] = None
    audio_quality: Optional[str] = None
    cover_url: Optional[str] = None


@dataclass(frozen=True, slots=True)
class ArtistSummary:
    """Resumen ultraligero de un artista de TIDAL."""

    artist_id: int
    name: str
    cover_url: Optional[str] = None


@dataclass(frozen=True, slots=True)
class PlaylistSummary:
    """Resumen ultraligero de una playlist de TIDAL."""

    playlist_id: str
    title: str
    creator: str = ""
    num_tracks: int = 0
    cover_url: Optional[str] = None


@dataclass(frozen=True, slots=True)
class MixSummary:
    """Resumen ultraligero de un Mix personalizado de TIDAL."""

    mix_id: str
    title: str
    subtitle: str = ""
    cover_url: Optional[str] = None


@dataclass(frozen=True, slots=True)
class HomeSection:
    """Sección visual para la pantalla de Inicio estilo TIDAL."""

    title: str
    kind: str  # "albums" | "tracks" | "mixes" | "playlists"
    items: list[Any]


@dataclass(frozen=True, slots=True)
class SearchCatalogResult:
    """Resultado combinado de exploración (pistas, álbumes, artistas, playlists)."""

    tracks: list[TrackMetadata]
    albums: list[AlbumSummary]
    artists: list[ArtistSummary]
    playlists: list[PlaylistSummary]


@dataclass(frozen=True, slots=True)
class StreamInfo:
    """Información resuelta y lista para reproducir de una pista."""

    url: str
    is_dash: bool
    manifest_xml: Optional[str]
    mime_type: str
    audio_quality: str
    bit_depth: Optional[int]
    sample_rate: Optional[int]
    metadata: TrackMetadata

    @property
    def format_summary(self) -> str:
        parts = [self.audio_quality]
        if self.bit_depth and self.sample_rate:
            khz = self.sample_rate / 1000
            khz_str = f"{khz:.1f}".rstrip("0").rstrip(".")
            parts.append(f"{self.bit_depth}-bit / {khz_str} kHz")
        parts.append("DASH" if self.is_dash else "Direct")
        return " | ".join(parts)


def _resolve_quality(quality_name: str) -> Any:
    """Convierte un nombre de calidad ('HI_RES_LOSSLESS', 'LOSSLESS') al enum Quality."""
    normalized = quality_name.strip().upper()
    # 1. Intentar resolver por valor directo (Quality es str-Enum en tidalapi >= 0.7)
    try:
        return Quality(normalized)
    except (ValueError, TypeError):
        pass

    # 2. Intentar resolver por nombre de atributo conocido
    for attr in _QUALITY_ATTR_ALIASES.get(normalized, (normalized.lower(), normalized)):
        if hasattr(Quality, attr):
            return getattr(Quality, attr)

    raise ValueError(f"Calidad de audio desconocida en tidalapi: {quality_name!r}")


class TidalEngine:
    """Cliente de alto nivel para TIDAL optimizado para bajo consumo de memoria."""

    def __init__(
        self,
        session_file: Optional[Path] = None,
        preferred_quality: Optional[str] = None,
        fallback_quality: Optional[str] = None,
        memory_file: Optional[Path] = None,
        track_cache_file: Optional[Path] = None,
    ) -> None:
        self.session_file: Path = Path(session_file) if session_file else settings.session_file
        self._memory_file: Path = Path(memory_file) if memory_file else DEFAULT_MEMORY_FILE
        self.preferred_quality_name: str = (
            preferred_quality or settings.tidal_preferred_quality
        ).upper()
        self.fallback_quality_name: str = (
            fallback_quality or settings.tidal_fallback_quality
        ).upper()

        self._preferred_quality = _resolve_quality(self.preferred_quality_name)
        self._fallback_quality = _resolve_quality(self.fallback_quality_name)

        tidal_config = tidalapi.Config(quality=self._preferred_quality)
        self.session: tidalapi.Session = tidalapi.Session(config=tidal_config)

        # Caché persistente local de temas resueltos (`titulo|artista_principal`)
        if track_cache_file is not None:
            self._track_cache_path: Path = Path(track_cache_file)
        elif session_file is not None:
            try:
                is_default_sess = Path(session_file).resolve() == settings.session_file.resolve()
            except OSError:
                is_default_sess = Path(session_file) == settings.session_file
            self._track_cache_path = (
                DEFAULT_TRACK_CACHE_FILE if is_default_sess else Path(session_file).parent / "track_cache.json"
            )
        else:
            self._track_cache_path = DEFAULT_TRACK_CACHE_FILE
        self._authenticated: bool = False
        self._auth_lock = threading.RLock()
        self._persisted_tokens: tuple[Optional[str], Optional[str]] = (None, None)
        self._cache_lock = threading.Lock()
        self._cache_io_lock = threading.Lock()
        self._quality_lock = threading.Lock()
        self._nav_cache: dict[str, tuple[float, list[Any]]] = {}
        self._nav_cache_lock = threading.Lock()
        self._track_cache_dirty: bool = False
        self._track_cache: OrderedDict[str, dict[str, Any]] = self._load_track_cache()

    # ------------------------------------------------------------------
    # Autenticación OAuth Device Flow + Persistencia en session.json
    # ------------------------------------------------------------------

    @property
    def is_authenticated(self) -> bool:
        with self._auth_lock:
            return bool(
                self._authenticated
                and self.session.user is not None
                and getattr(self.session.user, "id", None)
                and self.session.session_id
                and self.session.access_token
            )

    def verify_login_remote(self) -> bool:
        """Verifica remotamente contra la API de TIDAL que la sesión sigue activa."""
        with self._auth_lock:
            try:
                ok = bool(self.session.check_login())
            except Exception as exc:
                logger.debug("verify_login_remote falló: %s", exc)
                ok = False
            self._authenticated = ok
            if ok:
                self._sync_persisted_session_if_rotated()
            return ok

    def authenticate(
        self,
        force_login: bool = False,
        on_auth_url: Optional[Callable[[str, int], None]] = None,
    ) -> bool:
        """Autentica la sesión usando `session.json` o inicia OAuth Device Flow.

        Args:
            force_login: Si es True, ignora `session.json` y solicita un nuevo login.
            on_auth_url: Callback opcional `(verification_url, expires_in)` para mostrar
                el enlace en consola o en una futura interfaz gráfica.

        Returns:
            True si la sesión quedó autenticada correctamente.
        """
        if not force_login and self._load_session():
            return True

        return self._login_device_flow(on_auth_url=on_auth_url)

    def _load_session(self) -> bool:
        """Intenta restaurar una sesión OAuth persistida en `session.json`."""
        if not self.session_file.exists():
            return False

        try:
            raw = json.loads(self.session_file.read_text(encoding="utf-8"))
            token_type = raw.get("token_type")
            access_token = raw.get("access_token")
            refresh_token = raw.get("refresh_token")
            expiry_raw = raw.get("expiry_time")

            if not (token_type and access_token):
                logger.warning("session.json incompleto; se requiere nuevo login.")
                return False

            expiry_time: Optional[datetime] = None
            if isinstance(expiry_raw, str) and expiry_raw:
                try:
                    expiry_time = datetime.fromisoformat(expiry_raw)
                except ValueError as exc:
                    logger.debug("expiry_time inválido en %s (%r): %s", self.session_file, expiry_raw, exc)
                    expiry_time = None

            with self._auth_lock:
                loaded = self.session.load_oauth_session(
                    token_type=token_type,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expiry_time=expiry_time,
                )
                if not loaded or not self.session.check_login():
                    logger.info("La sesión guardada expiró o fue revocada.")
                    self._authenticated = False
                    return False

                self._authenticated = True
                self._persisted_tokens = (access_token, refresh_token)
                # Si tidalapi renovó el access_token o rotó refresh_token, persistimos el cambio.
                if (
                    self.session.access_token != access_token
                    or self.session.refresh_token != refresh_token
                ):
                    self._save_session()

            with self._quality_lock:
                self._set_session_quality(self._preferred_quality)
            logger.info("Sesión de TIDAL restaurada desde %s", self.session_file)
            return True
        except Exception as exc:
            logger.warning("No se pudo cargar %s: %s", self.session_file, exc)
            return False

    def _login_device_flow(
        self,
        on_auth_url: Optional[Callable[[str, int], None]] = None,
    ) -> bool:
        """Ejecuta el flujo OAuth Device Flow de TIDAL y guarda el token."""
        try:
            login, future = self.session.login_oauth()
        except Exception as exc:
            raise TidalAuthError(i18n_tr("tidal_err.oauth_start", error=exc)) from exc

        verification_url = getattr(login, "verification_uri_complete", "") or getattr(
            login, "verification_uri", ""
        )
        if verification_url and not verification_url.startswith(("http://", "https://")):
            verification_url = f"https://{verification_url}"

        expires_in = int(getattr(login, "expires_in", 300))

        if on_auth_url is not None:
            on_auth_url(verification_url, expires_in)
        else:
            print("\n=== Autenticación TIDAL (OAuth Device Flow) ===")
            print(f"Abre este enlace en tu navegador para vincular tu cuenta:\n  {verification_url}")
            print(f"El código expira en {expires_in} segundos. Esperando confirmación...")

        try:
            future.result()
        except Exception as exc:
            raise TidalAuthError(i18n_tr("tidal_err.oauth_failed", error=exc)) from exc

        with self._auth_lock:
            if not self.session.check_login():
                self._authenticated = False
                raise TidalAuthError(i18n_tr("tidal_err.oauth_verify"))

            self._authenticated = True
            self._save_session()
        with self._quality_lock:
            self._set_session_quality(self._preferred_quality)
        logger.info("Login OAuth completado y guardado en %s", self.session_file)
        return True

    def _save_session(self) -> None:
        """Guarda los tokens OAuth en `session.json` de forma atómica."""
        with self._auth_lock:
            expiry = self.session.expiry_time
            expiry_str = expiry.isoformat() if isinstance(expiry, datetime) else None

            payload = {
                "token_type": self.session.token_type,
                "access_token": self.session.access_token,
                "refresh_token": self.session.refresh_token,
                "expiry_time": expiry_str,
            }

            atomic_write_text(self.session_file, json.dumps(payload, indent=2))
            self._persisted_tokens = (self.session.access_token, self.session.refresh_token)

    def _sync_persisted_session_if_rotated(self) -> None:
        """Persiste en `session.json` si `tidalapi` rotó tokens en caliente."""
        with self._auth_lock:
            current = (self.session.access_token, self.session.refresh_token)
            if current[0] and current != self._persisted_tokens:
                try:
                    self._save_session()
                except OSError as exc:
                    logger.warning(
                        "No se pudo sincronizar %s tras rotación de token: %s",
                        self.session_file,
                        exc,
                    )

    def _set_session_quality(self, quality: Any) -> None:
        """Actualiza la calidad de audio en la sesión activa."""
        self.session.config.quality = quality
        if hasattr(self.session, "audio_quality"):
            try:
                self.session.audio_quality = quality
            except Exception:
                pass

    def set_preferred_quality(self, quality_name: str, *, persist: bool = True) -> str:
        """Cambia en caliente la calidad preferida de TIDAL manteniendo fallback seguro.

        Acepta `HI_RES_LOSSLESS`, `LOSSLESS`, `HIGH` o `LOW`.
        """
        normalized = (quality_name or "").strip().upper()
        if normalized not in QUALITY_FALLBACK_ORDER:
            raise ValueError(
                f"Calidad de audio no soportada: {quality_name!r}. "
                f"Usa una de: {', '.join(QUALITY_FALLBACK_ORDER)}"
            )

        resolved_enum = _resolve_quality(normalized)
        with self._quality_lock:
            self.preferred_quality_name = normalized
            self._preferred_quality = resolved_enum
            # Mantener fallback automático seguro a LOSSLESS cuando se elige HI_RES_LOSSLESS
            if normalized == "HI_RES_LOSSLESS":
                self.fallback_quality_name = "LOSSLESS"
                self._fallback_quality = _resolve_quality("LOSSLESS")
            elif normalized == "LOSSLESS":
                self.fallback_quality_name = "HIGH"
                self._fallback_quality = _resolve_quality("HIGH")
            elif normalized == "HIGH":
                self.fallback_quality_name = "LOW"
                self._fallback_quality = _resolve_quality("LOW")
            else:
                self.fallback_quality_name = "LOW"
                self._fallback_quality = resolved_enum
            self._set_session_quality(resolved_enum)

        if persist:
            save_env_setting("TIDAL_PREFERRED_QUALITY", normalized)
        logger.info("Calidad preferida de TIDAL actualizada a %s (fallback: %s).", normalized, self.fallback_quality_name)
        return normalized

    def _is_token_expiring_soon(self, margin_seconds: float = EXPIRY_REFRESH_MARGIN_SECONDS) -> bool:
        expiry = getattr(self.session, "expiry_time", None)
        if expiry is None:
            return False
        if isinstance(expiry, datetime):
            now = datetime.now(expiry.tzinfo) if expiry.tzinfo is not None else datetime.now()
            return (expiry - now).total_seconds() <= margin_seconds
        if isinstance(expiry, (int, float)):
            return (float(expiry) - time.time()) <= margin_seconds
        return False

    @staticmethod
    def _is_auth_error(exc: Exception) -> bool:
        if isinstance(exc, TidalAuthError):
            return True
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        if status == 401:
            return True
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in ("401", "unauthorized", "invalid session", "session expired", "token expired", "invalid token")
        )

    def _ensure_authenticated(self) -> None:
        with self._auth_lock:
            if not self.is_authenticated:
                raise TidalAuthError(i18n_tr("tidal_err.no_session"))
            if self._is_token_expiring_soon(EXPIRY_REFRESH_MARGIN_SECONDS):
                if not self.verify_login_remote():
                    raise TidalAuthError(i18n_tr("tidal_err.session_expired"))
            self._sync_persisted_session_if_rotated()

    def clear_nav_cache(self) -> None:
        """Invalida el caché en memoria de secciones de Inicio y Colección."""
        with self._nav_cache_lock:
            self._nav_cache.clear()

    def clear_track_cache_memory(self) -> None:
        """Vacía el caché en memoria de temas resueltos (el archivo se gestiona aparte)."""
        with self._cache_lock:
            self._track_cache.clear()
            self._track_cache_dirty = False

    def cache_memory_entries(self) -> int:
        """Cantidad de entradas en memoria (temas resueltos + feeds de navegación)."""
        with self._cache_lock:
            tracks = len(self._track_cache)
        with self._nav_cache_lock:
            nav = len(self._nav_cache)
        return tracks + nav

    def logout(self) -> None:
        """Cierra la sesión local: borra `session.json` y marca el motor como no autenticado."""
        with self._auth_lock:
            self._authenticated = False
            self._persisted_tokens = (None, None)
            try:
                self.session_file.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("No se pudo borrar %s al cerrar sesión: %s", self.session_file, exc)
        self.clear_nav_cache()

    def account_label(self) -> str:
        """Texto corto del estado de la cuenta de TIDAL para la UI (localizado)."""
        try:
            if not self.is_authenticated:
                return i18n_tr("status.tidal_disconnected")
            user = getattr(self.session, "user", None)
            uid = getattr(user, "id", None)
            name = (
                getattr(user, "username", None)
                or getattr(user, "first_name", None)
                or getattr(user, "email", None)
                or ""
            )
            connected_lbl = i18n_tr("status.tidal_connected")
            parts = [str(p) for p in (name, f"ID {uid}" if uid else "") if p]
            return f"{connected_lbl} · " + " · ".join(parts) if parts else connected_lbl
        except Exception:
            return i18n_tr("status.tidal_disconnected")

    def _get_nav_cached(self, key: str) -> Optional[list[Any]]:
        now = time.monotonic()
        with self._nav_cache_lock:
            entry = self._nav_cache.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._nav_cache.pop(key, None)
                return None
            return list(value)

    def _set_nav_cached(
        self,
        key: str,
        value: list[Any],
        ttl: float = NAV_CACHE_TTL_SECONDS,
    ) -> None:
        expires_at = time.monotonic() + max(1.0, float(ttl))
        with self._nav_cache_lock:
            self._nav_cache[key] = (expires_at, list(value))

    # ------------------------------------------------------------------
    # Búsqueda y Metadatos
    # ------------------------------------------------------------------

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackMetadata]:
        """Busca canciones en TIDAL y devuelve una lista de metadatos limpios."""
        self._ensure_authenticated()
        cleaned = query.strip()
        if not cleaned:
            return []

        try:
            results = self.session.search(
                cleaned,
                models=[tidalapi.media.Track],
                limit=max(1, min(limit, 50)),
            )
        except Exception as exc:
            raise TidalEngineError(f"Error buscando '{cleaned}' en TIDAL: {exc}") from exc

        raw_tracks = results.get("tracks", []) if isinstance(results, dict) else []
        return [self._extract_metadata(track) for track in raw_tracks]

    def search_catalog(self, query: str, limit: int = 15) -> SearchCatalogResult:
        """Busca simultáneamente canciones, álbumes, artistas y playlists en TIDAL."""
        self._ensure_authenticated()
        cleaned = query.strip()
        if not cleaned:
            return SearchCatalogResult(tracks=[], albums=[], artists=[], playlists=[])

        capped = max(1, min(limit, 30))
        try:
            results = self.session.search(
                cleaned,
                models=[
                    tidalapi.media.Track,
                    tidalapi.album.Album,
                    tidalapi.artist.Artist,
                    tidalapi.playlist.Playlist,
                ],
                limit=capped,
            )
        except Exception as exc:
            raise TidalEngineError(f"Error explorando '{cleaned}' en TIDAL: {exc}") from exc

        if not isinstance(results, dict):
            return SearchCatalogResult(tracks=[], albums=[], artists=[], playlists=[])

        return SearchCatalogResult(
            tracks=[self._extract_metadata(t) for t in results.get("tracks", [])],
            albums=[self._extract_album(a) for a in results.get("albums", [])],
            artists=[self._extract_artist(ar) for ar in results.get("artists", [])],
            playlists=[self._extract_playlist(p) for p in results.get("playlists", [])],
        )

    def get_favorite_tracks(
        self,
        limit: int = 30,
        *,
        force_refresh: bool = False,
    ) -> list[TrackMetadata]:
        """Devuelve las canciones favoritas del usuario."""
        self._ensure_authenticated()
        cache_key = f"fav_tracks:{limit}"
        if not force_refresh:
            cached = self._get_nav_cached(cache_key)
            if cached is not None:
                return cached
        try:
            raw = self.session.user.favorites.tracks(limit=limit)
            items = [self._extract_metadata(t) for t in raw]
            self._set_nav_cached(cache_key, items)
            return items
        except Exception as exc:
            raise TidalEngineError(f"No se pudieron cargar tus favoritos: {exc}") from exc

    def get_favorite_albums(
        self,
        limit: int = 25,
        *,
        force_refresh: bool = False,
    ) -> list[AlbumSummary]:
        """Devuelve los álbumes favoritos del usuario."""
        self._ensure_authenticated()
        cache_key = f"fav_albums:{limit}"
        if not force_refresh:
            cached = self._get_nav_cached(cache_key)
            if cached is not None:
                return cached
        try:
            raw = self.session.user.favorites.albums(limit=limit)
            items = [self._extract_album(a) for a in raw]
            self._set_nav_cached(cache_key, items)
            return items
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.fav_albums", error=exc)) from exc

    def get_user_playlists(
        self,
        limit: int = 30,
        *,
        force_refresh: bool = False,
    ) -> list[PlaylistSummary]:
        """Devuelve las playlists propias y favoritas del usuario."""
        self._ensure_authenticated()
        cache_key = f"user_playlists:{limit}"
        if not force_refresh:
            cached = self._get_nav_cached(cache_key)
            if cached is not None:
                return cached
        try:
            raw = self.session.user.playlist_and_favorite_playlists()
            items = [self._extract_playlist(p) for p in list(raw)[:limit]]
            self._set_nav_cached(cache_key, items)
            return items
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.user_playlists", error=exc)) from exc

    def get_user_mixes(self, *, force_refresh: bool = False) -> list[MixSummary]:
        """Devuelve los Mixes personalizados de TIDAL del usuario (My Mixes)."""
        self._ensure_authenticated()
        cache_key = "user_mixes"
        if not force_refresh:
            cached = self._get_nav_cached(cache_key)
            if cached is not None:
                return cached
        mixes_raw: list[Any] = []
        try:
            mixes_raw = list(self.session.mixes() or [])
        except Exception:
            pass
        if not mixes_raw:
            try:
                mixes_raw = list(self.session.user.favorites.mixes() or [])
            except Exception:
                mixes_raw = []
        items = [self._extract_mix(m) for m in mixes_raw if getattr(m, "id", None)]
        self._set_nav_cached(cache_key, items)
        return items

    def add_favorite_track(self, track_id: int | str) -> bool:
        """Agrega una pista a los favoritos del usuario en TIDAL."""
        self._ensure_authenticated()
        tid = str(track_id).strip()
        if not tid:
            raise TidalEngineError("track_id inválido para agregar a favoritos.")
        try:
            return bool(self.session.user.favorites.add_track(tid))
        except Exception as exc:
            raise TidalEngineError(f"No se pudo guardar el tema en favoritos de TIDAL: {exc}") from exc

    def create_playlist_from_tracks(
        self,
        title: str,
        description: str,
        track_ids: Iterable[int | str],
    ) -> PlaylistSummary:
        """Crea una playlist real en TIDAL y agrega los track IDs dados."""
        self._ensure_authenticated()
        clean_title = (title or "").strip()[:120] or "TidalFast DJ Block"
        clean_desc = (description or "").strip()[:300]
        ids: list[str] = []
        seen: set[str] = set()
        for raw_id in track_ids:
            tid = str(raw_id).strip()
            if tid and tid not in seen:
                seen.add(tid)
                ids.append(tid)
        if not ids:
            raise TidalEngineError(i18n_tr("tidal_err.no_valid_playlist_tracks"))
        try:
            playlist = self.session.user.create_playlist(clean_title, clean_desc)
            playlist.add(ids)
            with self._nav_cache_lock:
                for key in list(self._nav_cache):
                    if key.startswith("user_playlists:"):
                        self._nav_cache.pop(key, None)
            summary = self._extract_playlist(playlist)
            if summary.num_tracks <= 0:
                return PlaylistSummary(
                    playlist_id=summary.playlist_id,
                    title=summary.title or clean_title,
                    creator=summary.creator,
                    num_tracks=len(ids),
                    cover_url=summary.cover_url,
                )
            return summary
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.create_playlist", error=exc)) from exc

    def get_playlist_tracks(self, playlist_id: str, limit: int = 50) -> list[TrackMetadata]:
        """Obtiene las pistas de una playlist por su UUID."""
        self._ensure_authenticated()
        try:
            pl = self.session.playlist(playlist_id)
            raw = pl.tracks(limit=limit)
            return [self._extract_metadata(t) for t in raw]
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.playlist_tracks", error=exc)) from exc

    def get_album_tracks(self, album_id: int, limit: int = 50) -> list[TrackMetadata]:
        """Obtiene las pistas de un álbum por su ID."""
        self._ensure_authenticated()
        try:
            alb = self.session.album(int(album_id))
            raw = alb.tracks(limit=limit)
            return [self._extract_metadata(t) for t in raw]
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.album_tracks", error=exc)) from exc

    def get_artist_top_tracks(self, artist_id: int, limit: int = 25) -> list[TrackMetadata]:
        """Obtiene las canciones más populares de un artista."""
        self._ensure_authenticated()
        try:
            art = self.session.artist(int(artist_id))
            raw = art.get_top_tracks(limit=limit)
            return [self._extract_metadata(t) for t in raw]
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.artist_tracks", error=exc)) from exc

    def _fetch_paginated_artist_releases(
        self,
        artist_obj: Any,
        method_name: str,
        *,
        page_size: int = 100,
        max_items: int = 300,
        exclude_ids: Optional[set[int]] = None,
    ) -> list[AlbumSummary]:
        """Pagina lanzamientos de un artista con `limit`/`offset`, tope seguro y deduplicación."""
        fn = getattr(artist_obj, method_name, None)
        if not callable(fn):
            return []

        eff_page = max(1, int(page_size))
        eff_max = max(1, int(max_items))
        excluded = set(exclude_ids or ())
        seen_raw_ids: set[int] = set()
        seen_ids: set[int] = set()
        collected: list[tuple[int, AlbumSummary]] = []
        order = 0
        offset = 0
        supports_offset = True

        while len(collected) < eff_max and offset < eff_max * 2:
            raw_items: list[Any]
            try:
                if supports_offset:
                    raw_items = list(fn(limit=eff_page, offset=offset) or [])
                else:
                    raw_items = list(fn(limit=eff_page) or [])
            except TypeError:
                if supports_offset:
                    supports_offset = False
                    try:
                        raw_items = list(fn(limit=eff_page) or [])
                    except TypeError:
                        try:
                            raw_items = list(fn() or [])
                        except Exception as exc:
                            logger.debug("Error en %s (fallback): %s", method_name, exc)
                            break
                    except Exception as exc:
                        logger.debug("Error en %s (fallback limit): %s", method_name, exc)
                        break
                else:
                    try:
                        raw_items = list(fn() or [])
                    except Exception as exc:
                        logger.debug("Error en %s: %s", method_name, exc)
                        break
            except Exception as exc:
                logger.debug("Error en %s (offset=%s): %s", method_name, offset, exc)
                break

            if not raw_items:
                break

            new_raw_count = 0
            for raw_alb in raw_items:
                try:
                    summary = self._extract_album(raw_alb)
                except Exception:
                    continue
                aid = summary.album_id
                if not aid:
                    continue
                if aid not in seen_raw_ids:
                    seen_raw_ids.add(aid)
                    new_raw_count += 1
                if aid not in excluded and aid not in seen_ids:
                    seen_ids.add(aid)
                    collected.append((order, summary))
                    order += 1

            # Detiene si no soporta paginación, la página vino corta o la API repite los mismos IDs crudos
            if not supports_offset or len(raw_items) < eff_page or new_raw_count == 0:
                break
            offset += len(raw_items)

        collected.sort(key=lambda pair: (-(pair[1].year or 0), pair[0]))
        return [alb for _, alb in collected[:eff_max]]

    def get_artist_albums(self, artist_id: int, limit: Optional[int] = None) -> list[AlbumSummary]:
        """Obtiene los álbumes de estudio de un artista paginados (sin mezclar EPs/singles)."""
        self._ensure_authenticated()
        try:
            art = self.session.artist(int(artist_id))
        except Exception as exc:
            logger.debug("No se pudo instanciar artista %s para álbumes: %s", artist_id, exc)
            return []

        items = self._fetch_paginated_artist_releases(art, "get_albums", page_size=100, max_items=300)
        if limit is not None and int(limit) > 0:
            return items[: int(limit)]
        return items

    def get_artist_ep_singles(
        self,
        artist_id: int,
        limit: Optional[int] = None,
        *,
        exclude_album_ids: Optional[set[int]] = None,
    ) -> list[AlbumSummary]:
        """Obtiene EPs y singles de un artista paginados, excluyendo IDs ya presentes en álbumes."""
        self._ensure_authenticated()
        try:
            art = self.session.artist(int(artist_id))
        except Exception as exc:
            logger.debug("No se pudo instanciar artista %s para EPs/singles: %s", artist_id, exc)
            return []

        items = self._fetch_paginated_artist_releases(
            art,
            "get_ep_singles",
            page_size=100,
            max_items=300,
            exclude_ids=exclude_album_ids,
        )
        if limit is not None and int(limit) > 0:
            return items[: int(limit)]
        return items

    def get_artist_discography(self, artist_id: int) -> tuple[list[AlbumSummary], list[AlbumSummary]]:
        """Obtiene `(albums, singles)` separados con tolerancia independiente a errores."""
        try:
            albums = self.get_artist_albums(artist_id)
        except Exception as exc:
            logger.debug("Error cargando álbumes de artista %s: %s", artist_id, exc)
            albums = []
        album_ids = {a.album_id for a in albums if a.album_id}
        try:
            singles = self.get_artist_ep_singles(artist_id, exclude_album_ids=album_ids)
        except Exception as exc:
            logger.debug("Error cargando EPs/singles de artista %s: %s", artist_id, exc)
            singles = []
        return albums, singles

    def resolve_artist_by_name(self, artist_name: str) -> Optional[ArtistSummary]:
        """Resuelve un `ArtistSummary` buscando por nombre de artista."""
        self._ensure_authenticated()
        clean = (artist_name or "").strip()
        if not clean:
            return None
        obj = self._resolve_artist_object(clean)
        if obj is None:
            return None
        summary = self._extract_artist(obj)
        return summary if summary.artist_id else None

    def get_mix_tracks(self, mix_id: str) -> list[TrackMetadata]:
        """Obtiene las pistas dentro de un Mix personalizado de TIDAL."""
        self._ensure_authenticated()
        try:
            mix = self.session.mix(mix_id)
            raw = mix.items()
            return [
                self._extract_metadata(item)
                for item in raw
                if hasattr(item, "duration") and hasattr(item, "id")
            ]
        except Exception as exc:
            raise TidalEngineError(f"No se pudieron cargar las pistas del Mix: {exc}") from exc

    @staticmethod
    def _safe_image_url(obj: Any, size: int = 320) -> Optional[str]:
        img_fn = getattr(obj, "image", None)
        if not callable(img_fn):
            return None
        for dim in (size, 480, 320):
            try:
                url = img_fn(dim)
                if url:
                    return str(url)
            except Exception:
                continue
        return None

    @staticmethod
    def _normalize_home_title(raw_title: str) -> str:
        return localize_home_title(raw_title)

    @staticmethod
    def _weighted_sample(items: list[tuple[Any, float]], k: int) -> list[Any]:
        """Muestreo aleatorio ponderado sin reemplazo."""
        pool = [(item, max(0.05, float(w))) for item, w in items]
        chosen: list[Any] = []
        while pool and len(chosen) < k:
            weights = [w for _, w in pool]
            pick = random.choices(range(len(pool)), weights=weights, k=1)[0]
            chosen.append(pool.pop(pick)[0])
        return chosen

    @staticmethod
    def _read_memory_seeds_from_sqlite(db_path: Path) -> Optional[dict[str, Any]]:
        """Lee semillas desde SQLite `dj_memory.db` en modo solo lectura cerrando la conexión."""
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
                artist_scores: dict[str, dict[str, Any]] = {}
                for norm_key, name, score, ts in conn.execute(
                    "SELECT norm_key, name, score, ts FROM artist_scores"
                ):
                    artist_scores[str(norm_key)] = {
                        "name": str(name),
                        "score": float(score),
                        "ts": float(ts),
                    }
                buckets: dict[str, list[dict[str, Any]]] = {}
                for kind in ("completed", "played", "skipped"):
                    rows = conn.execute(
                        "SELECT track_id, title, artist, ts FROM track_events "
                        "WHERE kind = ? ORDER BY ts DESC, id DESC LIMIT 120",
                        (kind,),
                    ).fetchall()
                    rows.reverse()
                    buckets[kind] = [
                        {
                            "id": str(tid),
                            "title": str(title),
                            "artist": str(artist),
                            "ts": float(ts),
                        }
                        for tid, title, artist, ts in rows
                    ]
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.debug("No se pudo leer dj_memory.db para Inicio (%s): %s", db_path, exc)
            return None

        if not artist_scores and not any(buckets.values()):
            return None
        return {
            "artist_scores": artist_scores,
            **buckets,
        }

    @staticmethod
    def _read_memory_seeds_from_json(json_path: Path) -> Optional[dict[str, Any]]:
        """Lee semillas desde el archivo legado `dj_memory.json` de forma defensiva."""
        try:
            raw_text = json_path.read_text(encoding="utf-8").strip()
            if not raw_text:
                return None
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                return None
            return data
        except Exception as exc:
            logger.debug("No se pudo leer dj_memory.json para Inicio (%s): %s", json_path, exc)
            return None

    def _load_dj_memory_seeds(self) -> dict[str, Any]:
        """Lee `dj_memory.db` (con fallback a `dj_memory.json`) extrayendo semillas y exclusiones."""
        empty: dict[str, Any] = {
            "artists": [],
            "tracks": [],
            "recent_track_ids": set(),
            "recent_track_keys": set(),
        }
        if self._memory_file.suffix.lower() == ".json":
            db_path = self._memory_file.with_suffix(".db")
            json_path = self._memory_file
        else:
            db_path = self._memory_file
            json_path = self._memory_file.with_suffix(".json")

        data: Optional[dict[str, Any]] = None
        if db_path.is_file():
            data = self._read_memory_seeds_from_sqlite(db_path)
        if data is None and json_path.is_file():
            data = self._read_memory_seeds_from_json(json_path)
        if data is None:
            return empty

        now = time.time()
        half_life = 45.0 * 24 * 3600
        artist_weights: dict[str, float] = {}
        artist_display: dict[str, str] = {}
        recent_ids: set[int] = set()
        recent_keys: set[tuple[str, str]] = set()
        track_candidates: dict[str, dict[str, Any]] = {}

        # 1. Puntajes de artistas en artist_scores
        raw_scores = data.get("artist_scores")
        if isinstance(raw_scores, dict):
            for key, entry in raw_scores.items():
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or key or "").strip()
                if not name:
                    continue
                try:
                    score = float(entry.get("score", 1.0))
                    ts = float(entry.get("ts", now))
                except (TypeError, ValueError):
                    continue
                if score <= 0:
                    continue
                decay = 0.5 ** (max(0.0, now - ts) / half_life)
                norm = name.lower()
                artist_display[norm] = name
                artist_weights[norm] = max(artist_weights.get(norm, 0.0), score * decay)

        # 2. Historiales played / completed / skipped
        for bucket_name, base_boost in (("completed", 2.0), ("played", 1.0)):
            bucket = data.get(bucket_name)
            if not isinstance(bucket, list):
                continue
            total = len(bucket)
            for idx, entry in enumerate(bucket[-120:]):
                if not isinstance(entry, dict):
                    continue
                tid_raw = entry.get("id")
                title = str(entry.get("title") or "").strip()
                artist = str(entry.get("artist") or "").strip()
                if tid_raw is not None:
                    try:
                        recent_ids.add(int(tid_raw))
                    except (TypeError, ValueError):
                        pass
                if artist and title:
                    recent_keys.add((primary_artist_name(artist).lower(), title.lower()))
                recency_factor = 0.6 + (idx / max(1, min(total, 120)))
                w = base_boost * recency_factor
                if artist:
                    p_art = primary_artist_name(artist)
                    norm = p_art.lower()
                    artist_display.setdefault(norm, p_art)
                    artist_weights[norm] = artist_weights.get(norm, 0.0) + w
                if tid_raw is not None and title and artist:
                    tid_str = str(tid_raw)
                    prev = track_candidates.get(tid_str)
                    if prev is None or w > prev["weight"]:
                        track_candidates[tid_str] = {
                            "id": tid_str,
                            "title": title,
                            "artist": artist,
                            "weight": w,
                        }

        skipped = data.get("skipped")
        if isinstance(skipped, list):
            for entry in skipped[-120:]:
                if not isinstance(entry, dict):
                    continue
                tid_raw = entry.get("id")
                title = str(entry.get("title") or "").strip()
                artist = str(entry.get("artist") or "").strip()
                if tid_raw is not None:
                    try:
                        recent_ids.add(int(tid_raw))
                    except (TypeError, ValueError):
                        pass
                    track_candidates.pop(str(tid_raw), None)
                if artist and title:
                    recent_keys.add((primary_artist_name(artist).lower(), title.lower()))

        weighted_artists = [
            (artist_display[norm], w)
            for norm, w in sorted(artist_weights.items(), key=lambda x: x[1], reverse=True)[:25]
        ]
        weighted_tracks = sorted(track_candidates.values(), key=lambda x: x["weight"], reverse=True)[:25]
        return {
            "artists": weighted_artists,
            "tracks": weighted_tracks,
            "recent_track_ids": recent_ids,
            "recent_track_keys": recent_keys,
        }

    def _sample_home_playlists(
        self,
        max_playlists: int = 3,
        tracks_per_playlist: int = 12,
    ) -> list[tuple[Any, str, list[TrackMetadata]]]:
        """Toma una muestra ligera de 2-3 playlists del usuario con pistas."""
        results: list[tuple[Any, str, list[TrackMetadata]]] = []
        try:
            user = getattr(self.session, "user", None)
            loader = getattr(user, "playlist_and_favorite_playlists", None)
            if not callable(loader):
                return results
            all_pls = [
                pl for pl in (loader() or [])
                if (getattr(pl, "num_tracks", 1) or 0) > 0
            ]
            if not all_pls:
                return results
            picked = random.sample(all_pls, min(max_playlists, len(all_pls)))
            for pl in picked:
                pl_name = str(getattr(pl, "name", "") or "Tu playlist").strip()
                tracks_fn = getattr(pl, "tracks", None)
                if not callable(tracks_fn):
                    continue
                try:
                    raw_tracks = list(tracks_fn(limit=tracks_per_playlist) or [])
                except Exception:
                    continue
                extracted = [self._extract_metadata(t) for t in raw_tracks if t is not None]
                if extracted:
                    results.append((pl, pl_name, extracted))
        except Exception as exc:
            logger.debug("No se pudieron muestrear playlists para Inicio: %s", exc)
        return results

    def _resolve_artist_object(self, artist_name: str) -> Any:
        try:
            res = self.session.search(artist_name, models=[tidalapi.artist.Artist], limit=3)
            artists = list(res.get("artists") or [])
            return artists[0] if artists else None
        except Exception:
            return None

    def _expand_similar_artist_albums(
        self,
        artist_name: str,
        seen_album_ids: set[int],
        limit: int = 10,
    ) -> list[AlbumSummary]:
        albums: list[AlbumSummary] = []
        artist_obj = self._resolve_artist_object(artist_name)
        if artist_obj is None:
            return albums

        similar_artists: list[Any] = []
        get_sim = getattr(artist_obj, "get_similar", None)
        if callable(get_sim):
            try:
                similar_artists = list(get_sim() or [])[:5]
            except Exception:
                similar_artists = []

        # Fallback a álbumes del artista semilla si no hay similares
        candidate_artists = similar_artists if similar_artists else [artist_obj]
        random.shuffle(candidate_artists)
        for cand in candidate_artists[:4]:
            get_albs = getattr(cand, "get_albums", None)
            if not callable(get_albs):
                continue
            try:
                raw_albs = list(get_albs(limit=5) or [])
            except Exception:
                continue
            for raw_alb in raw_albs:
                summary = self._extract_album(raw_alb)
                if summary.album_id and summary.album_id not in seen_album_ids:
                    seen_album_ids.add(summary.album_id)
                    albums.append(summary)
                    if len(albums) >= limit:
                        return albums
        return albums

    def _expand_track_radio(
        self,
        seed_track_ids: list[int],
        *,
        excluded_ids: set[int],
        excluded_keys: set[tuple[str, str]],
        seen_track_ids: set[int],
        limit: int = 9,
    ) -> list[TrackMetadata]:
        tracks: list[TrackMetadata] = []
        for tid in seed_track_ids:
            if len(tracks) >= limit:
                break
            try:
                track_fn = getattr(self.session, "track", None)
                if not callable(track_fn):
                    continue
                t_obj = track_fn(tid)
                radio_fn = getattr(t_obj, "get_track_radio", None)
                if not callable(radio_fn):
                    continue
                radio_items = list(radio_fn(limit=15) or [])
            except Exception:
                continue

            for raw_tr in radio_items:
                meta = self._extract_metadata(raw_tr)
                key = (primary_artist_name(meta.artist).lower(), meta.title.lower())
                if (
                    not meta.track_id
                    or meta.track_id in seen_track_ids
                    or meta.track_id in excluded_ids
                    or key in excluded_keys
                ):
                    continue
                seen_track_ids.add(meta.track_id)
                tracks.append(meta)
                if len(tracks) >= limit:
                    break
        return tracks

    def get_home_sections(self, *, force_refresh: bool = False) -> list[HomeSection]:
        """Construye secciones personalizadas de Inicio ('Para ti') con caché TTL de 30 min."""
        self._ensure_authenticated()
        cache_key = "home_sections"
        if not force_refresh:
            cached = self._get_nav_cached(cache_key)
            if cached is not None:
                return cached

        seeds = self._load_dj_memory_seeds()
        sampled_playlists = self._sample_home_playlists(max_playlists=3, tracks_per_playlist=12)

        seen_album_ids: set[int] = set()
        seen_track_ids: set[int] = set()
        seen_mix_ids: set[str] = set()
        seen_playlist_ids: set[str] = set()
        seen_titles: set[str] = set()

        recent_ids: set[int] = set(seeds["recent_track_ids"])
        recent_keys: set[tuple[str, str]] = set(seeds["recent_track_keys"])

        # Construir pool de artistas semilla (dj_memory + playlists)
        artist_pool: list[tuple[str, float]] = list(seeds["artists"])
        known_artists = {a.lower() for a, _ in artist_pool}
        for _, _, pl_tracks in sampled_playlists:
            for tr in pl_tracks[:6]:
                p_art = primary_artist_name(tr.artist)
                if p_art and p_art.lower() not in known_artists:
                    known_artists.add(p_art.lower())
                    artist_pool.append((p_art, 1.0))

        # Muestreo aleatorio ponderado de 3 a 5 semillas
        chosen_artists = self._weighted_sample(artist_pool, k=min(4, len(artist_pool)))
        chosen_mem_tracks = self._weighted_sample(
            [(t, t["weight"]) for t in seeds["tracks"]],
            k=min(3, len(seeds["tracks"])),
        )

        personalized: list[HomeSection] = []

        # Sección 1 (Álbumes) y Sección 2 (Tracks) en paralelo acotado para acelerar Inicio
        pl_seed_tracks: list[int] = []
        pl_seed_ids: set[int] = {
            t.track_id for _, _, pts in sampled_playlists for t in pts if t.track_id
        }
        pl_title_for_section = ""
        if sampled_playlists:
            _, pl_name, pl_tracks = sampled_playlists[0]
            pl_title_for_section = pl_name
            sampled_tr = random.sample(pl_tracks, min(3, len(pl_tracks)))
            pl_seed_tracks = [t.track_id for t in sampled_tr if t.track_id]

        mem_seed_ids = []
        for t in chosen_mem_tracks:
            try:
                mem_seed_ids.append(int(t["id"]))
            except (TypeError, ValueError):
                continue
        combined_track_seeds = pl_seed_tracks + [tid for tid in mem_seed_ids if tid not in pl_seed_ids]

        def _fetch_sec1() -> tuple[Optional[HomeSection], set[int]]:
            local_seen: set[int] = set()
            for seed_artist in chosen_artists[:2]:
                albs = self._expand_similar_artist_albums(seed_artist, local_seen, limit=10)
                if len(albs) >= 2:
                    title = i18n_tr("home.because_you_listened", artist=seed_artist)
                    return HomeSection(title=title, kind="albums", items=albs), local_seen
            return None, local_seen

        def _fetch_sec2() -> tuple[Optional[HomeSection], set[int]]:
            if not combined_track_seeds:
                return None, set()
            local_seen_t: set[int] = set()
            radio_tracks = self._expand_track_radio(
                combined_track_seeds[:4],
                excluded_ids=set(recent_ids) | set(pl_seed_ids),
                excluded_keys=set(recent_keys),
                seen_track_ids=local_seen_t,
                limit=9,
            )
            if not radio_tracks:
                return None, local_seen_t
            sec_title = (
                i18n_tr("home.inspired_by", playlist=pl_title_for_section)
                if pl_seed_tracks and pl_title_for_section
                else i18n_tr("home.radar_for_you")
            )
            return HomeSection(title=sec_title, kind="tracks", items=radio_tracks), local_seen_t

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="TidalFast-Home") as home_pool:
            fut1 = home_pool.submit(_fetch_sec1)
            fut2 = home_pool.submit(_fetch_sec2)
            for label, fut, target_seen in (
                ("sec1", fut1, seen_album_ids),
                ("sec2", fut2, seen_track_ids),
            ):
                try:
                    sec, local_ids = fut.result(timeout=18)
                    target_seen.update(local_ids)
                    if sec is not None:
                        personalized.append(sec)
                        seen_titles.add(sec.title.lower())
                except Exception as exc:
                    logger.debug("Fallo obteniendo sección de inicio %s: %s", label, exc)
                    continue

        # Sección 3 (Álbumes o Mixes): "Más para descubrir"
        discover_albums: list[AlbumSummary] = []
        if len(sampled_playlists) >= 2:
            _, _, second_pl_tracks = sampled_playlists[1]
            for tr in random.sample(second_pl_tracks, min(3, len(second_pl_tracks))):
                try:
                    t_obj = self.session.track(tr.track_id)
                    alb_obj = getattr(t_obj, "album", None)
                    sim_fn = getattr(alb_obj, "similar", None) if alb_obj is not None else None
                    if callable(sim_fn):
                        for raw_alb in list(sim_fn() or [])[:4]:
                            s_alb = self._extract_album(raw_alb)
                            if s_alb.album_id and s_alb.album_id not in seen_album_ids:
                                seen_album_ids.add(s_alb.album_id)
                                discover_albums.append(s_alb)
                except Exception as exc:
                    logger.debug("Error expandiendo álbumes similares para track %s: %s", tr.track_id, exc)
                    continue
        if len(discover_albums) < 2 and len(chosen_artists) >= 2:
            discover_albums.extend(
                self._expand_similar_artist_albums(chosen_artists[1], seen_album_ids, limit=10 - len(discover_albums))
            )

        if len(discover_albums) >= 2:
            title = i18n_tr("home.more_to_discover")
            personalized.append(HomeSection(title=title, kind="albums", items=discover_albums[:10]))
            seen_titles.add(title.lower())
        else:
            try:
                mixes = [m for m in self.get_user_mixes() if m.mix_id and m.mix_id not in seen_mix_ids]
                for m in mixes[:10]:
                    seen_mix_ids.add(m.mix_id)
                if len(mixes) >= 2:
                    title = i18n_tr("home.more_to_discover")
                    personalized.append(HomeSection(title=title, kind="mixes", items=mixes[:10]))
                    seen_titles.add(title.lower())
            except Exception as exc:
                logger.debug("Fallback get_user_mixes en sección 3 falló: %s", exc)

        # Rotar orden de secciones secundarias si hay >=3 para dinamismo
        if len(personalized) >= 3 and random.random() < 0.5:
            personalized[1], personalized[2] = personalized[2], personalized[1]

        sections: list[HomeSection] = list(personalized)

        # Fallback limpio (cold-start o pocas secciones personalizadas): session.mixes / for_you / home
        if len(sections) < 3:
            for page_loader in (getattr(self.session, "for_you", None), getattr(self.session, "home", None)):
                if not callable(page_loader):
                    continue
                try:
                    page = page_loader()
                    categories = getattr(page, "categories", None) or []
                except Exception as exc:
                    logger.debug("Fallback Home/ForYou no disponible: %s", exc)
                    continue

                for cat in categories:
                    title = self._normalize_home_title(getattr(cat, "title", ""))
                    raw_items = list(getattr(cat, "items", None) or [])
                    if not title or not raw_items or title.lower() in seen_titles:
                        continue

                    albums: list[AlbumSummary] = []
                    tracks: list[TrackMetadata] = []
                    mixes: list[MixSummary] = []
                    playlists: list[PlaylistSummary] = []

                    for obj in raw_items[:14]:
                        if isinstance(obj, tidalapi.media.Track):
                            meta = self._extract_metadata(obj)
                            if meta.track_id and meta.track_id not in seen_track_ids:
                                seen_track_ids.add(meta.track_id)
                                tracks.append(meta)
                        elif isinstance(obj, tidalapi.album.Album):
                            alb = self._extract_album(obj)
                            if alb.album_id and alb.album_id not in seen_album_ids:
                                seen_album_ids.add(alb.album_id)
                                albums.append(alb)
                        elif isinstance(obj, tidalapi.mix.Mix):
                            mx = self._extract_mix(obj)
                            if mx.mix_id and mx.mix_id not in seen_mix_ids:
                                seen_mix_ids.add(mx.mix_id)
                                mixes.append(mx)
                        elif isinstance(obj, tidalapi.playlist.Playlist):
                            pl = self._extract_playlist(obj)
                            if pl.playlist_id and pl.playlist_id not in seen_playlist_ids:
                                seen_playlist_ids.add(pl.playlist_id)
                                playlists.append(pl)

                    if len(albums) >= 2:
                        sections.append(HomeSection(title=title, kind="albums", items=albums[:10]))
                        seen_titles.add(title.lower())
                    elif len(tracks) >= 3:
                        sections.append(HomeSection(title=title, kind="tracks", items=tracks[:9]))
                        seen_titles.add(title.lower())
                    elif len(mixes) >= 2:
                        sections.append(HomeSection(title=title, kind="mixes", items=mixes[:10]))
                        seen_titles.add(title.lower())
                    elif len(playlists) >= 2:
                        sections.append(HomeSection(title=title, kind="playlists", items=playlists[:10]))
                        seen_titles.add(title.lower())

                    if len(sections) >= 6:
                        break
                if len(sections) >= 4:
                    break

        kinds_present = {s.kind for s in sections}
        if "mixes" not in kinds_present:
            try:
                mixes = [m for m in self.get_user_mixes() if m.mix_id and m.mix_id not in seen_mix_ids]
                if mixes:
                    for m in mixes[:10]:
                        seen_mix_ids.add(m.mix_id)
                    sections.append(HomeSection(title=i18n_tr("home.mixes_custom"), kind="mixes", items=mixes[:10]))
            except Exception:
                pass
        if "albums" not in kinds_present:
            try:
                fav_albums = [a for a in self.get_favorite_albums(limit=10) if a.album_id not in seen_album_ids]
                if fav_albums:
                    sections.append(HomeSection(title=i18n_tr("home.albums_love"), kind="albums", items=fav_albums))
            except Exception:
                pass
        if "tracks" not in kinds_present:
            try:
                fav_tracks = [t for t in self.get_favorite_tracks(limit=9) if t.track_id not in seen_track_ids]
                if fav_tracks:
                    sections.append(HomeSection(title=i18n_tr("home.tracks_recommended"), kind="tracks", items=fav_tracks))
            except Exception:
                pass
        if "playlists" not in kinds_present:
            try:
                pls = [p for p in self.get_user_playlists(limit=10) if p.playlist_id not in seen_playlist_ids]
                if pls:
                    sections.append(HomeSection(title=i18n_tr("home.your_playlists"), kind="playlists", items=pls))
            except Exception:
                pass

        final_sections = sections[:6]
        if final_sections:
            self._set_nav_cached(cache_key, final_sections, ttl=HOME_CACHE_TTL_SECONDS)
        return final_sections

    @classmethod
    def _extract_album(cls, album: Any) -> AlbumSummary:
        artist_obj = getattr(album, "artist", None)
        unknown_artist = i18n_tr("meta.unknown_artist")
        artist_name = getattr(artist_obj, "name", unknown_artist) if artist_obj else unknown_artist
        q_raw = getattr(album, "audio_quality", None)
        q_str = str(q_raw.value if hasattr(q_raw, "value") else q_raw) if q_raw else None
        year_val = getattr(album, "year", None)
        return AlbumSummary(
            album_id=int(getattr(album, "id", 0) or 0),
            title=str(getattr(album, "name", i18n_tr("meta.album_fallback"))),
            artist=str(artist_name),
            num_tracks=int(getattr(album, "num_tracks", 0) or 0),
            year=int(year_val) if year_val else None,
            audio_quality=q_str,
            cover_url=cls._safe_image_url(album, 320),
        )

    @classmethod
    def _extract_artist(cls, artist: Any) -> ArtistSummary:
        return ArtistSummary(
            artist_id=int(getattr(artist, "id", 0) or 0),
            name=str(getattr(artist, "name", i18n_tr("meta.artist_fallback"))),
            cover_url=cls._safe_image_url(artist, 320),
        )

    @classmethod
    def _extract_playlist(cls, playlist: Any) -> PlaylistSummary:
        creator_obj = getattr(playlist, "creator", None)
        creator_name = getattr(creator_obj, "name", "") if creator_obj else ""
        return PlaylistSummary(
            playlist_id=str(getattr(playlist, "id", "")),
            title=str(getattr(playlist, "name", "Playlist")),
            creator=str(creator_name or ""),
            num_tracks=int(getattr(playlist, "num_tracks", 0) or 0),
            cover_url=cls._safe_image_url(playlist, 320),
        )

    @classmethod
    def _extract_mix(cls, mix: Any) -> MixSummary:
        return MixSummary(
            mix_id=str(getattr(mix, "id", "")),
            title=str(getattr(mix, "title", "Mix")),
            subtitle=str(getattr(mix, "sub_title", "") or getattr(mix, "short_subtitle", "") or ""),
            cover_url=cls._safe_image_url(mix, 320),
        )

    def get_track(self, track_id: int) -> Any:
        """Obtiene el objeto Track nativo de tidalapi por ID."""
        self._ensure_authenticated()
        try:
            return self.session.track(int(track_id))
        except Exception as exc:
            raise TidalEngineError(i18n_tr("tidal_err.get_track", track_id=track_id, error=exc)) from exc

    def get_track_metadata(self, track_or_id: int | Any) -> TrackMetadata:
        """Obtiene los metadatos normalizados de una pista por ID u objeto Track."""
        track = self.get_track(track_or_id) if isinstance(track_or_id, (int, str)) else track_or_id
        return self._extract_metadata(track)

    @staticmethod
    def _extract_cover_url(track: Any, dimensions: int = 640) -> Optional[str]:
        album = getattr(track, "album", None)
        if album is None:
            return None
        for size in (dimensions, 320):
            try:
                url = album.image(size)
                if url:
                    return str(url)
            except Exception:
                continue
        return None

    def _extract_metadata(self, track: Any) -> TrackMetadata:
        artist_obj = getattr(track, "artist", None)
        artists_list = getattr(track, "artists", None) or []

        unknown_artist = i18n_tr("meta.unknown_artist")
        if artists_list:
            artist_name = ", ".join(
                getattr(a, "name", "") for a in artists_list if getattr(a, "name", "")
            )
        elif artist_obj is not None:
            artist_name = getattr(artist_obj, "name", unknown_artist)
        else:
            artist_name = unknown_artist

        album_obj = getattr(track, "album", None)
        album_name = getattr(album_obj, "name", i18n_tr("meta.unknown_album")) if album_obj else ""

        quality_raw = getattr(track, "audio_quality", None)
        quality_str = str(quality_raw.value if hasattr(quality_raw, "value") else quality_raw) if quality_raw else None

        artist_id_val: Optional[int] = None
        raw_aid = getattr(artist_obj, "id", None) if artist_obj is not None else None
        if not raw_aid and artists_list:
            raw_aid = getattr(artists_list[0], "id", None)
        if raw_aid:
            try:
                artist_id_val = int(raw_aid)
            except (TypeError, ValueError):
                artist_id_val = None

        parsed_artists: list[tuple[Optional[int], str]] = []
        seen_artists: set[tuple[Optional[int], str]] = set()
        for a in artists_list:
            a_name = str(getattr(a, "name", "") or "").strip()
            if not a_name:
                continue
            raw_item_id = getattr(a, "id", None)
            a_id: Optional[int] = None
            if raw_item_id:
                try:
                    a_id = int(raw_item_id)
                except (TypeError, ValueError):
                    a_id = None
            key = (a_id, a_name.casefold())
            if key not in seen_artists:
                seen_artists.add(key)
                parsed_artists.append((a_id, a_name))
        if not parsed_artists and artist_name and artist_name != "Artista desconocido":
            parsed_artists.append((artist_id_val, artist_name.strip()))

        return TrackMetadata(
            track_id=int(track.id),
            title=str(getattr(track, "full_name", None) or getattr(track, "name", "Sin título")),
            artist=artist_name or "Artista desconocido",
            album=str(album_name),
            duration=int(getattr(track, "duration", 0) or 0),
            cover_url=self._extract_cover_url(track),
            audio_quality=quality_str,
            explicit=bool(getattr(track, "explicit", False)),
            artist_id=artist_id_val,
            artists=tuple(parsed_artists),
        )

    # ------------------------------------------------------------------
    # Resolución de Stream (HI_RES_LOSSLESS -> Fallback LOSSLESS)
    # ------------------------------------------------------------------

    def get_track_stream(self, track_or_id: int | Any) -> StreamInfo:
        """Obtiene el stream reproducible de una pista con fallback automático.

        Intenta primero `HI_RES_LOSSLESS` (normalmente MPEG-DASH FLAC hasta
        24-bit/192 kHz). Si la pista o la cuenta no soportan Hi-Res o falla la
        decodificación, cae automáticamente a `LOSSLESS` (16-bit/44.1 kHz).
        """
        self._ensure_authenticated()
        track = self.get_track(track_or_id) if isinstance(track_or_id, (int, str)) else track_or_id
        metadata = self._extract_metadata(track)

        with self._quality_lock:
            pref_name = self.preferred_quality_name
            pref_enum = self._preferred_quality
            fb_name = self.fallback_quality_name
            fb_enum = self._fallback_quality

        quality_chain: list[tuple[str, Any]] = [(pref_name, pref_enum)]
        if fb_name != pref_name:
            quality_chain.append((fb_name, fb_enum))
        # Cascada descendente adicional por si falla incluso el fallback primario
        if pref_name in QUALITY_FALLBACK_ORDER:
            start_idx = QUALITY_FALLBACK_ORDER.index(pref_name)
            for candidate_name in QUALITY_FALLBACK_ORDER[start_idx + 1 :]:
                if all(lbl != candidate_name for lbl, _ in quality_chain):
                    try:
                        quality_chain.append((candidate_name, _resolve_quality(candidate_name)))
                    except Exception as exc:
                        logger.debug("Calidad candidata %s no disponible: %s", candidate_name, exc)

        last_error: Optional[Exception] = None
        stream_info: Optional[StreamInfo] = None
        try:
            for idx, (quality_label, quality_enum) in enumerate(quality_chain):
                try:
                    # Invariante tidalapi: session.config.quality es estado mutable compartido
                    # en self.session, por lo que `_set_session_quality` + `track.get_stream()`
                    # deben serializarse con `_quality_lock` en llamadas concurrentes.
                    # Liberamos `_quality_lock` antes de `_parse_stream()` y antes de cualquier
                    # refresh OAuth (`_auth_lock`) para evitar anidamiento/inversión de locks.
                    with self._quality_lock:
                        self._set_session_quality(quality_enum)
                        stream = track.get_stream()
                    stream_info = self._parse_stream(
                        stream,
                        metadata,
                        requested_quality=quality_label,
                    )
                    break
                except Exception as exc:
                    if self._is_auth_error(exc):
                        with self._auth_lock:
                            refreshed = self.verify_login_remote()
                        if refreshed:
                            try:
                                refreshed_track = self.session.track(int(metadata.track_id))
                                with self._quality_lock:
                                    self._set_session_quality(quality_enum)
                                    stream = refreshed_track.get_stream()
                                stream_info = self._parse_stream(
                                    stream,
                                    metadata,
                                    requested_quality=quality_label,
                                )
                                break
                            except Exception as retry_exc:
                                if self._is_auth_error(retry_exc):
                                    raise TidalAuthError(
                                        f"Sesión de TIDAL expirada o inválida (401) para '{metadata.title}': {retry_exc}"
                                    ) from retry_exc
                                exc = retry_exc
                        else:
                            raise TidalAuthError(
                                f"Sesión de TIDAL expirada o inválida (401) para '{metadata.title}': {exc}"
                            ) from exc
                    last_error = exc
                    if idx < len(quality_chain) - 1:
                        next_label = quality_chain[idx + 1][0]
                        logger.warning(
                            "Fallo obteniendo stream %s para '%s' (%s). Fallback automático a %s.",
                            quality_label,
                            metadata.title,
                            exc,
                            next_label,
                        )
                    else:
                        logger.error(
                            "No se pudo obtener stream en calidad %s para '%s': %s",
                            quality_label,
                            metadata.title,
                            exc,
                        )
        finally:
            # Restauramos siempre la calidad preferida vigente para las siguientes pistas.
            with self._quality_lock:
                self._set_session_quality(self._preferred_quality)

        if stream_info is not None:
            self._sync_persisted_session_if_rotated()
            return stream_info

        raise TidalStreamError(
            f"No se pudo obtener un stream reproducible para '{metadata.title}' "
            f"(ID {metadata.track_id}): {last_error}"
        ) from last_error

    def get_stream_url(self, track_or_id: int | Any) -> tuple[str, TrackMetadata]:
        """Atajo que devuelve `(stream_url_o_data_uri, metadata)` para una pista."""
        info = self.get_track_stream(track_or_id)
        return info.url, info.metadata

    def _parse_stream(
        self,
        stream: Any,
        metadata: TrackMetadata,
        requested_quality: str,
    ) -> StreamInfo:
        """Extrae la URL directa (BTS) o el manifiesto XML (MPEG-DASH) del Stream."""
        if stream is None:
            raise TidalStreamError("TIDAL devolvió un objeto stream vacío.")

        mime_type = str(getattr(stream, "manifest_mime_type", "") or "").lower()
        raw_quality = getattr(stream, "audio_quality", None) or requested_quality
        resolved_quality = str(
            raw_quality.value if hasattr(raw_quality, "value") else raw_quality
        )
        bit_depth = getattr(stream, "bit_depth", None)
        sample_rate = getattr(stream, "sample_rate", None)

        # 1. Intentar decodificar usando la API moderna de tidalapi >= 0.8 (`get_stream_manifest`)
        decoded_manifest: Optional[str] = None
        direct_urls: list[str] = []

        if hasattr(stream, "get_stream_manifest"):
            try:
                manifest_obj = stream.get_stream_manifest()
                if hasattr(manifest_obj, "get_urls"):
                    urls = manifest_obj.get_urls()
                    if isinstance(urls, (list, tuple)) and urls:
                        direct_urls = [str(u) for u in urls if u]
                if hasattr(manifest_obj, "get_manifest_data"):
                    data = manifest_obj.get_manifest_data()
                    if isinstance(data, bytes):
                        decoded_manifest = data.decode("utf-8")
                    elif isinstance(data, str):
                        decoded_manifest = data
            except Exception as exc:
                logger.debug("Fallback a decodificación manual de manifest: %s", exc)

        # 2. Fallback: decodificación manual de `stream.manifest` (Base64)
        raw_manifest_b64 = getattr(stream, "manifest", None)
        if decoded_manifest is None and raw_manifest_b64:
            if isinstance(raw_manifest_b64, bytes):
                decoded_manifest = base64.b64decode(raw_manifest_b64).decode("utf-8")
            else:
                decoded_manifest = base64.b64decode(str(raw_manifest_b64)).decode("utf-8")

        # 3. Clasificar: ¿Es MPEG-DASH XML (HI_RES_LOSSLESS) o BTS JSON (URL directa)?
        is_dash = "dash+xml" in mime_type or (
            decoded_manifest is not None and decoded_manifest.lstrip().startswith("<")
        )

        if is_dash:
            if not decoded_manifest:
                raise TidalStreamError("El manifiesto MPEG-DASH está vacío.")
            b64_xml = base64.b64encode(decoded_manifest.encode("utf-8")).decode("ascii")
            data_uri = f"data:application/dash+xml;base64,{b64_xml}"
            return StreamInfo(
                url=data_uri,
                is_dash=True,
                manifest_xml=decoded_manifest,
                mime_type=mime_type or "application/dash+xml",
                audio_quality=resolved_quality,
                bit_depth=int(bit_depth) if bit_depth else None,
                sample_rate=int(sample_rate) if sample_rate else None,
                metadata=metadata,
            )

        # Formato BTS (JSON con lista `urls`)
        if not direct_urls and decoded_manifest:
            try:
                manifest_json = json.loads(decoded_manifest)
                urls = manifest_json.get("urls", [])
                if isinstance(urls, list):
                    direct_urls = [str(u) for u in urls if u]
            except json.JSONDecodeError as exc:
                raise TidalStreamError(f"Manifiesto BTS inválido: {exc}") from exc

        if not direct_urls:
            raise TidalStreamError("No se encontraron URLs reproducibles en el manifiesto.")

        return StreamInfo(
            url=direct_urls[0],
            is_dash=False,
            manifest_xml=None,
            mime_type=mime_type or "application/vnd.tidal.bts",
            audio_quality=resolved_quality,
            bit_depth=int(bit_depth) if bit_depth else None,
            sample_rate=int(sample_rate) if sample_rate else None,
            metadata=metadata,
        )

    # ------------------------------------------------------------------
    # Perfil musical, muestreo dinámico, caché y resolución en 3 pasadas
    # ------------------------------------------------------------------

    def _touch_track_cache_locked(self, key: str) -> None:
        """Renueva la posición LRU de `key` asumiendo `self._cache_lock` adquirido."""
        if key not in self._track_cache:
            return
        if isinstance(self._track_cache, OrderedDict):
            self._track_cache.move_to_end(key)
        else:
            val = self._track_cache.pop(key)
            self._track_cache[key] = val

    def _prune_track_cache_locked(self) -> None:
        """Poda las entradas menos usadas recientemente por encima de `MAX_TRACK_CACHE_ENTRIES`."""
        if len(self._track_cache) <= MAX_TRACK_CACHE_ENTRIES:
            return
        if isinstance(self._track_cache, OrderedDict):
            while len(self._track_cache) > MAX_TRACK_CACHE_ENTRIES:
                self._track_cache.popitem(last=False)
        else:
            keys = list(self._track_cache.keys())[-MAX_TRACK_CACHE_ENTRIES:]
            self._track_cache = OrderedDict((k, self._track_cache[k]) for k in keys)

    def _load_track_cache(self) -> OrderedDict[str, dict[str, Any]]:
        if not self._track_cache_path.is_file():
            return OrderedDict()
        try:
            raw = json.loads(self._track_cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return OrderedDict()
            cleaned: OrderedDict[str, dict[str, Any]] = OrderedDict()
            purged = 0
            for key, entry in raw.items():
                if not isinstance(key, str) or not isinstance(entry, dict) or "|" not in key:
                    purged += 1
                    continue
                req_title, req_artist = key.rsplit("|", 1)
                if _is_valid_track_match(
                    req_artist,
                    req_title,
                    str(entry.get("artist", "")),
                    str(entry.get("title", "")),
                ):
                    cleaned[key] = entry
                else:
                    purged += 1
            while len(cleaned) > MAX_TRACK_CACHE_ENTRIES:
                cleaned.popitem(last=False)
            if purged > 0:
                logger.info("Limpiadas %d entradas envenenadas de track_cache.json.", purged)
                try:
                    atomic_write_text(
                        self._track_cache_path,
                        json.dumps(cleaned, ensure_ascii=False),
                    )
                except OSError as exc:
                    logger.warning("No se pudo persistir track_cache limpio: %s", exc)
            return cleaned
        except Exception as exc:
            logger.warning("No se pudo cargar %s (%s); iniciando track_cache vacío.", self._track_cache_path, exc)
            return OrderedDict()

    def _save_track_cache(self) -> None:
        with self._cache_io_lock:
            with self._cache_lock:
                self._prune_track_cache_locked()
                payload = json.dumps(self._track_cache, ensure_ascii=False)
                self._track_cache_dirty = False
            try:
                atomic_write_text(self._track_cache_path, payload)
            except OSError as exc:
                logger.warning("No se pudo guardar track_cache en %s: %s", self._track_cache_path, exc)

    def get_taste_profile(self) -> dict[str, list[str]]:
        """Construye el perfil musical del usuario desde TIDAL.

        Incluye artistas favoritos, mezcla de favoritos recientes + 2 offsets aleatorios
        profundos para rescatar joyas olvidadas, muestra de 2-3 playlists y mixes/etiquetas.
        """
        self._ensure_authenticated()
        artists: list[str] = []
        secondary_artists: list[str] = []
        tracks: list[str] = []
        genres: list[str] = []

        # 1. Artistas favoritos
        try:
            fav_artists = list(self.session.user.favorites.artists(limit=100) or [])
            for art in fav_artists:
                name = str(getattr(art, "name", "") or "").strip()
                if name and name not in artists:
                    artists.append(name)
        except Exception as exc:
            logger.debug("No se pudieron leer artistas favoritos: %s", exc)

        # 2. Canciones favoritas: recientes + hasta 4 offsets aleatorios profundos (joyas olvidadas)
        try:
            recent_favs = list(self.session.user.favorites.tracks(limit=30, offset=0) or [])
            total_favs = 0
            try:
                total_favs = int(self.session.user.favorites.get_tracks_count() or 0)
            except Exception:
                total_favs = len(recent_favs)

            deep_tracks: list[Any] = []
            if total_favs > 45:
                max_offset = max(30, total_favs - 15)
                for _ in range(4):
                    rand_off = random.randint(30, max_offset)
                    try:
                        deep_tracks.extend(
                            self.session.user.favorites.tracks(limit=15, offset=rand_off) or []
                        )
                    except Exception:
                        break

            for raw_tr in recent_favs + deep_tracks:
                meta = self._extract_metadata(raw_tr)
                label = f"{meta.artist} - {meta.title}"
                if label not in tracks:
                    tracks.append(label)
                p_art = primary_artist_name(meta.artist)
                if p_art not in artists and p_art not in secondary_artists:
                    secondary_artists.append(p_art)
        except Exception as exc:
            logger.debug("No se pudieron leer tracks favoritos: %s", exc)

        # 3. Muestra aleatoria de hasta 5 playlists del usuario
        try:
            all_playlists = list(self.session.user.playlist_and_favorite_playlists() or [])
            if all_playlists:
                sample_pls = random.sample(all_playlists, min(5, len(all_playlists)))
                for pl in sample_pls:
                    pl_name = str(getattr(pl, "name", "") or "").strip()
                    if pl_name and pl_name not in genres:
                        genres.append(pl_name)
                    try:
                        pl_tracks = list(pl.tracks(limit=12) or [])
                        for raw_tr in pl_tracks:
                            meta = self._extract_metadata(raw_tr)
                            label = f"{meta.artist} - {meta.title}"
                            if label not in tracks:
                                tracks.append(label)
                            p_art = primary_artist_name(meta.artist)
                            if p_art not in secondary_artists and p_art not in artists:
                                secondary_artists.append(p_art)
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("No se pudieron muestrear playlists: %s", exc)

        # 4. Etiquetas desde My Mixes
        try:
            for mx in self.get_user_mixes()[:10]:
                tag = mx.subtitle or mx.title
                if tag and tag not in genres:
                    genres.append(tag)
        except Exception:
            pass

        return {
            "artists": artists,
            "secondary_artists": secondary_artists,
            "tracks": tracks,
            "genres": genres,
        }

    @staticmethod
    def sample_taste_profile(
        profile: dict[str, list[str]],
        *,
        is_vibe_change: bool = False,
        recent_artists: Iterable[str] = (),
        excluded_track_keys: Iterable[str] = (),
    ) -> dict[str, list[str]]:
        """Baraja listas para evitar sesgo de posición del LLM y filtra artistas/temas recientes."""
        blocked = {normalize_key(primary_artist_name(a)) for a in recent_artists}
        blocked_keys = {str(k) for k in excluded_track_keys if k}

        artists = [
            a for a in profile.get("artists", [])
            if normalize_key(primary_artist_name(a)) not in blocked
        ]
        secondary = [
            a for a in profile.get("secondary_artists", [])
            if normalize_key(primary_artist_name(a)) not in blocked
        ]
        tracks: list[str] = []
        for lbl in profile.get("tracks", []):
            txt = str(lbl or "").strip()
            if not txt:
                continue
            if " - " in txt:
                t_art, t_title = txt.split(" - ", 1)
                if normalize_key(primary_artist_name(t_art)) in blocked:
                    continue
                tkey = canonical_track_key(t_art, t_title)
                if tkey and tkey in blocked_keys:
                    continue
            tracks.append(txt)
        genres = list(profile.get("genres", []))

        random.shuffle(artists)
        random.shuffle(secondary)
        random.shuffle(tracks)
        random.shuffle(genres)

        if is_vibe_change:
            # En Cambiar Vibe rotamos géneros y artistas secundarios hacia adelante
            rotated_genres = genres[len(genres) // 2 :] + genres[: len(genres) // 2]
            return {
                "artists": secondary[:8],
                "secondary_artists": (secondary + artists)[:10],
                "tracks": tracks[:6],
                "genres": rotated_genres[:10],
            }

        return {
            "artists": artists[:12],
            "secondary_artists": secondary[:10],
            "tracks": tracks[:12],
            "genres": genres[:10],
        }

    def search_track_scored(
        self,
        artist: str,
        title: str,
        *,
        save_cache: bool = True,
    ) -> Optional[TrackMetadata]:
        """Busca un tema en TIDAL usando caché local validada y scoring estricto artista+título."""
        p_artist = primary_artist_name(artist)
        cache_key = f"{normalize_key(title)}|{normalize_key(p_artist)}"

        with self._cache_lock:
            raw_cached = self._track_cache.get(cache_key)
            cached = dict(raw_cached) if raw_cached is not None else None
        if cached is not None:
            if _is_valid_track_match(
                artist,
                title,
                str(cached.get("artist", "")),
                str(cached.get("title", "")),
            ):
                with self._cache_lock:
                    self._touch_track_cache_locked(cache_key)
                return TrackMetadata(
                    track_id=int(cached["track_id"]),
                    title=str(cached["title"]),
                    artist=str(cached["artist"]),
                    album=str(cached.get("album", "")),
                    duration=int(cached.get("duration", 0)),
                    cover_url=cached.get("cover_url"),
                    audio_quality=cached.get("audio_quality"),
                    explicit=bool(cached.get("explicit", False)),
                )
            with self._cache_lock:
                self._track_cache.pop(cache_key, None)
                self._track_cache_dirty = True

        clean_artist = _strip_feat_clause(artist).strip() or p_artist
        candidates = self.search_tracks(f"{clean_artist} {title}", limit=10)
        if not candidates and clean_artist.lower() != p_artist.lower():
            candidates = self.search_tracks(f"{p_artist} {title}", limit=8)
        if not candidates:
            candidates = self.search_tracks(f"{title} {p_artist}", limit=8)
        if not candidates:
            return None

        best = self._score_and_select_candidate(candidates, artist, title)
        if best is None:
            return None

        with self._cache_lock:
            self._track_cache[cache_key] = {
                "track_id": best.track_id,
                "title": best.title,
                "artist": best.artist,
                "album": best.album,
                "duration": best.duration,
                "cover_url": best.cover_url,
                "audio_quality": best.audio_quality,
                "explicit": best.explicit,
            }
            self._touch_track_cache_locked(cache_key)
            self._prune_track_cache_locked()
            self._track_cache_dirty = True
        if save_cache:
            self._save_track_cache()
        return best

    @staticmethod
    def _score_and_select_candidate(
        candidates: list[TrackMetadata],
        target_artist: str,
        target_title: str,
    ) -> Optional[TrackMetadata]:
        """Aplica scoring estricto artista+título y filtro anti-basura."""
        norm_title = _fold_tokens(target_title)
        wants_live = any(tok in norm_title for tok in ("live", "en vivo", "ao vivo", "unplugged"))

        best_track: Optional[TrackMetadata] = None
        best_score = -999.0

        for tr in candidates:
            art_score = _compute_artist_match_score(target_artist, tr.artist)
            title_score = _compute_title_match_score(target_title, tr.title)
            if art_score < 6.0 or title_score < 6.5:
                continue

            t_title = _fold_tokens(tr.title)
            t_album = _fold_tokens(tr.album)
            combined = f"{t_title} {t_album}"
            score = art_score + title_score

            # Penalización anti-basura
            for trash in _TRASH_KEYWORDS:
                trash_fold = _fold_tokens(trash)
                if trash_fold and trash_fold in combined and trash_fold not in norm_title:
                    score -= 25.0

            if not wants_live and any(tok in t_title for tok in ("live", "ao vivo", "en vivo")):
                score -= 7.0

            if "cover" in combined and "cover" not in norm_title:
                score -= 14.0

            if "remix" in combined and "remix" not in norm_title and "mix" not in norm_title:
                score -= 3.5

            # Bonus por fidelidad Hi-Res / Lossless y duración musical normal
            q_upper = (tr.audio_quality or "").upper()
            if "HI_RES" in q_upper:
                score += 1.5
            elif "LOSSLESS" in q_upper:
                score += 0.8
            if 60 <= tr.duration <= 600:
                score += 1.0

            if score > best_score:
                best_score = score
                best_track = tr

        # Exigir coincidencia fuerte conjunta de artista y título
        return best_track if best_score >= 12.0 else None

    def resolve_block_tracks(
        self,
        candidates: Iterable[tuple[str, str]],
        *,
        target_count: int = 5,
        excluded_track_ids: Iterable[str] = (),
        excluded_track_keys: Iterable[str] = (),
        recent_artists: Iterable[str] = (),
    ) -> list[TrackMetadata]:
        """Resuelve candidatos del LLM en TIDAL con filtrado estricto en 3 pasadas.

        - Pasada 1: excluye IDs y claves canónicas bloqueadas, exige artista único y evita recientes.
        - Pasada 2: si faltan temas, relaja artistas recientes manteniendo ID y clave canónica únicos.
        - Pasada 3: fallback final solo si no se resolvió ningún tema, manteniendo artista y clave únicos.
        """
        excluded_ids = {str(x) for x in excluded_track_ids}
        excluded_keys = {str(k) for k in excluded_track_keys if k}
        recent_art_set = {normalize_key(primary_artist_name(a)) for a in recent_artists}

        candidate_list = [(artist, title) for artist, title in candidates]
        resolved_candidates: list[Optional[TrackMetadata]] = []
        if len(candidate_list) > 1:
            with ThreadPoolExecutor(
                max_workers=min(4, len(candidate_list)),
                thread_name_prefix="TidalFast-Resolve",
            ) as pool:
                futures = [
                    pool.submit(self.search_track_scored, artist, title, save_cache=False)
                    for artist, title in candidate_list
                ]
                for idx, fut in enumerate(futures):
                    try:
                        resolved_candidates.append(fut.result())
                    except Exception as exc:
                        artist, title = candidate_list[idx]
                        logger.debug(
                            "Error resolviendo candidato '%s - %s': %s",
                            artist,
                            title,
                            exc,
                        )
                        resolved_candidates.append(None)
        elif len(candidate_list) == 1:
            artist, title = candidate_list[0]
            try:
                resolved_candidates.append(
                    self.search_track_scored(artist, title, save_cache=False)
                )
            except Exception as exc:
                logger.debug("Error resolviendo candidato '%s - %s': %s", artist, title, exc)

        with self._cache_lock:
            cache_dirty = self._track_cache_dirty
        if cache_dirty:
            self._save_track_cache()

        resolved_pool: list[TrackMetadata] = []
        seen_ids: set[str] = set()
        for tr in resolved_candidates:
            if tr is not None and str(tr.track_id) not in seen_ids:
                seen_ids.add(str(tr.track_id))
                resolved_pool.append(tr)

        chosen: list[TrackMetadata] = []
        used_ids: set[str] = set()
        used_track_keys: set[str] = set()
        used_artists: set[str] = set()

        # Pasada 1: estricta (sin IDs ni claves canónicas excluidas, sin artistas recientes, artista único)
        for tr in resolved_pool:
            if len(chosen) >= target_count:
                break
            tid = str(tr.track_id)
            tkey = canonical_track_key(tr.artist, tr.title)
            p_art = normalize_key(primary_artist_name(tr.artist))
            if tid in excluded_ids or tid in used_ids:
                continue
            if tkey and (tkey in excluded_keys or tkey in used_track_keys):
                continue
            if p_art in recent_art_set or p_art in used_artists:
                continue
            chosen.append(tr)
            used_ids.add(tid)
            if tkey:
                used_track_keys.add(tkey)
            used_artists.add(p_art)

        # Pasada 2: relaja artistas recientes manteniendo sin IDs/claves excluidas y artista único
        if len(chosen) < target_count:
            for tr in resolved_pool:
                if len(chosen) >= target_count:
                    break
                tid = str(tr.track_id)
                tkey = canonical_track_key(tr.artist, tr.title)
                p_art = normalize_key(primary_artist_name(tr.artist))
                if tid in excluded_ids or tid in used_ids or p_art in used_artists:
                    continue
                if tkey and (tkey in excluded_keys or tkey in used_track_keys):
                    continue
                chosen.append(tr)
                used_ids.add(tid)
                if tkey:
                    used_track_keys.add(tkey)
                used_artists.add(p_art)

        # Pasada 3: fallback solo si no se resolvió ningún tema, manteniendo artista y clave únicos
        if not chosen:
            for tr in resolved_pool:
                if len(chosen) >= target_count:
                    break
                tid = str(tr.track_id)
                tkey = canonical_track_key(tr.artist, tr.title)
                p_art = normalize_key(primary_artist_name(tr.artist))
                if tid in used_ids or p_art in used_artists:
                    continue
                if tkey and tkey in used_track_keys:
                    continue
                chosen.append(tr)
                used_ids.add(tid)
                if tkey:
                    used_track_keys.add(tkey)
                used_artists.add(p_art)

        return chosen
