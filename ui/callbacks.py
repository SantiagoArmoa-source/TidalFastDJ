"""Callbacks, presets de EQ y utilidades de formato compartidas."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    from tidal_engine import (
        AlbumSummary,
        ArtistSummary,
        MixSummary,
        PlaylistSummary,
        TrackMetadata,
    )

EQ_BAND_LABELS: tuple[str, ...] = ("60", "170", "310", "600", "1K", "3K", "6K", "12K", "14K", "16K")

EQ_PRESETS: dict[str, tuple[float, ...]] = {
    "FLAT": (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    "BASS": (6.0, 5.0, 3.5, 1.5, 0.0, 0.0, 0.5, 1.5, 2.0, 2.5),
    "ROCK": (4.5, 3.0, 1.0, -1.0, -0.5, 1.5, 3.5, 4.5, 4.0, 3.5),
    "VOCAL": (-1.5, -1.0, 0.5, 2.5, 4.0, 3.5, 2.0, 0.5, 0.0, -0.5),
}

MOOD_PLACEHOLDER: str = "Pide una vibra (rock 90s, synthwave, chill)..."
SEARCH_PLACEHOLDER: str = "¿Qué quieres reproducir? (Enter para buscar)"


@dataclass(slots=True)
class DesktopCallbacks:
    on_start_or_vibe: Callable[[], None]
    on_change_vibe: Callable[[], None]
    on_prev_track: Callable[[], None]
    on_play: Callable[[], None]
    on_pause: Callable[[], None]
    on_play_pause: Callable[[], None]
    on_stop: Callable[[], None]
    on_next_track: Callable[[], None]
    on_like: Callable[[], None]
    on_dislike: Callable[[], None]
    on_toggle_mute_dj: Callable[[], None]
    on_toggle_auto_dj: Callable[[], None]
    on_toggle_lock_vibe: Callable[[], None]
    on_test_voice: Callable[[], None]
    on_speak_now: Callable[[], None]
    on_mood_submit: Callable[[str], None]
    on_seek: Callable[[float], None]
    on_volume_change: Callable[[float], None]
    on_dj_volume_change: Callable[[float], None]
    on_voice_change: Callable[[str], None]
    on_quality_change: Callable[[str, bool], None]
    on_duck_volume_change: Callable[[float], None]
    on_tracks_per_block_change: Callable[[int], None]
    on_voice_rate_change: Callable[[str], None]
    on_playlist_jump: Callable[[int], None]
    on_eq_band_change: Callable[[int, float], None]
    on_eq_preset: Callable[[tuple[float, ...]], None]
    on_eq_toggle: Callable[[bool], None]
    on_load_home: Callable[[], None]
    on_load_collection: Callable[[str], None]
    on_search: Callable[[str], None]
    on_open_album: Callable[["AlbumSummary"], None]
    on_open_playlist: Callable[["PlaylistSummary"], None]
    on_open_mix: Callable[["MixSummary"], None]
    on_open_artist: Callable[["ArtistSummary"], None]
    on_play_track_from_list: Callable[["TrackMetadata", list["TrackMetadata"], str], None]
    on_minimize_to_tray: Callable[[], None]
    on_get_settings_snapshot: Callable[[], dict[str, Any]]
    on_close: Callable[[], None]
    on_skin_change: Optional[Callable[[str, str], None]] = None
    on_window_mode_change: Optional[Callable[[str], None]] = None
    on_reload_quality_toggle: Optional[Callable[[bool], None]] = None
    on_audio_device_change: Optional[Callable[[str], None]] = None
    on_wasapi_exclusive_toggle: Optional[Callable[[bool], None]] = None
    on_list_audio_devices: Optional[Callable[[], list[tuple[str, str]]]] = None
    on_refresh_home: Optional[Callable[[], None]] = None
    on_bg_opacity_change: Optional[Callable[[Optional[float]], None]] = None
    on_custom_voices_change: Optional[Callable[[list[dict[str, str]]], None]] = None
    on_credentials_saved: Optional[Callable[[str, str], None]] = None
    on_tidal_reconnect: Optional[Callable[[], None]] = None
    on_tidal_logout: Optional[Callable[[], None]] = None
    on_clear_runtime_caches: Optional[Callable[[str], None]] = None
    on_language_change: Optional[Callable[[str], None]] = None
    on_close_to_tray_change: Optional[Callable[[bool], None]] = None
    on_get_runtime_cache_stats: Optional[Callable[[], dict[str, Any]]] = None
    on_gemini_auto_fallback_change: Optional[Callable[[bool], None]] = None
    on_gemini_models_discovered: Optional[Callable[[list[str]], None]] = None
    on_queue_next: Optional[Callable[["TrackMetadata"], None]] = None
    on_queue_end: Optional[Callable[["TrackMetadata"], None]] = None
    on_queue_remove: Optional[Callable[[int], None]] = None
    on_queue_clear: Optional[Callable[[], None]] = None
    on_sleep_timer_change: Optional[Callable[[str], None]] = None
    on_sync_likes_change: Optional[Callable[[bool], None]] = None
    on_save_block_playlist: Optional[Callable[[], None]] = None
    on_dj_persona_change: Optional[Callable[[str], None]] = None
    on_dj_speech_frequency_change: Optional[Callable[[str], None]] = None
    on_get_memory_inspector: Optional[Callable[[Optional[str]], dict[str, Any]]] = None
    on_unblock_track: Optional[Callable[[str], int]] = None
    on_unblock_artist: Optional[Callable[[str], int]] = None
    on_export_memory_json: Optional[Callable[[str], str]] = None
    on_import_memory_json: Optional[Callable[[str], int]] = None
    on_replaygain_change: Optional[Callable[[str], None]] = None
    on_transition_fade_change: Optional[Callable[[int], None]] = None
    on_discord_rpc_toggle: Optional[Callable[[bool], None]] = None
    on_scrobble_listenbrainz_toggle: Optional[Callable[[bool], None]] = None
    on_scrobble_lastfm_toggle: Optional[Callable[[bool], None]] = None
    on_integrations_creds_saved: Optional[Callable[[dict[str, str]], None]] = None
    on_lyrics_panel_toggled: Optional[Callable[[bool], None]] = None
    on_visualizer_live_fft_change: Optional[Callable[[bool], None]] = None
    on_visualizer_gpu_shader_change: Optional[Callable[[bool], None]] = None


def _format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _clip(text: str, max_len: int) -> str:
    clean = (text or "").strip()
    return clean if len(clean) <= max_len else clean[: max_len - 1] + "…"
