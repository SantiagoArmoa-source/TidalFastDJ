# TidalFast DJ — Backlog (Post v1.0.0)

Ideas y mejoras futuras fuera del alcance de v1.0.0:

- **Modularización adicional de UI:**
  - `ui_qt/dj_console_qt.py` ya está extraído (consola 3-Deck del DJ).
  - Phase 0B completada: vistas de navegación extraídas a `ui_qt/browser_views_qt.py` y constructores de sub-apartados de Configuración extraídos a `ui_qt/settings_tabs/`.
- **Integraciones opcionales:**
  - Sincronizar el botón `♥` con los favoritos reales de TIDAL (opcional desde `CFG`).
  - Soporte de teclas multimedia globales en Windows (`MediaPlayPause`, `MediaNextTrack`, `MediaPrevTrack`).
  - Exportar/importar historial y estadísticas de `dj_memory` (`export_json`/`import_json` agregados en Phase 0A sobre SQLite WAL).
- **Calidad y tooling:**
  - Configuración `pyproject.toml` (`ruff` y `mypy`) agregada en Phase 0A; integrar ejecución en CI.
