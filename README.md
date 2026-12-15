# TidalFast DJ v1.0.2

Reproductor de escritorio ultraligero (**PySide6 / Qt 6**, sin Electron ni Chromium) para **TIDAL** en alta fidelidad (**Hi-Res FLAC hasta 24-bit/192 kHz** con fallback automático a Lossless), con interfaz completa estilo **TIDAL Desktop**, consola retro **3-Deck AI DJ** estilo Winamp/SpotiFast, modo **Mini flotante (`1x/2x/4x` + Windowshade)**, skins intercambiables en vivo y **locutora DJ AI** con memoria a largo plazo (**Google Gemini** + **Microsoft Edge Neural TTS**).

---

## Características principales

- **Audio de Alta Fidelidad (`libmpv` dual + WASAPI):**
  - Instancia principal para música (`video=False`) con soporte para manifiestos **MPEG-DASH** (`HI_RES_LOSSLESS`) y URLs directas (`LOSSLESS`).
  - **Selector de dispositivo WASAPI y modo WASAPI Exclusivo (Bit-Perfect)** directo al DAC, con liberación temporal automática a WASAPI compartido durante el ducking del DJ para no cortar la voz.
  - **Ecualizador gráfico de 10 bandas (`60Hz` a `16kHz`)** en tiempo real vía filtro `lavfi` de FFmpeg con bypass bit-transparente (`OFF` / `FLAT`).
  - Instancia dedicada para la voz del DJ con **ducking suave** proporcional (`100% → duck_volume → 100%`) y limpieza automática de archivos temporales `.mp3` / `.mpd`.
- **DJ AI en vivo (`gemini-3.5-flash-lite` + `edge-tts`) con memoria a largo plazo:**
  - Curación por bloques con **8 pilares musicales**, detección de **franja horaria** (`manana`, `tarde`, `noche`, `madrugada`), aislamiento estricto de género y rotación resiliente de modelos Gemini.
  - **Memoria y anti-repetición (`dj_memory.json`):** hasta `2000` temas reproducidos (cooldown de **21 días**), `500` saltados/rechazados (cooldown de **45 días**), bloqueo de artistas recientes (**50 canciones / 48 h**) y normalización canónica para evitar repetir remasters o ediciones alternas.
  - **Precarga asíncrona al llegar a las últimas 2 canciones del bloque** en paralelo (resolución 3-pasadas en TIDAL + síntesis Edge TTS) con reintento automático, logrando transiciones inmediatas sin pausas.
- **Interfaz completa estilo TIDAL Desktop + Modo Mini Winamp (`PySide6 / Qt 6`):**
  - **Vista `Inicio` ("Para ti"):** carruseles paginados de álbumes sugeridos, radios/mixes personalizados y grilla de 3 columnas de temas recomendados con carátulas reales en caché LRU (`cover_cache/`).
  - **Sidebar izquierda:** navegación rápida (`Inicio`, `Explorar`, `AI DJ`, `Colección`) y lista desplazable de todas tus playlists con mini-carátulas (`28x28 px`).
  - **Vista `AI DJ`:** consola retro 3-Deck centrada con escenario animado reactivo, HUD RPG (`LVL`/`XP`), `DJ VOICE & VIBE`, `LOCK`, `TEST VOZ`, pedido libre por texto y lista del bloque actual.
  - **Modo Reproductor Puro (`SIN DJ`) vs. `DJ:ON`:** escucha playlists, álbumes, mixes o favoritos completos en orden sin activar al DJ AI ni Gemini, o activa el DJ cuando quieras.
  - **Botón `MINI` / `FULL`:** colapsa en tiempo real al mini-reproductor clásico flotante (`486x516 px`, con zoom `1x / 2x / 4x` y modo **Windowshade `486x46 px`**) y expande de vuelta sin interrumpir la música.
  - **Controles de volumen independientes** para Música (`MUS`) y Voz del DJ (`DJ`), selector de voz en vivo (`Francisca`, `Thalita`, `Elena`, `Dalia`, `Elvira`), ícono retro minimalista estilo TIDAL en barra de tareas + bandeja del sistema (`Tray`), y selector de skins en caliente + imágenes de fondo personalizadas (`bg_image`).

---

## Download / Descarga (Windows Portable)

Si solo quieres usar la aplicación sin instalar Python ni dependencias, descarga el paquete portable desde **[GitHub Releases](https://github.com/SantiagoArmoa-source/TidalFastDJ/releases)**:

1. Descarga **`TidalFastDJ_v1.0.2_Portable.zip`** y descomprime **todo** el contenido en una carpeta (no muevas `TidalFastDJ.exe` suelto fuera de su directorio, ya que necesita las librerías nativas compiladas, `libs/`, `skins/` y `assets/`).
2. Ejecuta **`TidalFastDJ.exe`** (no requiere instalar Python ni `libmpv` por separado).
3. En el primer arranque, vincula tu cuenta de **TIDAL** mediante el enlace **OAuth** que se abrirá en tu navegador.
4. **Opcional (para activar el DJ AI):** obtén una API key gratuita en **[Google AI Studio](https://aistudio.google.com/apikey)** (sin tarjeta ni plan pago; el modo `Auto` rota entre modelos gratuitos de Gemini/Gemma) y cárgala desde **Configuración → Cuenta y credenciales**.

---

## Instalación (desde código fuente)

### 1. Entorno Python (3.10+ 64-bit) y dependencias

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

*(Si usas el runtime portable incluido en la raíz del proyecto, puedes ejecutar directamente `.\python.cmd main_qt.py` o `.\run_app_qt.cmd`.)*

### 2. Instalar `libmpv-2.dll` (Windows)

`python-mpv` requiere la librería nativa **`libmpv-2.dll`** (misma arquitectura que tu Python, normalmente **64-bit `x86_64`**):

1. Descarga el archivo `mpv-dev-x86_64-*.7z` más reciente desde:
   - [shinchiro/mpv-winbuild-cmake Releases (GitHub)](https://github.com/shinchiro/mpv-winbuild-cmake/releases) o
   - [mpv-player-windows / libmpv (SourceForge)](https://sourceforge.net/projects/mpv-player-windows/files/libmpv/)
2. Extrae `libmpv-2.dll` del `.7z`.
3. Coloca `libmpv-2.dll` en cualquiera de estas ubicaciones:
   - `libs\libmpv-2.dll` (recomendado)
   - Raíz del proyecto (junto a `main_qt.py` o junto a `TidalFastDJ.exe`)
   - Cualquier carpeta incluida en la variable de entorno `PATH` o `LIBMPV_DIR`.

### 3. Configurar `.env`

Copia `.env.example` como `.env` y agrega tu clave de Google Gemini (obtenida en [ai.google.dev](https://ai.google.dev)):

```env
GEMINI_API_KEY=tu_clave_de_gemini
GEMINI_MODEL=gemini-3.5-flash-lite
EDGE_TTS_VOICE=pt-BR-FranciscaNeural
```

> **Nota:** Edge TTS no necesita API key. Para TIDAL, en el primer arranque se abrirá el navegador con el enlace de **OAuth Device Flow** y la sesión se guardará automáticamente en `session.json`.

### 4. Ejecutar

- **Interfaz PySide6 / Qt 6 (sin consola):** doble clic en `run_app_qt.cmd` (o `.\python.cmd main_qt.py`)
- **Tests automatizados (headless):** `.\run_tests.cmd`

---

## Atajos de teclado

*(Activos cuando la ventana tiene foco y no estás escribiendo en la consola `MOOD>`)*

| Tecla | Acción |
| :--- | :--- |
| `Espacio` | Play / Pause |
| `N` | Saltar a la siguiente canción |
| `D` | **Hablar ahora** (intervención espontánea de la DJ) |
| `Esc` | Alternar modo **Windowshade** (`486x46 px`) / salir del cuadro `MOOD>` |
| Doble clic en barra superior | Alternar modo **Windowshade** |
| Doble clic en una banda del EQ | Restablecer esa banda a `0 dB` |

---

## Cómo crear nuevos skins en `/skins`

TidalFast DJ carga automáticamente todos los archivos `.json` ubicados en la carpeta `skins/` (tanto en modo fuente como junto a `TidalFastDJ.exe`).

1. Duplica cualquiera de los 4 skins incluidos:
   - `skins/winamp_classic.json`
   - `skins/spotifast_dark.json`
   - `skins/cyber_amber.json`
   - `skins/black_magenta.json`
2. Guárdalo con un nuevo nombre, por ejemplo `skins/mi_tema.json`.
3. Edita la paleta de colores, fuentes, relieve 3D o fondo personalizado:

```json
{
  "name": "Mi Tema Retro",
  "author": "Tu Nombre",
  "window_bg": "#1A1B26",
  "panel_bg": "#24283B",
  "titlebar_bg": "#16161E",
  "titlebar_fg": "#C0CAF5",
  "lcd_bg": "#0B0D14",
  "lcd_fg": "#7AA2F7",
  "lcd_accent": "#9ECE6A",
  "lcd_dim": "#3B4261",
  "button_bg": "#2F3549",
  "button_fg": "#C0CAF5",
  "button_active_bg": "#3D59A1",
  "button_active_fg": "#FFFFFF",
  "accent_color": "#7DCFFF",
  "spectrum_low": "#7AA2F7",
  "spectrum_mid": "#BB9AF7",
  "spectrum_high": "#F7768E",
  "spectrum_peak": "#FFFFFF",
  "font_lcd": "Consolas",
  "font_ui": "Segoe UI",
  "border_relief": "raised",
  "border_width": 2,
  "bg_image": "mi_fondo.png",
  "bg_image_opacity": 0.30
}
```

- **`bg_image`**: puedes colocar una imagen (`.png`, `.jpg`, `.webp`, `.bmp`) dentro de `skins/` o usar una ruta absoluta; también puedes cargarla en vivo desde el selector superior **`Skin ▾ → Cargar imagen de fondo (BG)...`**.
- Para aplicar tu nuevo `.json` sin cerrar el reproductor ni pausar la música, abre **`Skin ▾ → Recargar carpeta /skins`**.

---

## Empaquetado en ejecutable (un solo directorio)

El proyecto incluye el script de compilación `build_exe.py` basado en **Nuitka (`--standalone`)** por defecto (compilación nativa a C, con respaldo opcional de **PyInstaller** vía `--backend pyinstaller`) para generar `TidalFastDJ_Portable/TidalFastDJ.exe` listo para usar sin terminal:

```powershell
# Build limpio redistribuible con Nuitka (solo .env.example, sin secretos ni cachés personales)
.\python.cmd build_exe.py

# Copia personal autocontenida (incluye .env, session.json, memoria y cachés locales)
.\python.cmd build_exe.py --include-secrets

# Respaldo opcional con PyInstaller (--onedir --windowed --noupx)
.\python.cmd build_exe.py --backend pyinstaller
```

El directorio resultante `dist/TidalFastDJ/` (y `TidalFastDJ_Portable/`) contiene:
- `TidalFastDJ.exe` (inicia sin ventana de consola)
- `libs/libmpv-2.dll`
- `skins/` (editable por el usuario en cualquier momento)
- `LICENSE` y `THIRD_PARTY_LICENSES.txt` (en la raíz de `TidalFastDJ_Portable/`)
- `.env.example` por defecto (o tus credenciales, memoria y cachés si pasaste `--include-secrets`)

---

## Acknowledgments & Disclaimer / Créditos y Aviso Legal

### English

**TidalFast DJ** is distributed under the **MIT License** (see [LICENSE](LICENSE)). It builds upon and dynamically links or bundles open-source third-party libraries that retain their respective licenses:

- **[tidalapi](https://github.com/tamland/python-tidal)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[PySide6 / Qt for Python](https://pyside.org)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[libmpv / mpv](https://github.com/mpv-player/mpv)** — GNU Lesser General Public License v2.1+ (**LGPL-2.1+**, or GPL-2.0+ depending on binary build flags)
- **[edge-tts](https://github.com/rany2/edge-tts)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[google-genai](https://github.com/googleapis/python-genai)** — Apache License 2.0 (**Apache-2.0**)

For the complete inventory of packaged dependencies, copyright notices, and full license texts (LGPL-3.0, GPL-3.0, LGPL-2.1, Apache-2.0, MIT, BSD, MPL-2.0, PSF-2.0), see [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).

> **Disclaimer:** TidalFast DJ is an independent, unofficial desktop client. It is not affiliated with, endorsed by, or sponsored by TIDAL or Block, Inc. All trademarks and service marks belong to their respective owners.

### Español

**TidalFast DJ** se distribuye bajo la licencia **MIT** (ver [LICENSE](LICENSE)). El proyecto utiliza, enlaza dinámicamente o empaqueta librerías de terceros de código abierto que conservan sus propias licencias:

- **[tidalapi](https://github.com/tamland/python-tidal)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[PySide6 / Qt for Python](https://pyside.org)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[libmpv / mpv](https://github.com/mpv-player/mpv)** — GNU Lesser General Public License v2.1+ (**LGPL-2.1+**, o GPL-2.0+ según los flags de compilación del binario)
- **[edge-tts](https://github.com/rany2/edge-tts)** — GNU Lesser General Public License v3.0 (**LGPL-3.0**)
- **[google-genai](https://github.com/googleapis/python-genai)** — Apache License 2.0 (**Apache-2.0**)

Para consultar el inventario completo de dependencias empaquetadas, avisos de copyright y textos íntegros de las licencias (LGPL-3.0, GPL-3.0, LGPL-2.1, Apache-2.0, MIT, BSD, MPL-2.0, PSF-2.0), consulta [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).

> **Aviso Legal:** TidalFast DJ es un cliente de escritorio independiente y no oficial. No está afiliado, respaldado ni patrocinado por TIDAL ni por Block, Inc. Todas las marcas registradas pertenecen a sus respectivos propietarios.
