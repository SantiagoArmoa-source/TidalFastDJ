# Changelog

## [1.0.4] - 2026-12-22

### Novedades y Mejoras
- **Readable Tracklist Over Custom Backgrounds:** Skin-tinted dark scrim (~45% alpha) over custom backgrounds and native Qt `#AARRGGBB` translucent table rows with crisp hover/selection contrast.
- **Paginated & Separated Artist Discography:** Removed the 30-release cap via pagination (100/page, 300 ceiling with safe `offset` fallback) and split Artist Detail into 3 tabs (`Top Tracks | Albums | Singles & EPs`) with counts, clickable cards, and stack reset.
- **Per-Artist Clickable Navigation (Multi-Artist Tracks):** Individual clickable collaborator segments in both the tracklist `Artist` column and the bottom Now Playing bar without triggering accidental playback.
- **Full ES/EN `i18n` Parity & Live `retranslate_ui()`:** Display-only localization for DJ Memory curation pillars and cooldown reasons (keeping stored DB/JSON keys intact), removal of hardcoded Spanish UI strings across session/engine/brain/audio modules, and live `retranslate_ui()` updates for detail subtitles, collection headers, center status messages, and DJ Memory labels.

## [v1.0.3] - 2026-12-20

### Novedades y Mejoras
- **Cola manual, Sleep Timer y sincronización TIDAL:** cola manual (`Reproducir siguiente` / `Agregar al final`), temporizador de apagado con fade-out gradual o al finalizar el bloque, guardado del bloque activo como playlist y sincronización opcional de favoritos (♥) con TIDAL.
- **Personas DJ y memoria SQLite WAL:** migración de `DJMemory` a SQLite en modo WAL (`dj_memory.db`) con inspector, desbloqueo de pistas/artistas y exportación/importación JSON, junto con 4 personas de radio contextuales y frecuencia configurable de locución.
- **Audio Hi-Fi y precarga MPEG-DASH en RAM:** perfiles por dispositivo de salida, ReplayGain con bypass automático en WASAPI Exclusivo (Bit-Perfect), fade de transición configurable y precarga en RAM de pistas directas y segmentos MPEG-DASH sin escritura en disco.
- **Integraciones nativas y letras LRC:** integración con controles multimedia de Windows SMTC (`tidalfast_win.dll`), panel de letras sincronizadas LRC (`LRCLIB`), Discord Rich Presence y scrobbling opcional a ListenBrainz y Last.fm.
- **Motor DSP en Rust (`tidalfast_dsp`) y visualizador GPU:** análisis en segundo plano de BPM, energía y `outro_cue_sec`, captura de espectro FFT en vivo vía WASAPI loopback y shader OpenGL opcional (bloom, reflejo y celdas LED SDF con fallback seguro a `QPainter`).
- **Estabilidad y seguridad pre-release:** corrección de condiciones de carrera en sesión/monitoreo y debounce de EQ, refuerzo de guardas de cierre y atajos globales Qt, limpieza de claves legacy en `i18n.py` y actualización de `pyo3` a `0.30.1`.

## [v1.0.2] - 2026-12-15

### Novedades y Mejoras
- **Compilación nativa con Nuitka (`--standalone`):** `build_exe.py` usa ahora **Nuitka** como compilador principal (compilación a C nativo con `google.genai.types` en modo bytecode y metadatos PE nativos de Windows generados desde `APP_VERSION`), manteniendo `--backend pyinstaller` (`--noupx`, `--specpath build/pyinstaller`) como respaldo.
- **Traducción en vivo de skins integrados (ES/EN):** las descripciones de los 4 skins integrados (`Winamp Classic`, `SpotiFast Dark`, `Cyber Amber`, `Black Magenta`) en **Configuración → Apariencia** se retraducen dinámicamente con `i18n.py`, preservando el campo `"description"` del `.json` para skins externos personalizados.
- **Versión dinámica en la bandeja del sistema:** los tooltips de `QSystemTrayIcon` ahora toman `APP_VERSION` dinámicamente desde `config.py`.
- **Limpieza de código y dependencias:** eliminados símbolos/imports muertos y residuos legacy de Tkinter, depurado `requirements.txt` (solo dependencias directas de ejecución) y separado el entorno de compilación/testing en `requirements-dev.txt`.

## [1.0.1] - 2026-12-14

### Novedades y Mejoras
- **Selector cerrado `GEMINI_MODEL` y modo Auto:** desplegable no editable (`setEditable(False)`) en **Configuración → Cuenta y credenciales** que preserva el identificador interno (`itemData`, como `"auto"`), normaliza etiquetas Auto en backend (`config.py`, `dj_brain.py`) e integra modelos personalizados existentes en `.env`.
- **Licencias de terceros y créditos:** documentación completa en `THIRD_PARTY_LICENSES.txt` (cubriendo `tidalapi`, `PySide6`, `libmpv`, `edge-tts` y `google-genai`), sección bilingüe de créditos y aviso legal en `README.md` e inclusión automática en el paquete portable.
- **Versión y empaquetado:** actualización de metadatos de la aplicación y enlaces de descarga portable a `v1.0.1`.

## [1.0.0] - 2026-12-12

### Novedades y Funcionalidades
- **Vista dedicada de Configuración (`ui_qt/settings_view_qt.py`):** apartados organizados para Cuenta y credenciales, Sonido y EQ de 10 bandas, Apariencia, Gestión de caché y Voces TTS.
- **Feed "Para ti" personalizado:** inicio adaptado al historial musical del usuario con carruseles de álbumes, mixes y temas recomendados.
- **Precarga en RAM (~10s):** buffer anticipado de la siguiente pista para transiciones sin pausas ni escritura innecesaria en disco.
- **Comportamiento de ventana estilo Discord:** opción configurable de minimizar/cerrar a la bandeja del sistema (`Tray`).
- **Soporte bilingüe ES/EN en vivo:** traducción dinámica completa mediante `i18n.py` y `retranslate_ui()`.

### Estabilidad y Arquitectura
- **Interfaz PySide6 (Qt 6) estabilizada (`main_qt.py`, `ui_qt/`):** vistas virtualizadas (`QListView` / `QTableView`), widgets pintados con `QPainter`, puente thread-safe `UIBridge` por señales Qt y bandeja del sistema `QSystemTrayIcon`.
- **Cierre limpio y tolerancia a fallos:**
  - `UserPreferences.close()` cancela el timer de debounce y persiste de forma segura al cerrar (`main_qt.py`), ignorando valores booleanos o inválidos en `update()` y capturando `(OSError, TypeError, ValueError)` en `save_now()`.
  - `QtCoverArtCache`: desconexión segura de `_decoded`, limpieza de `_inflight` ante cierres o imágenes inválidas y límite de descarga (`MAX_DOWNLOAD_BYTES = 10 MiB`) para evitar consumo excesivo de RAM.
  - `SettingsDialog`: uso de `_blocked_signals` con `try/finally`, atributo `WA_DeleteOnClose` con limpieza de referencia en `TidalFastQtWindow`, y tolerancia a snapshots malformados o ausentes.
  - `ui_qt/models.py` y `ui_qt/widgets_qt.py`: `beginResetModel()`/`endResetModel()` protegidos con `try/finally`, manejo seguro de `audio_quality=None`, `QPainter.end()` garantizado en `try/finally` para iconos vectoriales, y padding de bandas en `_EqCanvasWidget.set_state()`.
  - `VoiceEngine` y `config.py`: registro de warnings en fallos de Edge TTS o escritura de `.env`, validación de tamaño (>256 B) en fallback de caché y token `_speak_seq` de cancelación.
- **Tests headless (`QT_QPA_PLATFORM=offscreen`):** suite ampliada en `tests/test_v1_stability.py` (43 tests totales pasando al 100% con `unittest` y mocks offline).
