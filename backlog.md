# TidalFast DJ — Backlog (Post v1.0.0)

Ideas y mejoras futuras fuera del alcance de v1.0.0:

- **Modularización adicional de UI:**
  - Extraer la consola 3-Deck del DJ a `ui/dj_console.py`.
  - Extraer vistas de navegación (`Inicio`, `Colección`, `Búsqueda`, `Detalle`) a `ui/views.py`.
- **Integraciones opcionales:**
  - Sincronizar el botón `♥` con los favoritos reales de TIDAL (opcional desde `CFG`).
  - Soporte de teclas multimedia globales en Windows (`MediaPlayPause`, `MediaNextTrack`, `MediaPrevTrack`).
  - Exportar/importar historial y estadísticas de `dj_memory.json`.
- **Calidad y tooling:**
  - Agregar configuración `pyproject.toml` con `ruff` y `mypy`/`pyright` en CI.
