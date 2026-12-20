"""Módulo centralizado de internacionalización (Español / Inglés) para TidalFast DJ.

Provee:
- Diccionarios completos con paridad exacta de claves para `"es"` y `"en"`.
- Estado de idioma activo thread-safe (`get_language`, `set_language`).
- Función `tr(key, **kwargs)` con fallback seguro.
- Helpers de localización para franjas horarias, títulos de estantes de Inicio,
  calidades de audio y nombres de cachés.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

DEFAULT_LANGUAGE: str = "es"
SUPPORTED_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("es", "Español"),
    ("en", "English"),
)
VALID_LANGUAGE_CODES: frozenset[str] = frozenset(code for code, _ in SUPPORTED_LANGUAGES)

_LANG_LOCK = threading.RLock()
_ACTIVE_LANGUAGE: str = DEFAULT_LANGUAGE


TRANSLATIONS: dict[str, dict[str, str]] = {
    "es": {
        # App / Ventana / Barra superior
        "app.title": "TidalFast AI DJ",
        "topbar.search_placeholder": "¿Qué quieres reproducir? (Enter para buscar)",
        "topbar.back_tooltip": "Volver atrás",
        "topbar.mode_mini": "MINI",
        "topbar.mode_full": "FULL",
        "topbar.mode_to_mini_tooltip": "Cambiar a modo Mini",
        "topbar.mode_to_full_tooltip": "Volver a modo completo",
        "topbar.minimize_tooltip": "Minimizar a la barra de tareas",
        "topbar.maximize_tooltip": "Maximizar / Restaurar",
        "topbar.shade_tooltip": "Alternar modo Windowshade",
        "topbar.close_tooltip": "Cerrar aplicación",
        # Bandeja del sistema
        "tray.open": "Abrir TidalFast AI DJ",
        "tray.change_vibe": "Cambiar vibra (Nuevo set)",
        "tray.play_pause": "Reproducir / Pausa",
        "tray.next": "Siguiente tema",
        "tray.exit": "Salir",
        # Barra lateral
        "nav.home": "Inicio",
        "nav.explore": "Explorar",
        "nav.ai_dj": "AI DJ",
        "nav.collection": "Colección",
        "nav.settings": "Configuración",
        "sidebar.all_playlists": "TODAS LAS PLAYLISTS",
        "sidebar.playlist_items": "{count} elementos",
        "sidebar.playlist_fallback": "Playlist",
        # Barra inferior y transporte
        "bar.idle_subtitle": "En espera · Explora o pulsa INICIAR DJ",
        "bar.start_dj": "★ INICIAR DJ",
        "bar.change_vibe": "★ CAMBIAR VIBRA",
        "bar.dj_on": "DJ:ON",
        "bar.no_dj": "SIN DJ",
        "bar.speak_tooltip": "Hablar ahora (AI DJ)",
        "bar.like_tooltip": "Me gusta (+XP)",
        "bar.dislike_tooltip": "Saltar / No me gusta",
        "bar.prev_tooltip": "Tema anterior",
        "bar.play_pause_tooltip": "Reproducir / Pausa",
        "bar.stop_tooltip": "Detener",
        "bar.next_tooltip": "Siguiente tema",
        "bar.auto_dj_tooltip": "Activar o desactivar AI DJ automático",
        "bar.out_tooltip": "Salida de audio WASAPI",
        "bar.wasapi_auto": "Automático (Sistema · WASAPI)",
        "bar.wasapi_exclusive_menu": "WASAPI Exclusivo (Bit-Perfect)",
        "bar.wasapi_refresh": "↻ Actualizar salidas de audio",
        "bar.wasapi_excl_short": "EXCL ▾",
        "bar.wasapi_short": "WASAPI ▾",
        "bar.out_short": "OUT ▾",
        # Vista Inicio (Para ti)
        "home.title": "Para ti",
        "home.refresh": "↻ Actualizar",
        "home.refreshing": "Actualizando...",
        "home.open_ai_dj": "🎧 Abrir consola AI DJ",
        "home.empty": "No se encontraron secciones de inicio.",
        "home.loading": "Cargando tu inicio personalizado de TIDAL...",
        "home.connecting": "Conectando con TIDAL y cargando tu inicio personalizado...",
        "home.because_you_listened": "Porque escuchaste {artist}",
        "home.inspired_by": "Inspirado en {playlist}",
        "home.radar_for_you": "Radar para vos",
        "home.more_to_discover": "Más para descubrir",
        # Vista Explorar / Búsqueda
        "explore.hint": "Usa la barra superior «¿Qué quieres reproducir?» para explorar TIDAL.",
        "explore.searching": "Buscando «{query}» en TIDAL...",
        "explore.results_for": "Resultados para «{query}»",
        "explore.tracks": "Canciones",
        "explore.albums": "Álbumes",
        "explore.playlists": "Playlists",
        "explore.artists": "Artistas",
        "explore.search_source": "Búsqueda: {query}",
        # Vista Colección y Detalle
        "collection.title": "Colección",
        "collection.tab_favorites": "★ Favoritos",
        "collection.tab_playlists": "♫ Playlists",
        "collection.tab_albums": "💿 Álbumes",
        "collection.tab_mixes": "✦ Mixes",
        "collection.loading": "Cargando tu colección de TIDAL...",
        "collection.loading_short": "Cargando colección...",
        "collection.favorites_title": "Tus canciones favoritas",
        "collection.favorites_sub": "Colección · Favoritos",
        "collection.playlists_title": "Tus playlists",
        "collection.albums_title": "Tus álbumes favoritos",
        "collection.mixes_title": "Tus mixes y radios",
        "detail.title_default": "Título",
        "detail.play_all": "▶  Reproducir todo",
        "detail.tracks_count": "{subtitle} · {count} pistas",
        "detail.opening_playlist": "Abriendo playlist «{title}»...",
        "detail.opening_item": "Abriendo «{title}»...",
        "detail.loading_artist": "Cargando top de {artist}...",
        "detail.album_sub": "Álbum · {artist}",
        "detail.playlist_sub": "Playlist de TIDAL",
        "detail.mix_sub": "Radio / Mix personalizado",
        "detail.artist_sub": "Artista · Top canciones",
        # Tablas y tarjetas
        "table.col_index": "#",
        "table.col_title": "Título",
        "table.col_artist": "Artista",
        "table.col_quality": "Calidad",
        "table.col_duration": "Duración",
        "card.mix_fallback": "Mix personalizado",
        "card.tracks_count": "{count} pistas",
        # Vista AI DJ (Consola 3-Deck)
        "dj.page_title": "AI DJ",
        "dj.lvl_xp_badge": "LVL {level} · {xp} XP",
        "dj.model_badge": "IA: {model}",
        "dj.model_none": "Sin IA",
        "dj.lvl_short": "LVL {level}",
        "dj.xp_short": "{xp} XP",
        "dj.standby_title": "EN ESPERA",
        "dj.standby_tag": "EN ESPERA",
        "dj.idle_status": "[LISTO] En espera",
        "dj.initial_script": ": Listo para mezclar tus favoritos y descubrir joyas nuevas.",
        "dj.mood_placeholder": "Pide una vibra (rock 90s, synthwave, chill)...",
        "dj.mood_go": "IR",
        "dj.deck_voice_hdr": "════════════  VOZ Y VIBRA DEL AI DJ  ════════════",
        "dj.deck_playlist_hdr": "═══════════════  COLA DEL BLOQUE  ═══════════════",
        "dj.btn_voice": "VOZ",
        "dj.btn_mute": "MUTE",
        "dj.btn_lock": "FIJAR",
        "dj.btn_test_voice": "PROBAR VOZ",
        "dj.btn_like_xp": "♥ +XP",
        "dj.btn_nope": "✖ SALTAR",
        "dj.btn_pl_xp": "+XP",
        "dj.btn_pl_nope": "SALTAR",
        "dj.btn_pl_vibe": "VIBRA",
        "dj.btn_pl_stop": "PARAR",
        "dj.btn_save_playlist": "GUARDAR PL",
        "dj.btn_save_playlist_tooltip": "Guardar el bloque actual como playlist en TIDAL",
        "dj.save_playlist_saving": "Guardando bloque en TIDAL...",
        "dj.save_playlist_ok": "Playlist guardada en TIDAL: {title} ({count} temas)",
        "dj.save_playlist_err": "No se pudo guardar la playlist: {error}",
        "queue.play_next": "Reproducir a continuación",
        "queue.add_to_queue": "Añadir a la cola",
        "queue.badge": "COLA {count}",
        "queue.tooltip": "Cola manual prioritaria",
        "queue.empty": "Cola manual vacía",
        "queue.clear": "Vaciar cola",
        "queue.remove_item": "Quitar: {title}",
        "sleep.label_off": "SLEEP",
        "sleep.tooltip": "Temporizador de apagado con fade-out suave",
        "sleep.off": "Desactivado",
        "sleep.15m": "15 min",
        "sleep.30m": "30 min",
        "sleep.60m": "60 min",
        "sleep.end_of_block": "Fin del bloque actual",
        "sleep.badge_eob": "SLEEP: FIN",
        "sleep.badge_min": "SLEEP: {mins}m",
        "dj.affinities_counter": "{pos} / {dur} · {count} AFINES",
        "dj.playlist_placeholder": " 1. [ AI DJ EN ESPERA — PULSA INICIAR DJ ]",
        "dj.btn_cfg_tooltip": "Abrir Configuración",
        "dj.btn_eq_tooltip": "Abrir Ecualizador",
        "dj.btn_zoom_tooltip": "Cambiar escala Mini",
        # EQ gráfico
        "eq.title": "ECUALIZADOR GRÁFICO 10 BANDAS (lavfi)",
        "eq.on": "ON",
        "eq.off": "OFF",
        # Configuración: Cabecera y pestañas
        "settings.title": "Configuración",
        "settings.tab_account": "Cuenta y credenciales",
        "settings.tab_audio": "Sonido y EQ",
        "settings.tab_appearance": "Apariencia",
        "settings.tab_cache": "Gestión de caché",
        "settings.tab_voices": "Voces TTS",
        "settings.tab_memory": "Memoria DJ",
        # Configuración -> Cuenta y credenciales
        "settings.tidal_group": "Cuenta TIDAL (OAuth)",
        "settings.tidal_connecting": "Conectando con TIDAL...",
        "settings.tidal_reconnect": "Reconectar TIDAL (OAuth)",
        "settings.tidal_logout": "Cerrar sesión TIDAL",
        "settings.tidal_reconnecting": "Iniciando reconexión OAuth con TIDAL...",
        "settings.tidal_logged_out": "Sesión de TIDAL cerrada. Pulsa «Reconectar TIDAL (OAuth)» para iniciar sesión.",
        "settings.sync_likes_tidal": "Sincronizar ♥ con mis favoritos reales de TIDAL",
        "settings.creds_group": "Credenciales de IA (.env)",
        "settings.gemini_key_label": "GEMINI_API_KEY:",
        "settings.gemini_key_placeholder": "Pega tu API key de Google Gemini...",
        "settings.key_show": "Mostrar",
        "settings.key_hide": "Ocultar",
        "settings.gemini_model_label": "GEMINI_MODEL:",
        "settings.gemini_model_auto": "Auto (recomendado)",
        "settings.gemini_auto_fallback": "Respaldo automático si un modelo falla o agota cuota",
        "settings.gemini_model_refresh_tooltip": "Consultar modelos disponibles desde la API de Gemini",
        "settings.gemini_test_btn": "Probar",
        "settings.gemini_test_running": "Probando modelo Gemini...",
        "settings.gemini_test_ok": "OK · {model} respondió correctamente.",
        "settings.gemini_test_ok_fallback": "OK (respaldo) · {model} respondió correctamente.",
        "settings.gemini_test_quota": "Cuota agotada (429) en {model}.",
        "settings.gemini_test_not_found": "Modelo no disponible o sin permiso (404/403): {model}.",
        "settings.gemini_test_error": "Error probando {model}: {error}",
        "settings.stats_model_line": "Modelo IA activo: {model}",
        "settings.gemini_models_loading": "Consultando modelos de Gemini...",
        "settings.gemini_models_no_key": "Ingresa tu GEMINI_API_KEY para consultar modelos disponibles.",
        "settings.gemini_models_loaded": "{count} modelos de Gemini disponibles.",
        "settings.gemini_models_empty": "No se encontraron modelos compatibles con generación de texto.",
        "settings.gemini_models_error": "No se pudieron consultar modelos: {error}",
        "settings.save_creds": "Guardar credenciales (.env)",
        "settings.creds_saved": "Credenciales guardadas en .env y aplicadas en vivo.",
        "settings.creds_saved_warn": "Guardado con aviso: {error}",
        "settings.rpg_group": "Estadísticas RPG y memoria a largo plazo",
        "settings.stats_learning": "Aprendiendo...",
        "settings.stats_connecting": "Conectando...",
        "settings.stats_body": (
            "Conexión: {connection}\n"
            "Nivel RPG: LVL {level} ({xp} XP) | Franja: {time_slot}\n"
            "Sets: {sets} | Completados (>=72%): {completed} | En espera: {cooldown}\n"
            "Me gusta: {likes} | Saltar: {dislikes} | Afines: {affinities}\n"
            "Top afines: {top}"
        ),
        # Configuración -> Sonido y EQ
        "settings.audio_out_group": "Calidad de streaming y salida WASAPI",
        "settings.audio_quality_label": "Calidad preferida:",
        "settings.audio_reload_qual": "Recargar pista actual al cambiar calidad (mantiene posición)",
        "settings.audio_device_label": "Dispositivo de salida:",
        "settings.audio_refresh_devices_tooltip": "Actualizar dispositivos de audio",
        "settings.audio_wasapi_excl": "WASAPI Exclusivo (Bit-Perfect · directo al DAC sin mezclador Windows)",
        "settings.replaygain_label": "ReplayGain (normalización):",
        "settings.replaygain_off": "Desactivado (bit-transparente)",
        "settings.replaygain_track": "Por pista (track)",
        "settings.replaygain_album": "Por álbum (album)",
        "settings.replaygain_exclusive_active": "Bypass activo: WASAPI Exclusivo fuerza replaygain=no (Bit-Perfect).",
        "settings.transition_fade_label": "Fade en transición:",
        "settings.transition_fade_off": "Desactivado (0 ms)",
        "settings.transition_fade_ms": "{ms} ms",
        "settings.dj_mix_group": "Mezcla y locución del AI DJ",
        "settings.voice_rate_label": "Velocidad de voz:",
        "settings.dj_vol_label": "Volumen voz DJ %:",
        "settings.duck_vol_label": "Ducking música %:",
        "settings.tracks_per_block_label": "Temas por bloque:",
        "settings.eq_group": "Ecualizador gráfico de 10 bandas",
        # Configuración -> Apariencia
        "settings.language_group": "Idioma / Language",
        "settings.language_label": "Idioma de la interfaz:",
        "settings.language_hint": "Se aplica en vivo en toda la aplicación y en las locuciones del AI DJ.",
        "settings.window_behavior_group": "Comportamiento de ventana",
        "settings.close_to_tray": "Al cerrar (×), minimizar a la bandeja del sistema (iconos ocultos)",
        "settings.skins_group": "Skins disponibles",
        "settings.skins_reload": "↻ Recargar skins",
        "settings.skins_open_dir": "Abrir carpeta skins/",
        "settings.skin_default_desc": "Tema {name}",
        "settings.skin_desc.winamp_classic": "Gris metálico clásico con bordes biselados 3D, visor LCD negro, texto verde fósforo y espectro verde/amarillo/rojo.",
        "settings.skin_desc.spotifast_dark": "Negro mate minimalista con acentos verde neón y tipografía limpia.",
        "settings.skin_desc.cyber_amber": "Consola retro CRT de fósforo ámbar y naranja con estética industrial.",
        "settings.skin_desc.black_magenta": "Estética OLED negro profundo con acentos magenta neón de alto contraste.",
        "settings.bg_group": "Imagen de fondo y opacidad en vivo",
        "settings.bg_current_label": "Imagen actual:",
        "settings.bg_none": "Ninguna (usa el color del skin)",
        "settings.bg_from_skin": "(Del skin) {path}",
        "settings.bg_choose": "Elegir imagen (bg_image)...",
        "settings.bg_clear": "Quitar imagen",
        "settings.bg_opacity_label": "Opacidad del fondo:",
        "settings.bg_reset_opacity": "Restaurar opacidad del skin",
        "dialog.bg_title": "Imagen de fondo",
        "dialog.bg_filter": "Imágenes (*.png *.jpg *.jpeg *.bmp *.webp)",
        # Configuración -> Gestión de caché
        "settings.cache_group": "Gestión segura de cachés locales",
        "settings.cache_covers": "Carátulas",
        "settings.cache_tracks": "Pistas resueltas y feed de Inicio",
        "settings.cache_tts": "Audio TTS temporal",
        "settings.cache_preload": "Precarga de siguiente pista (RAM)",
        "settings.cache_preload_loading": "Precargando en RAM...",
        "settings.cache_preload_ready": "{size} · {title}",
        "settings.cache_preload_freed": "Buffer RAM liberado ({size})",
        "settings.cache_tracks_mem_disk": "{mem} en memoria · {size} en disco",
        "settings.cache_calculating": "Calculando...",
        "settings.cache_clear": "Limpiar",
        "settings.cache_recalc": "↻ Recalcular",
        "settings.cache_clear_all": "Limpiar todas las cachés",
        "settings.cache_clearing": "Limpiando...",
        "settings.cache_stat_fmt": "{items} archivos · {size}",
        "settings.cache_freed": "Liberado: {items} archivos ({size})",
        "settings.cache_safety": "Seguridad: la limpieza nunca modifica .env, session.json, user_prefs.json, dj_memory.json ni skins/.",
        # Configuración -> Voces TTS
        "settings.voices_active_group": "Voz activa del DJ (Edge Neural TTS)",
        "settings.voices_selected_label": "Voz seleccionada:",
        "settings.voices_test": "Probar voz",
        "settings.voices_remove": "Eliminar voz personalizada",
        "settings.voices_manual_group": "Agregar voz manualmente (ShortName)",
        "settings.voices_shortname_label": "ShortName:",
        "settings.voices_shortname_placeholder": "Ej: es-AR-TomasNeural",
        "settings.voices_label_opt": "Etiqueta (opcional):",
        "settings.voices_label_placeholder": "Ej: Tomás",
        "settings.voices_add": "Agregar voz",
        "settings.voices_catalog_group": "Catálogo Edge TTS (en línea)",
        "settings.voices_filter_placeholder": "Filtrar por idioma/nombre (ej: es-, pt-BR, Female)...",
        "settings.voices_filter_default": "es-",
        "settings.voices_load_catalog": "Cargar catálogo Edge TTS",
        "settings.voices_add_selected": "Agregar voz seleccionada",
        "settings.voices_catalog_idle": "Pulsa «Cargar catálogo Edge TTS» para explorar voces disponibles.",
        "settings.voices_catalog_loading": "Descargando catálogo de Edge TTS...",
        "settings.voices_catalog_loading_filter": "Descargando catálogo de Edge TTS (filtro: {needle})...",
        "settings.voices_catalog_error": "Error cargando catálogo Edge TTS: {error}",
        "settings.voices_catalog_count": "{shown} voces mostradas (de {total} en catálogo).",
        "settings.voices_invalid_id": "ShortName inválido. Ejemplo válido: es-AR-TomasNeural",
        "settings.voices_builtin_exists": "La voz «{vid}» ya viene integrada; seleccionada.",
        "settings.voices_duplicate": "La voz «{vid}» ya está en tu lista.",
        "settings.voices_added": "Voz agregada y activada: {vid}",
        "settings.voices_keep_one": "Debe permanecer al menos 1 voz disponible.",
        "settings.voices_cannot_remove_builtin": "Las voces integradas no se pueden eliminar.",
        "settings.voices_removed": "Voz eliminada: {vid}",
        "settings.voices_select_first": "Selecciona una voz del catálogo primero.",
        "settings.voices_persona_group": "Personalidad y frecuencia del DJ",
        "settings.voices_persona_label": "Estilo de locución:",
        "settings.voices_freq_label": "Frecuencia al aire:",
        "settings.persona_warm_fm": "Radio FM cálida (equilibrada)",
        "settings.persona_minimalist": "Minimalista (frases ultracortas)",
        "settings.persona_music_nerd": "Melómano (datos y contexto)",
        "settings.persona_energetic": "Enérgico (ritmo alto)",
        "settings.freq_per_block": "Cada bloque",
        "settings.freq_every_2_tracks": "Cada 2 temas",
        "settings.freq_every_3_tracks": "Cada 3 temas",
        "settings.freq_intro_only": "Solo intro inicial",
        "settings.memory_summary_group": "Afinidades y resumen por franja horaria",
        "settings.memory_slot_label": "Franja:",
        "settings.memory_refresh": "Actualizar",
        "settings.memory_empty": "Aún no hay suficientes datos en esta franja.",
        "settings.memory_summary_body": "Top artistas: {artists}\nTop vibras ({slot}): {vibes}\nTop pilares ({slot}): {pillars}",
        "settings.memory_cooldowns_group": "Cooldowns activos (anti-repetición)",
        "settings.memory_cooldown_track": "[Pista · {reason} · {hours}h] {artist} — {title}",
        "settings.memory_cooldown_artist": "[Artista · {reason} · {hours}h] {artist}",
        "settings.memory_cooldowns_empty": "No hay pistas ni artistas en cooldown activo.",
        "settings.memory_unblock": "Desbloquear seleccionado",
        "settings.memory_select_first": "Selecciona una pista o artista de la lista primero.",
        "settings.memory_unblocked": "Desbloqueado ({count} registro(s)): {label}",
        "settings.memory_io_group": "Respaldo e importación JSON",
        "settings.memory_export": "Exportar JSON...",
        "settings.memory_import": "Importar JSON...",
        "settings.memory_export_ok": "Memoria exportada a: {path}",
        "settings.memory_import_ok": "Memoria importada ({dropped} entradas descartadas).",
        "settings.memory_io_error": "Error de memoria JSON: {error}",
        # Diálogo modal legacy (SettingsDialog)
        "dialog.settings_title": "TidalFast AI DJ — Ajustes y Memoria",
        "dialog.settings_header": "AJUSTES Y MEMORIA A LARGO PLAZO",
        "dialog.close": "Cerrar",
        # Estados / Mensajes del controlador
        "status.connecting_tidal": "Conectando con TIDAL...",
        "status.tidal_connected": "Conectado",
        "status.tidal_disconnected": "Sin sesión",
        "status.waiting_tidal": "Esperando conexión con TIDAL...",
        "status.authorize_tidal": "Autoriza TIDAL en el navegador...",
        "status.authorize_tidal_msg": "Autoriza tu cuenta de TIDAL en el navegador:\n{url}",
        "status.ready_dj": "Listo · Explora TIDAL o pulsa INICIAR DJ",
        "status.ready_player": "Modo reproductor listo · Explora tu música",
        "status.conn_gemini": "TIDAL OK · Gemini ({model})",
        "status.conn_player": "TIDAL OK · Modo Reproductor (sin Gemini)",
        "status.conn_gemini_err": "Error credenciales Gemini",
        "status.conn_logged_out": "Sesión TIDAL cerrada",
        "status.paused": "En pausa",
        "status.wasapi_excl_on": "WASAPI Exclusivo (Bit-Perfect) activado",
        "status.wasapi_shared_on": "WASAPI Compartido activado",
        "status.voice_set": "Voz: {name}",
        "status.quality_set": "Calidad configurada: {quality}",
        "status.quality_saved": "Calidad guardada: {quality}",
        "status.output_set": "Salida: {label}",
        "status.replaygain_set": "ReplayGain: {mode}",
        "status.replaygain_bypassed": "ReplayGain omitido por WASAPI Exclusivo (Bit-Perfect)",
        "status.transition_fade_set": "Fade de transición: {ms} ms",
        "status.err_home": "Error cargando Inicio de TIDAL: {error}",
        "status.err_collection": "Error cargando colección: {error}",
        "status.err_search": "Error en búsqueda: {error}",
        "status.err_album": "Error abriendo álbum: {error}",
        "status.err_playlist": "Error abriendo playlist: {error}",
        "status.err_mix": "Error abriendo mix: {error}",
        "status.err_artist": "Error abriendo artista: {error}",
        "status.err_connect": "No se pudo conectar con TIDAL:\n{error}",
        # Franjas horarias
        "slot.manana": "Mañana",
        "slot.tarde": "Tarde",
        "slot.noche": "Noche",
        "slot.madrugada": "Madrugada",
        # Calidades de audio
        "quality.HI_RES_LOSSLESS.short": "MAX",
        "quality.HI_RES_LOSSLESS.label": "MAX (Hi-Res FLAC 24-bit/192kHz)",
        "quality.LOSSLESS.short": "CD",
        "quality.LOSSLESS.label": "CD (FLAC 16-bit/44.1kHz)",
        "quality.HIGH.short": "ALTA",
        "quality.HIGH.label": "ALTA (320 kbps)",
        "quality.LOW.short": "BAJA",
        "quality.LOW.label": "BAJA (96 kbps)",
    },
    "en": {
        # App / Window / Top bar
        "app.title": "TidalFast AI DJ",
        "topbar.search_placeholder": "What do you want to play? (Enter to search)",
        "topbar.back_tooltip": "Go back",
        "topbar.mode_mini": "MINI",
        "topbar.mode_full": "FULL",
        "topbar.mode_to_mini_tooltip": "Switch to Mini mode",
        "topbar.mode_to_full_tooltip": "Return to Full mode",
        "topbar.minimize_tooltip": "Minimize to taskbar",
        "topbar.maximize_tooltip": "Maximize / Restore",
        "topbar.shade_tooltip": "Toggle Windowshade mode",
        "topbar.close_tooltip": "Close application",
        # System tray
        "tray.open": "Open TidalFast AI DJ",
        "tray.change_vibe": "Change Vibe (New Set)",
        "tray.play_pause": "Play / Pause",
        "tray.next": "Next track",
        "tray.exit": "Exit",
        # Sidebar
        "nav.home": "Home",
        "nav.explore": "Explore",
        "nav.ai_dj": "AI DJ",
        "nav.collection": "Collection",
        "nav.settings": "Settings",
        "sidebar.all_playlists": "ALL PLAYLISTS",
        "sidebar.playlist_items": "{count} tracks",
        "sidebar.playlist_fallback": "Playlist",
        # Bottom bar & transport
        "bar.idle_subtitle": "Standby · Explore or press START DJ",
        "bar.start_dj": "★ START DJ",
        "bar.change_vibe": "★ CHANGE VIBE",
        "bar.dj_on": "DJ:ON",
        "bar.no_dj": "NO DJ",
        "bar.speak_tooltip": "Speak now (AI DJ)",
        "bar.like_tooltip": "Like (+XP)",
        "bar.dislike_tooltip": "Skip / Dislike",
        "bar.prev_tooltip": "Previous track",
        "bar.play_pause_tooltip": "Play / Pause",
        "bar.stop_tooltip": "Stop",
        "bar.next_tooltip": "Next track",
        "bar.auto_dj_tooltip": "Toggle automatic AI DJ",
        "bar.out_tooltip": "WASAPI audio output",
        "bar.wasapi_auto": "Automatic (System · WASAPI)",
        "bar.wasapi_exclusive_menu": "WASAPI Exclusive (Bit-Perfect)",
        "bar.wasapi_refresh": "↻ Refresh audio outputs",
        "bar.wasapi_excl_short": "EXCL ▾",
        "bar.wasapi_short": "WASAPI ▾",
        "bar.out_short": "OUT ▾",
        # Home view (For You)
        "home.title": "For You",
        "home.refresh": "↻ Refresh",
        "home.refreshing": "Refreshing...",
        "home.open_ai_dj": "🎧 Open AI DJ Console",
        "home.empty": "No home sections found.",
        "home.loading": "Loading your personalized TIDAL home...",
        "home.connecting": "Connecting to TIDAL and loading your personalized home...",
        "home.because_you_listened": "Because you listened to {artist}",
        "home.inspired_by": "Inspired by {playlist}",
        "home.radar_for_you": "Radar for you",
        "home.more_to_discover": "More to discover",
        # Explore / Search view
        "explore.hint": "Use the top bar \"What do you want to play?\" to explore TIDAL.",
        "explore.searching": "Searching \"{query}\" on TIDAL...",
        "explore.results_for": "Results for \"{query}\"",
        "explore.tracks": "Tracks",
        "explore.albums": "Albums",
        "explore.playlists": "Playlists",
        "explore.artists": "Artists",
        "explore.search_source": "Search: {query}",
        # Collection & Detail view
        "collection.title": "Collection",
        "collection.tab_favorites": "★ Favorites",
        "collection.tab_playlists": "♫ Playlists",
        "collection.tab_albums": "💿 Albums",
        "collection.tab_mixes": "✦ Mixes",
        "collection.loading": "Loading your TIDAL collection...",
        "collection.loading_short": "Loading collection...",
        "collection.favorites_title": "Your Favorite Tracks",
        "collection.favorites_sub": "Collection · Favorites",
        "collection.playlists_title": "Your Playlists",
        "collection.albums_title": "Your Favorite Albums",
        "collection.mixes_title": "Your Mixes & Radios",
        "detail.title_default": "Title",
        "detail.play_all": "▶  Play all",
        "detail.tracks_count": "{subtitle} · {count} tracks",
        "detail.opening_playlist": "Opening playlist \"{title}\"...",
        "detail.opening_item": "Opening \"{title}\"...",
        "detail.loading_artist": "Loading top tracks for {artist}...",
        "detail.album_sub": "Album · {artist}",
        "detail.playlist_sub": "TIDAL Playlist",
        "detail.mix_sub": "Custom Radio / Mix",
        "detail.artist_sub": "Artist · Top tracks",
        # Tables & cards
        "table.col_index": "#",
        "table.col_title": "Title",
        "table.col_artist": "Artist",
        "table.col_quality": "Quality",
        "table.col_duration": "Duration",
        "card.mix_fallback": "Custom Mix",
        "card.tracks_count": "{count} tracks",
        # AI DJ view (3-Deck Console)
        "dj.page_title": "AI DJ",
        "dj.lvl_xp_badge": "LVL {level} · {xp} XP",
        "dj.model_badge": "AI: {model}",
        "dj.model_none": "No AI",
        "dj.lvl_short": "LVL {level}",
        "dj.xp_short": "{xp} XP",
        "dj.standby_title": "STANDBY",
        "dj.standby_tag": "STANDBY",
        "dj.idle_status": "[IDLE] Ready",
        "dj.initial_script": ": Ready to mix your favorites and discover fresh gems.",
        "dj.mood_placeholder": "Request a vibe (90s rock, synthwave, chill)...",
        "dj.mood_go": "GO",
        "dj.deck_voice_hdr": "════════════  AI DJ VOICE & VIBE  ════════════",
        "dj.deck_playlist_hdr": "═══════════════  BLOCK QUEUE  ═══════════════",
        "dj.btn_voice": "VOICE",
        "dj.btn_mute": "MUTE",
        "dj.btn_lock": "LOCK",
        "dj.btn_test_voice": "TEST VOICE",
        "dj.btn_like_xp": "♥ +XP",
        "dj.btn_nope": "✖ NOPE",
        "dj.btn_pl_xp": "+XP",
        "dj.btn_pl_nope": "NOPE",
        "dj.btn_pl_vibe": "VIBE",
        "dj.btn_pl_stop": "STOP",
        "dj.btn_save_playlist": "SAVE PL",
        "dj.btn_save_playlist_tooltip": "Save the current block as a TIDAL playlist",
        "dj.save_playlist_saving": "Saving block to TIDAL...",
        "dj.save_playlist_ok": "Saved playlist to TIDAL: {title} ({count} tracks)",
        "dj.save_playlist_err": "Could not save playlist: {error}",
        "queue.play_next": "Play next",
        "queue.add_to_queue": "Add to queue",
        "queue.badge": "QUEUE {count}",
        "queue.tooltip": "Priority manual queue",
        "queue.empty": "Manual queue is empty",
        "queue.clear": "Clear queue",
        "queue.remove_item": "Remove: {title}",
        "sleep.label_off": "SLEEP",
        "sleep.tooltip": "Sleep timer with smooth fade-out",
        "sleep.off": "Off",
        "sleep.15m": "15 min",
        "sleep.30m": "30 min",
        "sleep.60m": "60 min",
        "sleep.end_of_block": "End of current block",
        "sleep.badge_eob": "SLEEP: EOB",
        "sleep.badge_min": "SLEEP: {mins}m",
        "dj.affinities_counter": "{pos} / {dur} · {count} AFFINITIES",
        "dj.playlist_placeholder": " 1. [ AI DJ STANDBY — PRESS START DJ ]",
        "dj.btn_cfg_tooltip": "Open Settings",
        "dj.btn_eq_tooltip": "Open Equalizer",
        "dj.btn_zoom_tooltip": "Cycle Mini zoom",
        # Graphic EQ
        "eq.title": "10-BAND GRAPHIC EQ (lavfi)",
        "eq.on": "ON",
        "eq.off": "OFF",
        # Settings: Header & tabs
        "settings.title": "Settings",
        "settings.tab_account": "Account & Credentials",
        "settings.tab_audio": "Sound & EQ",
        "settings.tab_appearance": "Appearance",
        "settings.tab_cache": "Cache Management",
        "settings.tab_voices": "TTS Voices",
        "settings.tab_memory": "DJ Memory",
        # Settings -> Account & Credentials
        "settings.tidal_group": "TIDAL Account (OAuth)",
        "settings.tidal_connecting": "Connecting to TIDAL...",
        "settings.tidal_reconnect": "Reconnect TIDAL (OAuth)",
        "settings.tidal_logout": "Sign out of TIDAL",
        "settings.tidal_reconnecting": "Starting TIDAL OAuth reconnection...",
        "settings.tidal_logged_out": "Signed out of TIDAL. Press \"Reconnect TIDAL (OAuth)\" to sign in.",
        "settings.sync_likes_tidal": "Sync ♥ likes to my TIDAL favorites",
        "settings.creds_group": "AI Credentials (.env)",
        "settings.gemini_key_label": "GEMINI_API_KEY:",
        "settings.gemini_key_placeholder": "Paste your Google Gemini API key...",
        "settings.key_show": "Show",
        "settings.key_hide": "Hide",
        "settings.gemini_model_label": "GEMINI_MODEL:",
        "settings.gemini_model_auto": "Auto (recommended)",
        "settings.gemini_auto_fallback": "Automatic fallback if a model fails or hits quota",
        "settings.gemini_model_refresh_tooltip": "Fetch available models from the Gemini API",
        "settings.gemini_test_btn": "Test",
        "settings.gemini_test_running": "Testing Gemini model...",
        "settings.gemini_test_ok": "OK · {model} responded successfully.",
        "settings.gemini_test_ok_fallback": "OK (fallback) · {model} responded successfully.",
        "settings.gemini_test_quota": "Quota exceeded (429) on {model}.",
        "settings.gemini_test_not_found": "Model unavailable or forbidden (404/403): {model}.",
        "settings.gemini_test_error": "Error testing {model}: {error}",
        "settings.stats_model_line": "Active AI model: {model}",
        "settings.gemini_models_loading": "Fetching Gemini models...",
        "settings.gemini_models_no_key": "Enter your GEMINI_API_KEY to fetch available models.",
        "settings.gemini_models_loaded": "{count} Gemini models available.",
        "settings.gemini_models_empty": "No text-generation compatible models were found.",
        "settings.gemini_models_error": "Could not fetch models: {error}",
        "settings.save_creds": "Save credentials (.env)",
        "settings.creds_saved": "Credentials saved to .env and applied live.",
        "settings.creds_saved_warn": "Saved with warning: {error}",
        "settings.rpg_group": "RPG Stats & Long-Term Memory",
        "settings.stats_learning": "Learning...",
        "settings.stats_connecting": "Connecting...",
        "settings.stats_body": (
            "Connection: {connection}\n"
            "RPG Level: LVL {level} ({xp} XP) | Time slot: {time_slot}\n"
            "Sets: {sets} | Completed (>=72%): {completed} | On cooldown: {cooldown}\n"
            "Likes: {likes} | NOPE: {dislikes} | Affinities: {affinities}\n"
            "Top affinities: {top}"
        ),
        # Settings -> Sound & EQ
        "settings.audio_out_group": "Streaming Quality & WASAPI Output",
        "settings.audio_quality_label": "Preferred quality:",
        "settings.audio_reload_qual": "Reload current track on quality change (keeps position)",
        "settings.audio_device_label": "Output device:",
        "settings.audio_refresh_devices_tooltip": "Refresh audio devices",
        "settings.audio_wasapi_excl": "WASAPI Exclusive (Bit-Perfect · direct to DAC bypassing Windows mixer)",
        "settings.replaygain_label": "ReplayGain (loudness):",
        "settings.replaygain_off": "Off (bit-transparent)",
        "settings.replaygain_track": "Track gain",
        "settings.replaygain_album": "Album gain",
        "settings.replaygain_exclusive_active": "Bypass active: WASAPI Exclusive forces replaygain=no (Bit-Perfect).",
        "settings.transition_fade_label": "Transition fade-out:",
        "settings.transition_fade_off": "Off (0 ms)",
        "settings.transition_fade_ms": "{ms} ms",
        "settings.dj_mix_group": "AI DJ Mix & Voice",
        "settings.voice_rate_label": "Voice speed:",
        "settings.dj_vol_label": "DJ voice volume %:",
        "settings.duck_vol_label": "Music ducking %:",
        "settings.tracks_per_block_label": "Tracks per block:",
        "settings.eq_group": "10-Band Graphic Equalizer",
        # Settings -> Appearance
        "settings.language_group": "Language / Idioma",
        "settings.language_label": "Interface language:",
        "settings.language_hint": "Applies live across the entire app and AI DJ voice scripts.",
        "settings.window_behavior_group": "Window behavior",
        "settings.close_to_tray": "Minimize to system tray when closing (×)",
        "settings.skins_group": "Available Skins",
        "settings.skins_reload": "↻ Reload skins",
        "settings.skins_open_dir": "Open skins/ folder",
        "settings.skin_default_desc": "{name} theme",
        "settings.skin_desc.winamp_classic": "Classic metallic gray with 3D beveled borders, black LCD display, phosphor green text, and green/yellow/red spectrum.",
        "settings.skin_desc.spotifast_dark": "Minimalist matte black with neon green accents and clean typography.",
        "settings.skin_desc.cyber_amber": "Retro amber-and-orange phosphor CRT console with industrial styling.",
        "settings.skin_desc.black_magenta": "Deep OLED black aesthetic with high-contrast neon magenta accents.",
        "settings.bg_group": "Background Image & Live Opacity",
        "settings.bg_current_label": "Current image:",
        "settings.bg_none": "None (uses skin background color)",
        "settings.bg_from_skin": "(From skin) {path}",
        "settings.bg_choose": "Choose image (bg_image)...",
        "settings.bg_clear": "Remove image",
        "settings.bg_opacity_label": "Background opacity:",
        "settings.bg_reset_opacity": "Restore skin opacity",
        "dialog.bg_title": "Background Image",
        "dialog.bg_filter": "Images (*.png *.jpg *.jpeg *.bmp *.webp)",
        # Settings -> Cache Management
        "settings.cache_group": "Safe Local Cache Management",
        "settings.cache_covers": "Cover Art",
        "settings.cache_tracks": "Resolved Tracks & Home Feed",
        "settings.cache_tts": "Temporary TTS Audio",
        "settings.cache_preload": "Next track preload (RAM)",
        "settings.cache_preload_loading": "Preloading in RAM...",
        "settings.cache_preload_ready": "{size} · {title}",
        "settings.cache_preload_freed": "RAM buffer cleared ({size})",
        "settings.cache_tracks_mem_disk": "{mem} in memory · {size} on disk",
        "settings.cache_calculating": "Calculating...",
        "settings.cache_clear": "Clear",
        "settings.cache_recalc": "↻ Recalculate",
        "settings.cache_clear_all": "Clear all caches",
        "settings.cache_clearing": "Clearing...",
        "settings.cache_stat_fmt": "{items} files · {size}",
        "settings.cache_freed": "Freed: {items} files ({size})",
        "settings.cache_safety": "Safety: clearing never touches .env, session.json, user_prefs.json, dj_memory.json or skins/.",
        # Settings -> TTS Voices
        "settings.voices_active_group": "Active DJ Voice (Edge Neural TTS)",
        "settings.voices_selected_label": "Selected voice:",
        "settings.voices_test": "Test voice",
        "settings.voices_remove": "Remove custom voice",
        "settings.voices_manual_group": "Add Voice Manually (ShortName)",
        "settings.voices_shortname_label": "ShortName:",
        "settings.voices_shortname_placeholder": "e.g. en-US-AriaNeural",
        "settings.voices_label_opt": "Label (optional):",
        "settings.voices_label_placeholder": "e.g. Aria",
        "settings.voices_add": "Add voice",
        "settings.voices_catalog_group": "Edge TTS Catalog (online)",
        "settings.voices_filter_placeholder": "Filter by language/name (e.g. en-, es-, Female)...",
        "settings.voices_filter_default": "en-",
        "settings.voices_load_catalog": "Load Edge TTS catalog",
        "settings.voices_add_selected": "Add selected voice",
        "settings.voices_catalog_idle": "Press \"Load Edge TTS catalog\" to browse available voices.",
        "settings.voices_catalog_loading": "Downloading Edge TTS catalog...",
        "settings.voices_catalog_loading_filter": "Downloading Edge TTS catalog (filter: {needle})...",
        "settings.voices_catalog_error": "Error loading Edge TTS catalog: {error}",
        "settings.voices_catalog_count": "{shown} voices shown (of {total} in catalog).",
        "settings.voices_invalid_id": "Invalid ShortName. Valid example: en-US-AriaNeural",
        "settings.voices_builtin_exists": "Voice \"{vid}\" is built-in; selected.",
        "settings.voices_duplicate": "Voice \"{vid}\" is already in your list.",
        "settings.voices_added": "Voice added and activated: {vid}",
        "settings.voices_keep_one": "At least 1 voice must remain available.",
        "settings.voices_cannot_remove_builtin": "Built-in voices cannot be removed.",
        "settings.voices_removed": "Voice removed: {vid}",
        "settings.voices_select_first": "Select a voice from the catalog first.",
        "settings.voices_persona_group": "DJ Persona & Speech Frequency",
        "settings.voices_persona_label": "Host persona:",
        "settings.voices_freq_label": "On-air frequency:",
        "settings.persona_warm_fm": "Warm FM Host (balanced)",
        "settings.persona_minimalist": "Minimalist (ultra-short)",
        "settings.persona_music_nerd": "Music Nerd (context & details)",
        "settings.persona_energetic": "Energetic (upbeat)",
        "settings.freq_per_block": "Every block",
        "settings.freq_every_2_tracks": "Every 2 tracks",
        "settings.freq_every_3_tracks": "Every 3 tracks",
        "settings.freq_intro_only": "Initial intro only",
        "settings.memory_summary_group": "Affinities & Time-Slot Summary",
        "settings.memory_slot_label": "Time slot:",
        "settings.memory_refresh": "Refresh",
        "settings.memory_empty": "Not enough data in this time slot yet.",
        "settings.memory_summary_body": "Top artists: {artists}\nTop vibes ({slot}): {vibes}\nTop pillars ({slot}): {pillars}",
        "settings.memory_cooldowns_group": "Active Cooldowns (Anti-Repeat)",
        "settings.memory_cooldown_track": "[Track · {reason} · {hours}h] {artist} — {title}",
        "settings.memory_cooldown_artist": "[Artist · {reason} · {hours}h] {artist}",
        "settings.memory_cooldowns_empty": "No tracks or artists currently in cooldown.",
        "settings.memory_unblock": "Unblock selected",
        "settings.memory_select_first": "Select a track or artist from the list first.",
        "settings.memory_unblocked": "Unblocked ({count} record(s)): {label}",
        "settings.memory_io_group": "JSON Backup & Import",
        "settings.memory_export": "Export JSON...",
        "settings.memory_import": "Import JSON...",
        "settings.memory_export_ok": "Memory exported to: {path}",
        "settings.memory_import_ok": "Memory imported ({dropped} malformed entries dropped).",
        "settings.memory_io_error": "Memory JSON error: {error}",
        # Legacy modal dialog (SettingsDialog)
        "dialog.settings_title": "TidalFast AI DJ — Settings & Memory",
        "dialog.settings_header": "SETTINGS & LONG-TERM MEMORY",
        "dialog.close": "Close",
        # Controller status / messages
        "status.connecting_tidal": "Connecting to TIDAL...",
        "status.tidal_connected": "Connected",
        "status.tidal_disconnected": "Not signed in",
        "status.waiting_tidal": "Waiting for TIDAL connection...",
        "status.authorize_tidal": "Authorize TIDAL in your browser...",
        "status.authorize_tidal_msg": "Authorize your TIDAL account in your browser:\n{url}",
        "status.ready_dj": "Ready · Explore TIDAL or press START DJ",
        "status.ready_player": "Player mode ready · Explore your music",
        "status.conn_gemini": "TIDAL OK · Gemini ({model})",
        "status.conn_player": "TIDAL OK · Player Mode (no Gemini)",
        "status.conn_gemini_err": "Gemini credentials error",
        "status.conn_logged_out": "TIDAL session signed out",
        "status.paused": "Paused",
        "status.wasapi_excl_on": "WASAPI Exclusive (Bit-Perfect) ON",
        "status.wasapi_shared_on": "WASAPI Shared enabled",
        "status.voice_set": "Voice: {name}",
        "status.quality_set": "Quality set: {quality}",
        "status.quality_saved": "Quality saved: {quality}",
        "status.output_set": "Output: {label}",
        "status.replaygain_set": "ReplayGain: {mode}",
        "status.replaygain_bypassed": "ReplayGain bypassed by WASAPI Exclusive (Bit-Perfect)",
        "status.transition_fade_set": "Transition fade: {ms} ms",
        "status.err_home": "Error loading TIDAL Home: {error}",
        "status.err_collection": "Error loading collection: {error}",
        "status.err_search": "Search error: {error}",
        "status.err_album": "Error opening album: {error}",
        "status.err_playlist": "Error opening playlist: {error}",
        "status.err_mix": "Error opening mix: {error}",
        "status.err_artist": "Error opening artist: {error}",
        "status.err_connect": "Could not connect to TIDAL:\n{error}",
        # Time slots
        "slot.manana": "Morning",
        "slot.tarde": "Afternoon",
        "slot.noche": "Evening",
        "slot.madrugada": "Late night",
        # Audio qualities
        "quality.HI_RES_LOSSLESS.short": "MAX",
        "quality.HI_RES_LOSSLESS.label": "MAX (Hi-Res FLAC 24-bit/192kHz)",
        "quality.LOSSLESS.short": "CD",
        "quality.LOSSLESS.label": "CD (FLAC 16-bit/44.1kHz)",
        "quality.HIGH.short": "HIGH",
        "quality.HIGH.label": "HIGH (320 kbps)",
        "quality.LOW.short": "LOW",
        "quality.LOW.label": "LOW (96 kbps)",
    },
}


# Pares de normalización para títulos de estantes de Inicio (tidalapi + dinámicos)
_HOME_EXACT_PAIRS: tuple[tuple[str, str], ...] = (
    ("Para ti", "For You"),
    ("Sugerido para vos", "Suggested for you"),
    ("Recomendado para vos", "Recommended for you"),
    ("Escuchado recientemente", "Recently played"),
    ("Mixes para vos", "Mixes for you"),
    ("Tus mixes", "My mixes"),
    ("Nuevos lanzamientos", "New releases"),
    ("Álbumes nuevos", "New albums"),
    ("Temas nuevos", "New tracks"),
    ("Álbumes populares", "Popular albums"),
    ("Álbumes que te gustarán", "Albums you'll enjoy"),
    ("Nuevas canciones recomendadas", "Recommended new tracks"),
    ("Álbumes recomendados", "Recommended albums"),
    ("Playlists que te gustarán", "Playlists you'll enjoy"),
    ("En ascenso", "Rising"),
    ("Selección editorial", "Staff picks"),
    ("Radar para vos", "Radar for you"),
    ("Más para descubrir", "More to discover"),
    ("Canciones populares", "Popular tracks"),
    ("Canciones sugeridas", "Suggested tracks"),
    ("Álbumes sugeridos", "Suggested albums"),
    ("Novedades", "New arrivals"),
)

_HOME_PREFIX_PAIRS: tuple[tuple[str, str], ...] = (
    ("Porque escuchaste", "Because you listened to"),
    ("Inspirado en", "Inspired by"),
)


def normalize_language(lang: Any) -> str:
    """Normaliza un código de idioma a `'es'` o `'en'` (fallback seguro `'es'`)."""
    if isinstance(lang, str):
        code = lang.strip().lower()
        if code in VALID_LANGUAGE_CODES:
            return code
        if code.startswith("en"):
            return "en"
        if code.startswith("es"):
            return "es"
    return DEFAULT_LANGUAGE


def get_language() -> str:
    """Devuelve el código de idioma activo (`'es'` o `'en'`)."""
    with _LANG_LOCK:
        return _ACTIVE_LANGUAGE


def set_language(lang: Any) -> str:
    """Actualiza el idioma activo globalmente y devuelve el código normalizado."""
    global _ACTIVE_LANGUAGE
    norm = normalize_language(lang)
    with _LANG_LOCK:
        _ACTIVE_LANGUAGE = norm
    return norm


def tr(key: str, *, lang: Optional[str] = None, **kwargs: Any) -> str:
    """Traduce `key` al idioma activo (o `lang`) con fallback seguro."""
    code = normalize_language(lang) if lang is not None else get_language()
    table = TRANSLATIONS.get(code) or TRANSLATIONS[DEFAULT_LANGUAGE]
    text = table.get(key)
    if text is None:
        text = TRANSLATIONS[DEFAULT_LANGUAGE].get(key)
    if text is None:
        text = TRANSLATIONS["en"].get(key, key)
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, ValueError, IndexError):
            return text
    return text


def localize_time_slot(slot: str, *, lang: Optional[str] = None) -> str:
    """Localiza una franja horaria interna (`manana`, `tarde`, `noche`, `madrugada`)."""
    clean = str(slot or "").strip().lower()
    key = f"slot.{clean}"
    if key in TRANSLATIONS[DEFAULT_LANGUAGE]:
        return tr(key, lang=lang)
    return slot or "-"


def localize_quality_option(quality_id: str, *, lang: Optional[str] = None) -> tuple[str, str]:
    """Devuelve `(short_tag, display_label)` localizado para un `quality_id`."""
    qid = (quality_id or "HI_RES_LOSSLESS").strip().upper()
    s_key = f"quality.{qid}.short"
    l_key = f"quality.{qid}.label"
    if s_key in TRANSLATIONS[DEFAULT_LANGUAGE] and l_key in TRANSLATIONS[DEFAULT_LANGUAGE]:
        return tr(s_key, lang=lang), tr(l_key, lang=lang)
    return qid[:6], qid


def localize_cache_label(cache_key: str, *, lang: Optional[str] = None) -> str:
    """Devuelve la etiqueta localizada de una categoría de caché (`covers`, `tracks`, `tts`)."""
    key = f"settings.cache_{cache_key}"
    if key in TRANSLATIONS[DEFAULT_LANGUAGE]:
        return tr(key, lang=lang)
    return cache_key


def localize_home_title(raw_title: str, *, lang: Optional[str] = None) -> str:
    """Normaliza títulos de estantes de Inicio (propios y fallback de tidalapi) al idioma activo."""
    code = normalize_language(lang) if lang is not None else get_language()
    title = str(raw_title or "").strip()
    if not title:
        return tr("home.title", lang=code)

    low = title.lower()
    target_idx = 0 if code == "es" else 1

    for es_txt, en_txt in _HOME_EXACT_PAIRS:
        if low == es_txt.lower() or low == en_txt.lower():
            return es_txt if target_idx == 0 else en_txt

    for es_pref, en_pref in _HOME_PREFIX_PAIRS:
        if low.startswith(es_pref.lower() + " "):
            rest = title[len(es_pref) :]
            return (es_pref if target_idx == 0 else en_pref) + rest
        if low.startswith(en_pref.lower() + " "):
            rest = title[len(en_pref) :]
            return (es_pref if target_idx == 0 else en_pref) + rest

    return title
