# Changelog

## [1.0.0] - 2026-12-12

### Estabilidad y Arquitectura
- **Interfaz PySide6 (Qt 6) estabilizada (`main_qt.py`, `ui_qt/`):** vistas virtualizadas (`QListView` / `QTableView`), widgets pintados con `QPainter`, puente thread-safe `UIBridge` por señales Qt y bandeja del sistema `QSystemTrayIcon`.
- **Cierre limpio y tolerancia a fallos:**
  - `UserPreferences.close()` cancela el timer de debounce y persiste de forma segura al cerrar (`main_qt.py`), ignorando valores booleanos o inválidos en `update()` y capturando `(OSError, TypeError, ValueError)` en `save_now()`.
  - `QtCoverArtCache`: desconexión segura de `_decoded`, limpieza de `_inflight` ante cierres o imágenes inválidas y límite de descarga (`MAX_DOWNLOAD_BYTES = 10 MiB`) para evitar consumo excesivo de RAM.
  - `SettingsDialog`: uso de `_blocked_signals` con `try/finally`, atributo `WA_DeleteOnClose` con limpieza de referencia en `TidalFastQtWindow`, y tolerancia a snapshots malformados o ausentes.
  - `ui_qt/models.py` y `ui_qt/widgets_qt.py`: `beginResetModel()`/`endResetModel()` protegidos con `try/finally`, manejo seguro de `audio_quality=None`, `QPainter.end()` garantizado en `try/finally` para iconos vectoriales, y padding de bandas en `_EqCanvasWidget.set_state()`.
  - `VoiceEngine` y `config.py`: registro de warnings en fallos de Edge TTS o escritura de `.env`, validación de tamaño (>256 B) en fallback de caché y token `_speak_seq` de cancelación.
- **Tests headless (`QT_QPA_PLATFORM=offscreen`):** suite ampliada en `tests/test_v1_stability.py` (43 tests totales pasando al 100% con `unittest` y mocks offline).
