"""Punto de entrada principal de TidalFast AI DJ (PySide6 / Qt 6).

Orquesta la interfaz de escritorio PySide6 con el backend de audio, TIDAL e IA
(`audio_engine`, `tidal_engine`, `dj_brain`, `dj_memory`, `dj_session`,
`voice_engine`, `user_prefs`, `skin_manager`, `config`).
"""

from __future__ import annotations

import ctypes
import logging
import platform
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from audio_engine import AudioEngine, MpvLibraryNotFoundError
from config import BASE_DIR, normalize_gemini_model, refresh_settings, save_env_setting, settings
from dj_brain import BrainConfigError, DJBrain
from dj_memory import DJMemory, primary_artist_name
from dj_session import CuratedBlock, DJSession
from i18n import set_language as i18n_set_language, tr
from integrations import IntegrationsManager
from loopback_spectrum import LoopbackSpectrumReader, stop_global_loopback
from lyrics_service import LyricsResult, LyricsService
from skin_manager import SkinManager
from tidal_engine import (
    AlbumSummary,
    ArtistSummary,
    MixSummary,
    PlaylistSummary,
    StreamInfo,
    TidalEngine,
    TrackMetadata,
)
from ui.callbacks import DesktopCallbacks
from ui_qt.main_window import TidalFastQtWindow
from user_prefs import UserPreferences
from voice_engine import VoiceEngine
from windows_media import WindowsMediaController

logger = logging.getLogger("tidalfast.qt.main")


def configure_logging(log_dir: Optional[Path] = None) -> Path:
    """Configura logs rotativos en `logs/tidalfast.log` y salida estándar si existe consola."""
    target_dir = Path(log_dir) if log_dir else (BASE_DIR / "logs")
    log_file = target_dir / "tidalfast.log"
    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers: list[logging.Handler] = []
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)
    except OSError:
        pass

    if sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        handlers.append(stream_handler)

    root_logger = logging.getLogger()
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass
    root_logger.setLevel(logging.INFO)
    for handler in handlers:
        root_logger.addHandler(handler)
    return log_file


def _format_quality_badge(stream_info: StreamInfo) -> str:
    quality = stream_info.audio_quality.upper()
    if stream_info.bit_depth and stream_info.sample_rate:
        khz = stream_info.sample_rate / 1000.0
        khz_str = f"{khz:.1f}".rstrip("0").rstrip(".")
        tier = "HR" if "HI_RES" in quality else "CD"
        return f"{stream_info.bit_depth}b/{khz_str}k {tier}"
    if "HI_RES" in quality:
        return "24b/192k HR"
    if "LOSSLESS" in quality:
        return "16b/44.1k CD"
    if "HIGH" in quality:
        return "320k ALTA"
    if "LOW" in quality:
        return "96k BAJA"
    return quality[:14]


class TidalFastQtApp:
    """Controlador principal de TidalFast AI DJ (PySide6)."""

    def __init__(self, app: QApplication) -> None:
        self.app = app
        self._closing: bool = False
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="TidalFast-QtNet")
        self._discovered_gemini_models: list[str] = []
        self.prefs = UserPreferences()
        i18n_set_language(getattr(self.prefs, "language", "es"))
        self._connection_status: str = tr("status.connecting_tidal")
        self._preferred_quality: str = self.prefs.audio_quality or settings.tidal_preferred_quality
        self._initial_auto_dj: bool = (
            self.prefs.auto_dj if self.prefs.auto_dj is not None else settings.has_gemini_config
        )

        self.audio = AudioEngine(
            initial_volume=self.prefs.music_volume,
            initial_voice_volume=self.prefs.dj_volume,
            initial_audio_device=self.prefs.audio_device,
            initial_wasapi_exclusive=self.prefs.wasapi_exclusive,
            initial_replaygain_mode=self.prefs.replaygain_mode,
        )
        if any(abs(g) > 0.01 for g in self.prefs.eq_gains):
            self.audio.set_eq_gains(tuple(self.prefs.eq_gains))
        self.audio.set_eq_enabled(self.prefs.eq_enabled)

        self.memory = DJMemory()
        self.voice = VoiceEngine(
            self.audio,
            voice_name=self.prefs.voice_name,
            rate=self.prefs.voice_rate,
            duck_volume=self.prefs.duck_volume,
        )
        self.voice.set_custom_voices(self.prefs.custom_voices)
        self.voice.set_muted(self.prefs.dj_muted)
        self._saving_playlist_lock = threading.Lock()
        self._saving_playlist = False
        self._active_track_meta: Optional[TrackMetadata] = None
        self._lyrics_panel_visible: bool = False
        self._lyrics_req_gen: int = 0
        self._stop_pending_until: float = 0.0
        self.windows_media = WindowsMediaController(on_command=self._handle_media_command)
        self.loopback = LoopbackSpectrumReader(bands=14)
        self.lyrics = LyricsService()
        self.integrations = IntegrationsManager(
            discord_enabled=bool(getattr(self.prefs, "discord_rpc_enabled", False)),
            listenbrainz_enabled=bool(getattr(self.prefs, "scrobble_listenbrainz_enabled", False)),
            lastfm_enabled=bool(getattr(self.prefs, "scrobble_lastfm_enabled", False)),
            credentials_getter=self._get_integration_credentials,
        )

        self.skin_manager = SkinManager()
        try:
            self.skin_manager.select_skin(self.prefs.skin_id)
        except Exception:
            pass
        if self.prefs.custom_bg_image and Path(self.prefs.custom_bg_image).is_file():
            try:
                self.skin_manager.set_custom_bg_image(self.prefs.custom_bg_image)
            except Exception:
                pass
        if self.prefs.bg_image_opacity is not None:
            try:
                self.skin_manager.set_bg_opacity(self.prefs.bg_image_opacity)
            except Exception:
                pass

        self.ui = TidalFastQtWindow(
            skin_manager=self.skin_manager,
            initial_voice=self.voice.voice_name,
            initial_quality=self._preferred_quality,
            initial_volume=self.prefs.music_volume,
            initial_dj_volume=self.prefs.dj_volume,
            initial_auto_dj=self._initial_auto_dj,
            initial_dj_muted=self.prefs.dj_muted,
            initial_eq_enabled=self.prefs.eq_enabled,
            initial_eq_gains=list(self.prefs.eq_gains),
            initial_reload_on_quality=self.prefs.reload_on_quality_change,
            initial_window_mode=self.prefs.window_mode,
            initial_audio_device=self.audio.audio_device,
            initial_wasapi_exclusive=self.audio.wasapi_exclusive,
            initial_replaygain_mode=self.audio.replaygain_mode,
            initial_transition_fade_ms=self.prefs.transition_fade_ms,
            initial_custom_voices=list(self.prefs.custom_voices),
            initial_language=getattr(self.prefs, "language", "es"),
            initial_close_to_tray=getattr(self.prefs, "close_to_tray", True),
            initial_visualizer_live_fft=bool(getattr(self.prefs, "visualizer_live_fft", True)),
            initial_visualizer_gpu_shader=bool(getattr(self.prefs, "visualizer_gpu_shader", False)),
            callbacks=DesktopCallbacks(
                on_start_or_vibe=self._handle_start_or_vibe,
                on_change_vibe=self._handle_change_vibe,
                on_prev_track=self._handle_prev_track,
                on_play=self._handle_play,
                on_pause=self._handle_pause,
                on_play_pause=self._handle_play_pause,
                on_stop=self._handle_stop,
                on_next_track=self._handle_next_track,
                on_like=self._handle_like,
                on_dislike=self._handle_dislike,
                on_toggle_mute_dj=self._handle_toggle_mute_dj,
                on_toggle_auto_dj=self._handle_toggle_auto_dj,
                on_toggle_lock_vibe=self._handle_toggle_lock_vibe,
                on_test_voice=self._handle_test_voice,
                on_speak_now=self._handle_speak_now,
                on_mood_submit=self._handle_mood_submit,
                on_seek=self._handle_seek,
                on_volume_change=self._handle_volume_change,
                on_dj_volume_change=self._handle_dj_volume_change,
                on_voice_change=self._handle_voice_change,
                on_quality_change=self._handle_quality_change,
                on_duck_volume_change=self._handle_duck_volume_change,
                on_tracks_per_block_change=self._handle_tracks_per_block_change,
                on_voice_rate_change=self._handle_voice_rate_change,
                on_playlist_jump=self._handle_playlist_jump,
                on_eq_band_change=self._handle_eq_band_change,
                on_eq_preset=self._handle_eq_preset,
                on_eq_toggle=self._handle_eq_toggle,
                on_load_home=self._handle_load_home,
                on_load_collection=self._handle_load_collection,
                on_search=self._handle_search,
                on_open_album=self._handle_open_album,
                on_open_playlist=self._handle_open_playlist,
                on_open_mix=self._handle_open_mix,
                on_open_artist=self._handle_open_artist,
                on_play_track_from_list=self._handle_play_track_from_list,
                on_minimize_to_tray=self.ui_minimize_stub,
                on_get_settings_snapshot=self._get_settings_snapshot,
                on_close=self._handle_close,
                on_skin_change=self._handle_skin_change,
                on_window_mode_change=self._handle_window_mode_change,
                on_reload_quality_toggle=self._handle_reload_quality_toggle,
                on_audio_device_change=self._handle_audio_device_change,
                on_wasapi_exclusive_toggle=self._handle_wasapi_exclusive_toggle,
                on_list_audio_devices=self._handle_list_audio_devices,
                on_refresh_home=self._handle_refresh_home,
                on_bg_opacity_change=self._handle_bg_opacity_change,
                on_custom_voices_change=self._handle_custom_voices_change,
                on_credentials_saved=self._handle_credentials_saved,
                on_tidal_reconnect=self._handle_tidal_reconnect,
                on_tidal_logout=self._handle_tidal_logout,
                on_clear_runtime_caches=self._handle_clear_runtime_caches,
                on_language_change=self._handle_language_change,
                on_close_to_tray_change=self._handle_close_to_tray_change,
                on_get_runtime_cache_stats=self._handle_get_runtime_cache_stats,
                on_gemini_auto_fallback_change=self._handle_gemini_auto_fallback_change,
                on_gemini_models_discovered=self._handle_gemini_models_discovered,
                on_queue_next=self._handle_queue_next,
                on_queue_end=self._handle_queue_end,
                on_queue_remove=self._handle_queue_remove,
                on_queue_clear=self._handle_queue_clear,
                on_sleep_timer_change=self._handle_sleep_timer_change,
                on_sync_likes_change=self._handle_sync_likes_change,
                on_save_block_playlist=self._handle_save_block_playlist,
                on_dj_persona_change=self._handle_dj_persona_change,
                on_dj_speech_frequency_change=self._handle_dj_speech_frequency_change,
                on_get_memory_inspector=self._handle_get_memory_inspector,
                on_unblock_track=self._handle_unblock_track,
                on_unblock_artist=self._handle_unblock_artist,
                on_export_memory_json=self._handle_export_memory_json,
                on_import_memory_json=self._handle_import_memory_json,
                on_replaygain_change=self._handle_replaygain_change,
                on_transition_fade_change=self._handle_transition_fade_change,
                on_discord_rpc_toggle=self._handle_discord_rpc_toggle,
                on_scrobble_listenbrainz_toggle=self._handle_scrobble_lb_toggle,
                on_scrobble_lastfm_toggle=self._handle_scrobble_lfm_toggle,
                on_integrations_creds_saved=self._handle_integrations_creds_saved,
                on_lyrics_panel_toggled=self._handle_lyrics_panel_toggled,
                on_visualizer_live_fft_change=self._handle_visualizer_live_fft_change,
                on_visualizer_gpu_shader_change=self._handle_visualizer_gpu_shader_change,
            ),
        )

        self.ui.dj_console.stage.set_spectrum_provider(self._read_live_spectrum)
        self.ui.set_stats(self.memory.get_stats())
        self.ui.show()
        try:
            self.windows_media.attach(int(self.ui.winId()))
        except Exception:
            logger.debug("No se pudo adjuntar Windows SMTC al iniciar", exc_info=True)

        self.tidal: Optional[TidalEngine] = None
        self.brain: Optional[DJBrain] = None
        self.session: Optional[DJSession] = None

        self._pool.submit(self._bootstrap_async)
        self._poll_timer = QTimer(self.ui)
        self._poll_timer.setInterval(250)
        self._poll_timer.timeout.connect(self._poll_audio_status)
        self._poll_timer.start()
        self.app.aboutToQuit.connect(self._handle_close)

    def ui_minimize_stub(self) -> None:
        self.ui._on_minimize_clicked()

    def _bootstrap_async(self) -> None:
        try:
            self.ui.set_dj_state("thinking", tr("status.connecting_tidal"))
            tidal = TidalEngine(preferred_quality=self._preferred_quality)

            def _on_auth_url(url: str, _expires: int) -> None:
                self.ui.set_dj_state("thinking", tr("status.authorize_tidal"))
                self.ui.show_center_message(tr("status.authorize_tidal_msg", url=url))
                try:
                    webbrowser.open(url)
                except Exception:
                    pass

            tidal.authenticate(on_auth_url=_on_auth_url)
            self.tidal = tidal
            if self._closing:
                return

            self._pool.submit(self._load_sidebar_playlists_async)
            self._pool.submit(self._load_home_sections_async)

            if settings.has_gemini_config:
                self.brain = DJBrain(
                    self.memory,
                    auto_fallback=getattr(self.prefs, "gemini_auto_fallback", True),
                    available_models=self._discovered_gemini_models or None,
                    language=getattr(self.prefs, "language", "es"),
                )
                auto_dj_default = self._initial_auto_dj
            else:
                self.brain = None
                auto_dj_default = False

            self.session = DJSession(
                tidal=tidal,
                audio=self.audio,
                memory=self.memory,
                brain=self.brain,
                voice=self.voice,
                tracks_per_block=self.prefs.tracks_per_block,
                auto_dj=auto_dj_default,
                sync_likes_to_tidal=bool(getattr(self.prefs, "sync_likes_to_tidal", False)),
                dj_persona=getattr(self.prefs, "dj_persona", "warm_fm"),
                dj_speech_frequency=getattr(self.prefs, "dj_speech_frequency", "per_block"),
                transition_fade_ms=int(getattr(self.prefs, "transition_fade_ms", 0)),
                on_state_change=self._on_session_state,
                on_block_change=self._on_session_block,
                on_track_change=self._on_session_track,
                on_stats_change=self.ui.set_stats,
                on_script_change=self.ui.set_script,
                on_auto_dj_change=self._on_session_auto_dj,
                on_queue_change=self.ui.set_queue_state,
                on_sleep_timer_change=self.ui.set_sleep_timer_state,
            )
            self.ui.set_auto_dj(auto_dj_default)

            if self.brain is not None:
                eff_lbl = self.brain.effective_model_label()
                self._connection_status = tr("status.conn_gemini", model=eff_lbl)
                self.ui.set_ai_model_label(eff_lbl)
                self.ui.set_dj_state("idle", tr("status.ready_dj"))
            else:
                self._connection_status = tr("status.conn_player")
                self.ui.set_ai_model_label("")
                self.ui.set_dj_state("idle", tr("status.ready_player"))
        except BrainConfigError as exc:
            self._connection_status = tr("status.conn_gemini_err")
            self.ui.set_dj_state("error", str(exc))
        except Exception as exc:
            logger.error("Error de arranque Qt: %s", exc)
            self._connection_status = f"Error: {exc}"
            self.ui.set_dj_state("error", f"Error: {exc}")
            self.ui.show_center_message(tr("status.err_connect", error=exc))

    def _load_sidebar_playlists_async(self) -> None:
        if self._closing or self.tidal is None:
            return
        try:
            playlists = self.tidal.get_user_playlists(limit=35)
            if not self._closing:
                self.ui.set_sidebar_playlists(playlists)
        except Exception as exc:
            logger.warning("No se pudieron cargar las playlists del sidebar: %s", exc)

    def _load_home_sections_async(self, *, force_refresh: bool = False) -> None:
        if self._closing or self.tidal is None:
            return
        try:
            sections = self.tidal.get_home_sections(force_refresh=force_refresh)
            if not self._closing:
                self.ui.set_home_sections(sections)
        except Exception as exc:
            logger.warning("No se pudo cargar la pantalla de Inicio: %s", exc)
            if not self._closing:
                self.ui.show_center_message(tr("status.err_home", error=exc))

    def _on_session_state(self, state: str, message: str) -> None:
        self.ui.set_dj_state(state, message)
        if self.brain is not None:
            eff_lbl = self.brain.effective_model_label()
            self._connection_status = tr("status.conn_gemini", model=eff_lbl)
            self.ui.set_ai_model_label(eff_lbl)

    def _on_session_auto_dj(self, enabled: bool) -> None:
        self._initial_auto_dj = bool(enabled)
        self.prefs.update(auto_dj=bool(enabled), immediate=True)
        self.ui.set_auto_dj(bool(enabled))

    def _on_session_block(self, block: CuratedBlock, active_index: int) -> None:
        rows = [f"{t.artist} — {t.title}  ({t.duration_formatted})" for t in block.tracks]
        self.ui.set_block_playlist(rows, active_index, block.vibe_tag)

    def _on_session_track(self, stream_info: StreamInfo, _index: int, _total: int) -> None:
        meta = stream_info.metadata
        tag = self.session.current_block.vibe_tag if (self.session and self.session.current_block) else "LIVE"
        self.ui.set_track_info(
            meta.artist,
            meta.title,
            _format_quality_badge(stream_info),
            tag,
            artist_id=meta.artist_id,
            artists=meta.artists,
        )
        self.ui.set_cover_url(meta.cover_url)
        self._notify_track_started(meta)

    def _handle_start_or_vibe(self) -> None:
        if self._closing or self.session is None:
            return
        sess = self.session
        if sess.state == "idle" or sess.current_block is None:
            self._pool.submit(sess.start_dj)
        else:
            self._pool.submit(sess.change_vibe)

    def _handle_change_vibe(self) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.change_vibe)

    def _handle_prev_track(self) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.prev_track)

    def _handle_play(self) -> None:
        if self._closing:
            return
        self._stop_pending_until = 0.0
        if self.session is not None:
            self._pool.submit(self.session.resume_playback)
            return
        st = self.audio.get_status()
        if st["paused"]:
            self.audio.resume()

    def _reset_loopback(self) -> None:
        loopback = getattr(self, "loopback", None)
        if loopback is not None:
            loopback.stop()
            loopback.reset_failure()

    def _stop_loopback(self) -> None:
        loopback = getattr(self, "loopback", None)
        if loopback is not None:
            loopback.stop()

    def _handle_pause(self) -> None:
        if self._closing:
            return
        self._stop_loopback()
        if self.session is not None:
            self._pool.submit(self.session.pause_playback)
            return
        st = self.audio.get_status()
        if not st["idle"] and not st["paused"]:
            self.audio.pause()
            self.ui.set_dj_state("paused", tr("status.paused"))

    def _handle_play_pause(self) -> None:
        if self._closing:
            return
        self._stop_pending_until = 0.0
        if self.session is not None:
            self._pool.submit(self.session.play_pause)
        else:
            self.audio.toggle_pause()

    def _handle_stop(self) -> None:
        if self._closing:
            return
        if self.session is not None:
            self._pool.submit(self.session.stop_session)
            self.ui.set_block_playlist([], -1, "STANDBY")
            self.ui.set_cover_url(None)
        else:
            self.audio.stop_music()
        self._active_track_meta = None
        self._stop_pending_until = time.monotonic() + 2.0
        self._stop_loopback()
        self.windows_media.set_playback_state("stopped")
        self.integrations.on_stopped()
        if self._lyrics_panel_visible:
            self.ui.set_lyrics_status("lyrics.idle", "", "")

    def _handle_next_track(self) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.next_track)

    def _handle_like(self) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.like_current_track)

    def _handle_dislike(self) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.dislike_current_track)

    def _handle_toggle_mute_dj(self) -> None:
        if self._closing:
            return
        muted = self.voice.set_muted(not self.voice.muted)
        self.prefs.update(dj_muted=muted, immediate=True)
        self.ui.set_dj_muted(muted)

    def _handle_toggle_auto_dj(self) -> None:
        if self._closing:
            return
        if self.session is not None:
            enabled = self.session.toggle_auto_dj()
        else:
            enabled = not self._initial_auto_dj
        self._initial_auto_dj = enabled
        self.prefs.update(auto_dj=enabled, immediate=True)
        self.ui.set_auto_dj(enabled)

    def _handle_toggle_lock_vibe(self) -> None:
        if self._closing or self.session is None:
            return
        locked = self.session.toggle_vibe_lock()
        self.ui.set_vibe_locked(locked)

    def _handle_test_voice(self) -> None:
        if self._closing:
            return

        def _task() -> None:
            self.ui.set_speak_busy(True)
            try:
                self.voice.test_voice()
            except Exception as exc:
                self.ui.set_dj_state("error", tr("status.err_test_voice", error=exc))
            finally:
                self.ui.set_speak_busy(False)

        self._pool.submit(_task)

    def _handle_speak_now(self) -> None:
        if self._closing or self.session is None:
            return
        sess = self.session

        def _task() -> None:
            self.ui.set_speak_busy(True)
            try:
                sess.speak_now()
            finally:
                self.ui.set_speak_busy(False)

        self._pool.submit(_task)

    def _handle_mood_submit(self, prompt: str) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.submit_prompt, prompt)

    def _handle_playlist_jump(self, index: int) -> None:
        if self._closing or self.session is None:
            return
        self._pool.submit(self.session.jump_to_block_index, index)

    def _handle_seek(self, seconds: float) -> None:
        if not self._closing:
            try:
                self.audio.seek(seconds)
            except Exception:
                pass

    def _handle_volume_change(self, vol: float) -> None:
        if not self._closing:
            try:
                self.audio.set_volume(vol)
                self.prefs.update(music_volume=vol, immediate=False)
            except Exception:
                pass

    def _handle_dj_volume_change(self, vol: float) -> None:
        if not self._closing:
            try:
                self.audio.set_voice_volume(vol)
                self.prefs.update(dj_volume=vol, immediate=False)
            except Exception:
                pass

    def _handle_voice_change(self, voice_id: str) -> None:
        if self._closing:
            return
        self.voice.set_voice(voice_id)
        self.prefs.update(voice_name=self.voice.voice_name, immediate=True)
        if self.session is not None:
            self.session.invalidate_prefetch()
        self.ui.set_dj_state(
            self.session.state if self.session else "idle",
            tr("status.voice_set", name=self.voice.short_dj_name),
        )

    def _handle_quality_change(self, quality_id: str, reload_current: bool) -> None:
        if self._closing:
            return
        norm = (quality_id or "HI_RES_LOSSLESS").strip().upper()
        self._preferred_quality = norm
        save_env_setting("TIDAL_PREFERRED_QUALITY", norm)
        self.prefs.update(audio_quality=norm, reload_on_quality_change=reload_current, immediate=True)

        if self.session is not None:
            self._pool.submit(self.session.set_audio_quality, norm, reload_current=reload_current)
        elif self.tidal is not None:
            self._pool.submit(self.tidal.set_preferred_quality, norm, persist=True)
            self.ui.set_dj_state("idle", tr("status.quality_set", quality=norm))
        else:
            self.ui.set_dj_state("thinking", tr("status.quality_saved", quality=norm))

    def _handle_duck_volume_change(self, val: float) -> None:
        self.voice.set_duck_volume(val)
        self.prefs.update(duck_volume=val, immediate=False)

    def _handle_tracks_per_block_change(self, count: int) -> None:
        self.prefs.update(tracks_per_block=count, immediate=True)
        if self.session is not None:
            self.session.set_tracks_per_block(count)

    def _handle_dj_persona_change(self, persona: str) -> None:
        self.prefs.update(dj_persona=persona, immediate=True)
        if self.session is not None:
            self.session.set_dj_persona(persona)

    def _handle_dj_speech_frequency_change(self, frequency: str) -> None:
        self.prefs.update(dj_speech_frequency=frequency, immediate=True)
        if self.session is not None:
            self.session.set_dj_speech_frequency(frequency)

    def _handle_get_memory_inspector(self, slot: Optional[str]) -> dict[str, Any]:
        return {
            "summary": self.memory.get_slot_summary(slot),
            "cooldowns": self.memory.get_active_cooldowns(),
        }

    def _handle_unblock_track(self, track_id: str) -> int:
        deleted = self.memory.unblock_track(track_id)
        self.ui.set_stats(self.memory.get_stats())
        return deleted

    def _handle_unblock_artist(self, artist_name: str) -> int:
        deleted = self.memory.unblock_artist(artist_name)
        self.ui.set_stats(self.memory.get_stats())
        return deleted

    def _handle_export_memory_json(self, target_path: str) -> str:
        return str(self.memory.export_json(target_path))

    def _handle_import_memory_json(self, source_path: str) -> int:
        dropped = self.memory.import_json(source_path)
        self.ui.set_stats(self.memory.get_stats())
        return dropped

    def _handle_voice_rate_change(self, rate: str) -> None:
        self.voice.set_rate(rate)
        self.prefs.update(voice_rate=rate, immediate=True)

    def _handle_skin_change(self, skin_id: str, custom_bg: str) -> None:
        self.prefs.update(skin_id=skin_id, custom_bg_image=custom_bg, immediate=True)

    def _handle_bg_opacity_change(self, opacity: Optional[float]) -> None:
        self.prefs.update(bg_image_opacity=opacity, immediate=False)

    def _handle_custom_voices_change(self, voices: list[dict[str, str]]) -> None:
        self.voice.set_custom_voices(voices)
        self.prefs.update(custom_voices=voices, immediate=True)

    def _handle_credentials_saved(self, api_key: str, model: str) -> None:
        refresh_settings()
        if settings.has_gemini_config:
            try:
                self.brain = DJBrain(
                    self.memory,
                    api_key=api_key or settings.gemini_api_key,
                    primary_model=normalize_gemini_model(model or settings.gemini_model),
                    auto_fallback=getattr(self.prefs, "gemini_auto_fallback", True),
                    available_models=self._discovered_gemini_models or None,
                    language=getattr(self.prefs, "language", "es"),
                )
                if self.session is not None:
                    self.session.brain = self.brain
                    self.session.invalidate_prefetch()
                eff_lbl = self.brain.effective_model_label()
                self._connection_status = tr("status.conn_gemini", model=eff_lbl)
                self.ui.set_ai_model_label(eff_lbl)
            except Exception as exc:
                self._connection_status = f"Error Gemini: {exc}"
        else:
            self.brain = None
            if self.session is not None:
                self.session.brain = None
            self._connection_status = tr("status.conn_player")
            self.ui.set_ai_model_label("")

    def _handle_gemini_auto_fallback_change(self, enabled: bool) -> None:
        self.prefs.update(gemini_auto_fallback=bool(enabled), immediate=True)
        if self.brain is not None:
            self.brain.set_auto_fallback(bool(enabled))

    def _handle_gemini_models_discovered(self, models: list[str]) -> None:
        self._discovered_gemini_models = list(models)
        if self.brain is not None:
            self.brain.set_available_models(models)
            eff_lbl = self.brain.effective_model_label()
            self._connection_status = tr("status.conn_gemini", model=eff_lbl)
            self.ui.set_ai_model_label(eff_lbl)

    def _handle_language_change(self, lang: str) -> None:
        norm = i18n_set_language(lang)
        self.prefs.update(language=norm, immediate=True)
        if self.brain is not None:
            self.brain.set_language(norm)
        if self.session is not None:
            self.session.invalidate_prefetch()
        if self.brain is not None:
            self._connection_status = tr("status.conn_gemini", model=self.brain.effective_model_label())
        elif self.tidal is not None:
            self._connection_status = tr("status.conn_player")

    def _handle_tidal_reconnect(self) -> None:
        if self._closing:
            return
        self._pool.submit(self._bootstrap_async)

    def _handle_tidal_logout(self) -> None:
        if self._closing:
            return
        if self.tidal is not None:
            self.tidal.logout()
        self._connection_status = tr("status.conn_logged_out")
        self.ui.set_dj_state("idle", tr("status.conn_logged_out"))

    def _handle_clear_runtime_caches(self, key: str) -> None:
        if key in ("covers", "all"):
            self.ui.covers.clear_memory()
        if key in ("tracks", "all") and self.tidal is not None:
            self.tidal.clear_track_cache_memory()
            self.tidal.clear_nav_cache()
        if key in ("preload", "all") and self.session is not None:
            self.session.clear_preload_cache()

    def _handle_get_runtime_cache_stats(self) -> dict[str, Any]:
        tracks_mem = self.tidal.cache_memory_entries() if self.tidal is not None else 0
        preload = self.session.get_preload_stats() if self.session is not None else {
            "state": "idle",
            "size_bytes": 0,
            "track_id": None,
            "title": "",
            "artist": "",
        }
        return {
            "tracks_memory_count": tracks_mem,
            "preload": preload,
        }

    def _handle_close_to_tray_change(self, enabled: bool) -> None:
        self.prefs.update(close_to_tray=bool(enabled), immediate=True)

    def _read_live_spectrum(self, bands: int) -> Optional[list[float]]:
        if (
            self._closing
            or not bool(getattr(self.prefs, "visualizer_live_fft", True))
            or not self.ui.isVisible()
            or self.ui.isMinimized()
        ):
            self.loopback.stop()
            return None
        return self.loopback.read_bands(bands)

    def _handle_visualizer_live_fft_change(self, enabled: bool) -> None:
        flag = bool(enabled)
        self.prefs.update(visualizer_live_fft=flag, immediate=True)
        if not flag:
            self.loopback.stop()
        else:
            self.loopback.reset_failure()

    def _handle_visualizer_gpu_shader_change(self, enabled: bool) -> None:
        self.prefs.update(visualizer_gpu_shader=bool(enabled), immediate=True)

    def _handle_window_mode_change(self, mode: str) -> None:
        self.prefs.update(window_mode=mode, immediate=True)

    def _handle_reload_quality_toggle(self, reload_enabled: bool) -> None:
        self.prefs.update(reload_on_quality_change=reload_enabled, immediate=True)

    def _handle_list_audio_devices(self) -> list[tuple[str, str]]:
        try:
            return self.audio.list_audio_devices()
        except Exception:
            return [("auto", tr("bar.wasapi_auto"))]

    def _save_active_device_profile(self, *, immediate: bool = False) -> None:
        self.prefs.save_device_profile(
            self.audio.audio_device,
            eq_enabled=self.audio.eq_enabled,
            eq_gains=self.audio.eq_gains,
            wasapi_exclusive=self.audio.wasapi_exclusive,
            replaygain_mode=self.audio.replaygain_mode,
            immediate=immediate,
        )

    def _handle_audio_device_change(self, device_id: str) -> None:
        if self._closing:
            return
        try:
            prev_device = self.audio.audio_device
            # Guardar perfil del dispositivo saliente antes de cambiar
            self.prefs.save_device_profile(
                prev_device,
                eq_enabled=self.audio.eq_enabled,
                eq_gains=self.audio.eq_gains,
                wasapi_exclusive=self.audio.wasapi_exclusive,
                replaygain_mode=self.audio.replaygain_mode,
                immediate=False,
            )
            resolved = self.audio.set_audio_device(device_id)
            self._reset_loopback()
            profile = self.prefs.get_device_profile(resolved) if resolved != prev_device else None
            if profile is not None:
                # Orden seguro: wasapi_exclusive -> replaygain_mode -> eq_gains -> eq_enabled
                if "wasapi_exclusive" in profile:
                    self.audio.set_wasapi_exclusive(bool(profile["wasapi_exclusive"]))
                if "replaygain_mode" in profile:
                    self.audio.set_replaygain_mode(str(profile["replaygain_mode"]))
                if "eq_gains" in profile:
                    self.audio.set_eq_gains(tuple(profile["eq_gains"]))
                if "eq_enabled" in profile:
                    self.audio.set_eq_enabled(bool(profile["eq_enabled"]))
            else:
                # Primera visita: conservar valores actuales y registrarlos como perfil inicial
                self.prefs.save_device_profile(
                    resolved,
                    eq_enabled=self.audio.eq_enabled,
                    eq_gains=self.audio.eq_gains,
                    wasapi_exclusive=self.audio.wasapi_exclusive,
                    replaygain_mode=self.audio.replaygain_mode,
                    immediate=False,
                )

            self.prefs.update(
                audio_device=resolved,
                wasapi_exclusive=self.audio.wasapi_exclusive,
                replaygain_mode=self.audio.replaygain_mode,
                eq_enabled=self.audio.eq_enabled,
                eq_gains=list(self.audio.eq_gains),
                immediate=True,
            )
            label = self.audio.get_audio_device_label(resolved)
            self.ui.set_audio_output_state(resolved, self.audio.wasapi_exclusive)
            self.ui.set_audio_profile_state(
                self.audio.replaygain_mode,
                self.audio.eq_enabled,
                list(self.audio.eq_gains),
            )
            self.ui.set_dj_state(
                self.session.state if self.session else "idle",
                tr("status.output_set", label=label[:34]),
            )
        except Exception as exc:
            self.ui.set_dj_state("error", f"Error: {exc}")

    def _handle_wasapi_exclusive_toggle(self, enabled: bool) -> None:
        if self._closing:
            return
        try:
            state = self.audio.set_wasapi_exclusive(enabled)
            self._reset_loopback()
            self.prefs.update(wasapi_exclusive=state, immediate=True)
            self._save_active_device_profile(immediate=True)
            self.ui.set_audio_output_state(self.audio.audio_device, state)
            if state and self.audio.replaygain_mode != "off":
                msg = tr("status.replaygain_bypassed")
            else:
                msg = tr("status.wasapi_excl_on") if state else tr("status.wasapi_shared_on")
            self.ui.set_dj_state(self.session.state if self.session else "idle", msg)
        except Exception as exc:
            self.ui.set_dj_state("error", f"Error WASAPI: {exc}")

    def _handle_replaygain_change(self, mode: str) -> None:
        if self._closing:
            return
        try:
            applied = self.audio.set_replaygain_mode(mode)
            self.prefs.update(replaygain_mode=applied, immediate=True)
            self._save_active_device_profile(immediate=True)
            self.ui.set_audio_profile_state(applied, self.audio.eq_enabled, list(self.audio.eq_gains))
            msg = (
                tr("status.replaygain_bypassed")
                if self.audio.replaygain_bypassed
                else tr("status.replaygain_set", mode=applied)
            )
            self.ui.set_dj_state(self.session.state if self.session else "idle", msg)
        except Exception as exc:
            self.ui.set_dj_state("error", f"Error ReplayGain: {exc}")

    def _handle_transition_fade_change(self, fade_ms: int) -> None:
        if self._closing:
            return
        self.prefs.update(transition_fade_ms=int(fade_ms), immediate=True)
        applied = self.prefs.transition_fade_ms
        if self.session is not None:
            applied = self.session.set_transition_fade_ms(applied)
        self.ui.set_dj_state(
            self.session.state if self.session else "idle",
            tr("status.transition_fade_set", ms=applied),
        )

    def _handle_eq_band_change(self, band: int, gain: float) -> None:
        if not self._closing:
            try:
                self.audio.set_eq_band(band, gain)
                gains = list(self.prefs.eq_gains)
                if 0 <= band < len(gains):
                    gains[band] = round(float(gain), 1)
                    self.prefs.update(eq_gains=gains, immediate=False)
                    self._save_active_device_profile(immediate=False)
            except Exception:
                pass

    def _handle_eq_preset(self, gains: tuple[float, ...]) -> None:
        if not self._closing:
            try:
                self.audio.set_eq_gains(gains)
                self.prefs.update(eq_gains=list(gains), immediate=True)
                self._save_active_device_profile(immediate=True)
            except Exception:
                pass

    def _handle_eq_toggle(self, enabled: bool) -> None:
        if not self._closing:
            try:
                self.audio.set_eq_enabled(enabled)
                self.prefs.update(eq_enabled=enabled, immediate=True)
                self._save_active_device_profile(immediate=True)
            except Exception:
                pass

    def _get_settings_snapshot(self) -> dict[str, Any]:
        return {
            "stats": self.memory.get_stats(),
            "connection_status": self._connection_status,
            "tidal_account": self.tidal.account_label() if self.tidal is not None else self._connection_status,
            "gemini_api_key": settings.gemini_api_key,
            "gemini_model": settings.gemini_model,
            "gemini_auto_fallback": getattr(self.prefs, "gemini_auto_fallback", True),
            "gemini_effective_model": self.brain.effective_model_label() if self.brain is not None else "",
            "voice_name": self.voice.voice_name,
            "voice_rate": self.voice.rate,
            "duck_volume": self.voice.duck_volume,
            "tracks_per_block": self.session.tracks_per_block if self.session else self.prefs.tracks_per_block,
            "audio_quality": self.tidal.preferred_quality_name if self.tidal else self._preferred_quality,
            "audio_device": self.audio.audio_device,
            "wasapi_exclusive": self.audio.wasapi_exclusive,
            "replaygain_mode": self.audio.replaygain_mode,
            "transition_fade_ms": int(self.prefs.transition_fade_ms),
            "device_profiles": dict(self.prefs.device_profiles),
            "bg_image_opacity": self.prefs.bg_image_opacity,
            "custom_voices": list(self.prefs.custom_voices),
            "eq_enabled": self.prefs.eq_enabled,
            "eq_gains": list(self.prefs.eq_gains),
            "language": getattr(self.prefs, "language", "es"),
            "close_to_tray": getattr(self.prefs, "close_to_tray", True),
            "visualizer_live_fft": bool(getattr(self.prefs, "visualizer_live_fft", True)),
            "visualizer_gpu_shader": bool(getattr(self.prefs, "visualizer_gpu_shader", False)),
            "sync_likes_to_tidal": bool(getattr(self.prefs, "sync_likes_to_tidal", False)),
            "dj_persona": getattr(self.prefs, "dj_persona", "warm_fm"),
            "dj_speech_frequency": getattr(self.prefs, "dj_speech_frequency", "per_block"),
            "discord_rpc_enabled": bool(getattr(self.prefs, "discord_rpc_enabled", False)),
            "scrobble_listenbrainz_enabled": bool(getattr(self.prefs, "scrobble_listenbrainz_enabled", False)),
            "scrobble_lastfm_enabled": bool(getattr(self.prefs, "scrobble_lastfm_enabled", False)),
            "discord_client_id": settings.discord_client_id,
            "listenbrainz_token": settings.listenbrainz_token,
            "lastfm_api_key": settings.lastfm_api_key,
            "lastfm_api_secret": settings.lastfm_api_secret,
            "lastfm_session_key": settings.lastfm_session_key,
        }

    def _get_integration_credentials(self) -> dict[str, str]:
        return {
            "discord_client_id": settings.discord_client_id,
            "listenbrainz_token": settings.listenbrainz_token,
            "lastfm_api_key": settings.lastfm_api_key,
            "lastfm_api_secret": settings.lastfm_api_secret,
            "lastfm_session_key": settings.lastfm_session_key,
        }

    def _handle_media_command(self, cmd: str) -> None:
        if self._closing:
            return
        dispatch = {
            "play": self._handle_play,
            "pause": self._handle_pause,
            "play_pause": self._handle_play_pause,
            "next": self._handle_next_track,
            "previous": self._handle_prev_track,
            "stop": self._handle_stop,
        }
        handler = dispatch.get(cmd)
        if handler is not None:
            handler()

    def _notify_track_started(self, meta: TrackMetadata) -> None:
        self._active_track_meta = meta
        self._stop_pending_until = 0.0
        self.windows_media.set_metadata(
            title=meta.title,
            artist=meta.artist,
            album=meta.album or "",
            cover_url=meta.cover_url,
        )
        self.windows_media.set_playback_state("playing")
        self.windows_media.set_timeline(0.0, float(meta.duration or 0.0), force=True)
        self.integrations.on_track_started(
            artist=meta.artist,
            title=meta.title,
            album=meta.album or "",
            duration_sec=float(meta.duration or 0.0),
        )
        if self._lyrics_panel_visible:
            self._request_lyrics_for(meta)

    def _request_lyrics_for(self, meta: TrackMetadata) -> None:
        self._lyrics_req_gen += 1
        gen = self._lyrics_req_gen
        self.ui.set_lyrics_status("lyrics.loading", meta.artist, meta.title)

        def _on_ready(res: LyricsResult) -> None:
            if not self._closing and self._lyrics_panel_visible and gen == self._lyrics_req_gen:
                self.ui.set_lyrics_result(res, meta.artist, meta.title)

        self.lyrics.fetch_async(
            artist=meta.artist,
            title=meta.title,
            album=meta.album or "",
            duration_sec=float(meta.duration or 0.0),
            callback=_on_ready,
        )

    def _handle_lyrics_panel_toggled(self, visible: bool) -> None:
        self._lyrics_panel_visible = bool(visible)
        if not self._lyrics_panel_visible:
            return
        meta = self._active_track_meta
        if meta is not None:
            self._request_lyrics_for(meta)
        else:
            self.ui.set_lyrics_status("lyrics.idle", "", "")

    def _handle_discord_rpc_toggle(self, enabled: bool) -> None:
        if self._closing:
            return
        flag = bool(enabled)
        self.prefs.update(discord_rpc_enabled=flag, immediate=True)
        self.integrations.set_enabled(discord_rpc_enabled=flag)

    def _handle_scrobble_lb_toggle(self, enabled: bool) -> None:
        if self._closing:
            return
        flag = bool(enabled)
        self.prefs.update(scrobble_listenbrainz_enabled=flag, immediate=True)
        self.integrations.set_enabled(scrobble_listenbrainz_enabled=flag)

    def _handle_scrobble_lfm_toggle(self, enabled: bool) -> None:
        if self._closing:
            return
        flag = bool(enabled)
        self.prefs.update(scrobble_lastfm_enabled=flag, immediate=True)
        self.integrations.set_enabled(scrobble_lastfm_enabled=flag)

    def _handle_integrations_creds_saved(self, _status_map: dict[str, str]) -> None:
        if self._closing:
            return
        refresh_settings()

    def _handle_load_home(self) -> None:
        if self._closing:
            return
        if self.tidal is None:
            self.ui.show_center_message(tr("status.connecting_tidal"))
            return
        self._pool.submit(self._load_home_sections_async)

    def _handle_refresh_home(self) -> None:
        if self._closing:
            return
        if self.tidal is None:
            self.ui.show_center_message(tr("status.connecting_tidal"))
            return
        self._pool.submit(self._load_home_sections_async, force_refresh=True)

    def _handle_load_collection(self, tab_id: str) -> None:
        if self._closing:
            return
        if self.tidal is None:
            self.ui.show_center_message(tr("status.waiting_tidal"))
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                if tab_id == "favorites":
                    tracks = tidal.get_favorite_tracks(limit=50)
                    self.ui.show_track_collection_view(
                        tr("collection.favorites_title"),
                        tr("collection.favorites_sub"),
                        tracks,
                        nav_mode="collection",
                    )
                elif tab_id == "playlists":
                    playlists = tidal.get_user_playlists(limit=40)
                    self.ui.set_sidebar_playlists(playlists)
                    self.ui.show_cards_collection_view(tr("collection.playlists_title"), "playlists", playlists)
                elif tab_id == "albums":
                    albums = tidal.get_favorite_albums(limit=36)
                    self.ui.show_cards_collection_view(tr("collection.albums_title"), "albums", albums)
                elif tab_id == "mixes":
                    mixes = tidal.get_user_mixes()
                    self.ui.show_cards_collection_view(tr("collection.mixes_title"), "mixes", mixes)
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_collection", error=exc))

        self._pool.submit(_task)

    def _handle_search(self, query: str) -> None:
        if self._closing:
            return
        if self.tidal is None:
            self.ui.show_center_message(tr("status.waiting_tidal"))
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                res = tidal.search_catalog(query, limit=20)
                if not self._closing:
                    self.ui.show_search_results(query, res)
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_search", error=exc))

        self._pool.submit(_task)

    def _handle_open_album(self, album: AlbumSummary) -> None:
        if self._closing or self.tidal is None:
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                tracks = tidal.get_album_tracks(album.album_id)
                sub = tr("detail.album_sub", artist=album.artist) + (f" · {album.year}" if album.year else "")
                self.ui.show_track_collection_view(album.title, sub, tracks, cover_url=album.cover_url)
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_album", error=exc))

        self._pool.submit(_task)

    def _handle_open_playlist(self, playlist: PlaylistSummary) -> None:
        if self._closing or self.tidal is None:
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                tracks = tidal.get_playlist_tracks(playlist.playlist_id, limit=80)
                self.ui.show_track_collection_view(
                    playlist.title,
                    tr("detail.playlist_sub"),
                    tracks,
                    cover_url=playlist.cover_url,
                )
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_playlist", error=exc))

        self._pool.submit(_task)

    def _handle_open_mix(self, mix: MixSummary) -> None:
        if self._closing or self.tidal is None:
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                tracks = tidal.get_mix_tracks(mix.mix_id)
                self.ui.show_track_collection_view(
                    mix.title,
                    mix.subtitle or tr("detail.mix_sub"),
                    tracks,
                    cover_url=mix.cover_url,
                )
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_mix", error=exc))

        self._pool.submit(_task)

    def _handle_open_artist(self, artist: ArtistSummary) -> None:
        if self._closing or self.tidal is None:
            return
        tidal = self.tidal

        def _task() -> None:
            try:
                target = artist
                if not target.artist_id or int(target.artist_id) <= 0:
                    lookup_name = primary_artist_name(target.name) or target.name
                    resolved = tidal.resolve_artist_by_name(lookup_name)
                    if resolved is None:
                        self.ui.show_center_message(tr("detail.artist_not_found", artist=lookup_name))
                        return
                    target = resolved

                tracks = tidal.get_artist_top_tracks(target.artist_id, limit=25)
                try:
                    albums = tidal.get_artist_albums(target.artist_id)
                except Exception as alb_exc:
                    logger.debug("Error cargando álbumes de %s: %s", target.name, alb_exc)
                    albums = []
                album_ids = {a.album_id for a in albums if a.album_id}
                try:
                    singles = tidal.get_artist_ep_singles(target.artist_id, exclude_album_ids=album_ids)
                except Exception as sng_exc:
                    logger.debug("Error cargando singles/EPs de %s: %s", target.name, sng_exc)
                    singles = []
                self.ui.show_track_collection_view(
                    target.name,
                    tr("detail.artist_sub"),
                    tracks,
                    cover_url=target.cover_url,
                    albums=albums,
                    singles=singles,
                    artist_id=target.artist_id,
                )
            except Exception as exc:
                self.ui.show_center_message(tr("status.err_artist", error=exc))

        self._pool.submit(_task)

    def _handle_play_track_from_list(
        self,
        track: TrackMetadata,
        tracks: list[TrackMetadata],
        source_title: str,
    ) -> None:
        if self._closing or self.tidal is None:
            return
        tidal = self.tidal

        def _play() -> None:
            try:
                if self.session is not None:
                    self.session.play_manual_track(
                        track,
                        playlist_tracks=tracks or [track],
                        source_title=source_title or "TIDAL",
                    )
                else:
                    info = tidal.get_track_stream(track.track_id)
                    self.audio.play_music(info.url, is_dash=info.is_dash, manifest_xml=info.manifest_xml)
                    self.ui.set_track_info(
                        info.metadata.artist,
                        info.metadata.title,
                        _format_quality_badge(info),
                        "PLAYER",
                        artist_id=info.metadata.artist_id,
                        artists=info.metadata.artists,
                    )
                    self.ui.set_cover_url(info.metadata.cover_url)
                    self._notify_track_started(info.metadata)
            except Exception as exc:
                self.ui.set_dj_state("error", tr("status.err_stream", error=exc))

        self._pool.submit(_play)

    def _handle_queue_next(self, track: TrackMetadata) -> None:
        if not self._closing and self.session is not None:
            self.session.enqueue_next(track)

    def _handle_queue_end(self, track: TrackMetadata) -> None:
        if not self._closing and self.session is not None:
            self.session.enqueue_end(track)

    def _handle_queue_remove(self, index: int) -> None:
        if not self._closing and self.session is not None:
            self.session.remove_from_queue(index)

    def _handle_queue_clear(self) -> None:
        if not self._closing and self.session is not None:
            self.session.clear_manual_queue()

    def _handle_sleep_timer_change(self, mode: str) -> None:
        if not self._closing and self.session is not None:
            try:
                self.session.set_sleep_timer(mode)
            except ValueError as exc:
                logger.warning("Preset de sleep timer inválido: %s", exc)

    def _handle_sync_likes_change(self, enabled: bool) -> None:
        if self._closing:
            return
        flag = bool(enabled)
        self.prefs.update(sync_likes_to_tidal=flag, immediate=True)
        if self.session is not None:
            self.session.set_sync_likes_to_tidal(flag)

    def _handle_save_block_playlist(self) -> None:
        if self._closing or self.session is None:
            return
        # Safeguard 2: evitar playlists duplicadas por doble clic rápido
        with self._saving_playlist_lock:
            if self._saving_playlist:
                return
            self._saving_playlist = True
        self.ui.set_save_playlist_busy(True)
        self.ui.set_dj_state(self.session.state, tr("dj.save_playlist_saving"))

        def _worker() -> None:
            try:
                assert self.session is not None
                pl = self.session.save_current_block_as_playlist()
                if not self._closing:
                    self.ui.set_dj_state(
                        self.session.state,
                        tr("dj.save_playlist_ok", title=pl.title, count=pl.num_tracks),
                    )
                    self._load_sidebar_playlists_async()
            except Exception as exc:
                logger.warning("No se pudo guardar el bloque como playlist en TIDAL: %s", exc)
                if not self._closing and self.session is not None:
                    self.ui.set_dj_state(
                        self.session.state,
                        tr("dj.save_playlist_err", error=exc),
                    )
            finally:
                with self._saving_playlist_lock:
                    self._saving_playlist = False
                if not self._closing:
                    self.ui.set_save_playlist_busy(False)

        self._pool.submit(_worker)

    def _poll_audio_status(self) -> None:
        if self._closing:
            return
        try:
            st = self.audio.get_status()
            is_playing = not st["idle"] and not st["paused"]
            is_paused = bool(st["paused"])
            want_loopback = (
                bool(getattr(self.prefs, "visualizer_live_fft", True))
                and is_playing
                and self.ui.isVisible()
                and not self.ui.isMinimized()
            )
            if want_loopback:
                if not self.loopback.is_running():
                    self.loopback.start()
            elif self.loopback.is_running():
                self.loopback.stop()
            self.ui.set_playback_state(
                position=st["position"],
                duration=st["duration"],
                is_playing=is_playing,
                is_paused=is_paused,
                volume=st["base_volume"],
                dj_volume=st["voice_volume"],
            )
            stopping_guard = time.monotonic() < self._stop_pending_until
            if stopping_guard and not is_playing:
                self._stop_pending_until = 0.0
                stopping_guard = False

            if stopping_guard:
                self.windows_media.set_playback_state("stopped")
            else:
                smtc_state = "playing" if is_playing else ("paused" if is_paused else "stopped")
                self.windows_media.set_playback_state(smtc_state)
                if is_playing or is_paused:
                    self.windows_media.set_timeline(float(st["position"] or 0.0), float(st["duration"] or 0.0))
                self.integrations.on_playback_progress(
                    position_sec=float(st["position"] or 0.0),
                    duration_sec=float(st["duration"] or 0.0),
                    is_playing=is_playing,
                )
            if self.session is not None:
                sleep_st = self.session.get_sleep_timer_state()
                if sleep_st.get("active"):
                    self.ui.set_sleep_timer_state(sleep_st)
        except Exception:
            logger.debug("Error leyendo estado de audio en polling Qt", exc_info=True)

    def _handle_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.prefs.close()
        except Exception:
            logger.debug("Error guardando preferencias al cerrar", exc_info=True)
        try:
            self._poll_timer.stop()
        except Exception:
            pass
        try:
            self._stop_loopback()
            stop_global_loopback()
        except Exception:
            logger.debug("Error deteniendo loopback WASAPI al cerrar", exc_info=True)
        try:
            self.windows_media.close()
        except Exception:
            logger.debug("Error cerrando Windows SMTC al cerrar", exc_info=True)
        try:
            self.integrations.close()
        except Exception:
            logger.debug("Error cerrando integraciones al cerrar", exc_info=True)
        try:
            self.lyrics.close()
        except Exception:
            logger.debug("Error cerrando servicio de letras al cerrar", exc_info=True)
        if self.session is not None:
            try:
                self.session.shutdown(transition_timeout=1.5)
            except Exception:
                logger.debug("Error deteniendo sesión DJ al cerrar", exc_info=True)
        try:
            pool_waiter = threading.Thread(
                target=lambda: self._pool.shutdown(wait=True, cancel_futures=True),
                name="TidalFast-QtPoolShutdown",
                daemon=True,
            )
            pool_waiter.start()
            pool_waiter.join(timeout=1.5)
        except Exception:
            logger.warning("Error cerrando pool de red", exc_info=True)
        try:
            self.memory.close()
        except Exception:
            logger.debug("Error cerrando memoria DJ", exc_info=True)
        try:
            self.audio.close()
        except Exception:
            logger.debug("Error cerrando motor de audio", exc_info=True)


def main() -> int:
    configure_logging()
    if platform.system() == "Windows":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "TidalFast.AIDJ.Player.2"
            )
        except Exception:
            pass

    app = QApplication(sys.argv)
    try:
        controller = TidalFastQtApp(app)
        app.setProperty("_tidalfast_controller", controller)
    except MpvLibraryNotFoundError as exc:
        logger.error("Falta libmpv-2.dll al iniciar Qt: %s", exc)
        QMessageBox.critical(None, "TidalFast AI DJ - Falta libmpv-2.dll", str(exc))
        return 1
    except Exception as exc:
        logger.exception("Error inesperado iniciando TidalFastQtApp")
        QMessageBox.critical(None, tr("app.startup_error_title"), str(exc))
        return 1

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
