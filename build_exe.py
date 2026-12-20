"""Script de empaquetado de TidalFast DJ en un solo directorio (Nuitka --standalone / PyInstaller --onedir).

Genera `TidalFastDJ_Portable/TidalFastDJ.exe` listo para abrir sin consola, incluyendo:
- `libs/libmpv-2.dll`
- `skins/*.json` (editables por el usuario)
- `assets/tidalfast.ico`
- `.env.example`, `README.md`, `LICENSE`, `THIRD_PARTY_LICENSES.txt` y `LEEME_PORTABLE.txt`
- (opcional con `--include-secrets`: `.env`, `session.json`, memoria y cachés locales)
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Optional

from app_icons import generate_ico_file
from config import APP_VERSION

BASE_DIR = Path(__file__).resolve().parent
DIST_APP_DIR = BASE_DIR / "dist" / "TidalFastDJ"
NUITKA_BUILD_DIR = BASE_DIR / "build" / "nuitka"

COMPANY_NAME = "Santiago Armoa"
PRODUCT_NAME = "TidalFast DJ"
FILE_DESCRIPTION = "TidalFast DJ - Desktop TIDAL Player"
COPYRIGHT_TEXT = "Copyright (c) 2026 Santiago Armoa (MIT License)"

USER_DATA_FILES: tuple[str, ...] = (
    ".env",
    "session.json",
    "dj_memory.db",
    "dj_memory.json",
    "track_cache.json",
    "user_prefs.json",
)
SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm")

NUITKA_INCLUDE_MODULES: tuple[str, ...] = (
    "tidalapi",
    "google.genai",
    "edge_tts",
    "requests",
)

NUITKA_BYTECODE_MODULES: tuple[str, ...] = (
    "google.genai.types",
)

NUITKA_NOFOLLOW_IMPORTS: tuple[str, ...] = (
    "tkinter",
    "_tkinter",
    "PIL.ImageTk",
    "hypothesis",
    "pytest",
)


def get_windows_version_tuple(version: str = APP_VERSION) -> tuple[int, int, int, int]:
    """Convierte `APP_VERSION` (`X.Y.Z`) a tupla de 4 enteros `(X, Y, Z, 0)`."""
    parts = [int(p) for p in version.split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def get_windows_version_str(version: str = APP_VERSION) -> str:
    """Devuelve la versión en formato Windows `X.Y.Z.0`."""
    return ".".join(str(x) for x in get_windows_version_tuple(version))


def _write_windows_version_file(target_dir: Path) -> Path:
    """Genera un archivo de metadatos de versión Windows (PE) para PyInstaller."""
    v_tuple = get_windows_version_tuple(APP_VERSION)
    ver_str = get_windows_version_str(APP_VERSION)
    target_dir.mkdir(parents=True, exist_ok=True)
    ver_file = target_dir / "version_info.txt"
    ver_file.write_text(
        f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v_tuple},
    prodvers={v_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', '{COMPANY_NAME}'),
          StringStruct('FileDescription', '{FILE_DESCRIPTION}'),
          StringStruct('FileVersion', '{ver_str}'),
          StringStruct('InternalName', 'TidalFastDJ'),
          StringStruct('LegalCopyright', '{COPYRIGHT_TEXT}'),
          StringStruct('OriginalFilename', 'TidalFastDJ.exe'),
          StringStruct('ProductName', '{PRODUCT_NAME}'),
          StringStruct('ProductVersion', '{ver_str}'),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""",
        encoding="utf-8",
    )
    return ver_file


def _stop_running_local_instances() -> None:
    """Cierra instancias locales de TidalFastDJ.exe en dist/ o portable antes de reempaquetar."""
    if sys.platform != "win32":
        return
    dist_prefix = str(DIST_APP_DIR).replace("'", "''")
    port_prefix = str(BASE_DIR / "TidalFastDJ_Portable").replace("'", "''")
    ps_script = (
        "$procs = Get-Process -Name 'TidalFastDJ' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Path -and ($_.Path.StartsWith('" + dist_prefix + "', [System.StringComparison]::OrdinalIgnoreCase) "
        "-or $_.Path.StartsWith('" + port_prefix + "', [System.StringComparison]::OrdinalIgnoreCase)) }; "
        "if ($procs) { "
        "  foreach ($p in $procs) { try { $null = $p.CloseMainWindow() } catch {} }; "
        "  $deadline = (Get-Date).AddMilliseconds(2500); "
        "  while ((Get-Date) -lt $deadline -and ($procs | Where-Object { -not $_.HasExited })) { Start-Sleep -Milliseconds 150 }; "
        "  foreach ($p in $procs) { if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } }; "
        "  Start-Sleep -Milliseconds 800 "
        "}"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def _db_bundle_mtime(db_path: Path) -> float:
    """Devuelve el mtime más reciente considerando el `.db` y sus sidecars `-wal`/`-shm`."""
    candidates = [db_path] + [db_path.with_name(f"{db_path.name}{suf}") for suf in SQLITE_SIDECAR_SUFFIXES]
    return max(p.stat().st_mtime for p in candidates if p.is_file())


def _snapshot_sqlite_db(src_db: Path, dst_db: Path) -> None:
    """Crea una copia consistente de `dj_memory.db` (con WAL incluido) mediante SQLite backup API."""
    try:
        src_uri = f"{src_db.resolve().as_uri()}?mode=ro"
        with (
            closing(sqlite3.connect(src_uri, uri=True, timeout=5.0)) as src_conn,
            closing(sqlite3.connect(dst_db, timeout=5.0)) as dst_conn,
        ):
            src_conn.backup(dst_conn)
    except (sqlite3.Error, ValueError):
        if dst_db.exists():
            dst_db.unlink(missing_ok=True)
        shutil.copy2(src_db, dst_db)
        for suf in SQLITE_SIDECAR_SUFFIXES:
            sidecar = src_db.with_name(f"{src_db.name}{suf}")
            if sidecar.is_file():
                shutil.copy2(sidecar, dst_db.with_name(f"{dst_db.name}{suf}"))


def _snapshot_existing_user_data(sources: Optional[list[Path]] = None) -> Path:
    """Respalda memoria y cachés existentes antes de limpiar `dist/TidalFastDJ` o `TidalFastDJ_Portable`."""
    import tempfile

    staging = Path(tempfile.mkdtemp(prefix="tidalfast_preserve_"))
    search_sources = sources if sources is not None else [DIST_APP_DIR, BASE_DIR / "TidalFastDJ_Portable", BASE_DIR]

    for fname in USER_DATA_FILES:
        candidates = [s / fname for s in search_sources if (s / fname).is_file()]
        if not candidates:
            continue
        if fname == "dj_memory.db":
            newest = max(candidates, key=_db_bundle_mtime)
            _snapshot_sqlite_db(newest, staging / fname)
        else:
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            shutil.copy2(newest, staging / fname)

    for dname in ("cover_cache", "voice_cache"):
        dst = staging / dname
        dst.mkdir(parents=True, exist_ok=True)
        for s in search_sources:
            src_d = s / dname
            if src_d.is_dir():
                for item in src_d.iterdir():
                    if item.is_file():
                        target = dst / item.name
                        if not target.exists() or item.stat().st_mtime > target.stat().st_mtime:
                            shutil.copy2(item, target)
    return staging


def get_extra_root_files(include_secrets: bool) -> tuple[str, ...]:
    """Devuelve los archivos de configuración raíz a incluir según `--include-secrets`."""
    if include_secrets:
        return (".env.example", ".env", "session.json")
    return (".env.example",)


def get_portable_doc_files() -> tuple[str, ...]:
    """Devuelve la documentación y licencias que se copian en la raíz de `TidalFastDJ_Portable/`."""
    return ("README.md", "LICENSE", "THIRD_PARTY_LICENSES.txt")


def build_nuitka_command(
    ico_path: Path,
    output_dir: Optional[Path] = None,
    version: str = APP_VERSION,
) -> list[str]:
    """Construye la línea de comandos de Nuitka (`--standalone`, sin `--onefile`)."""
    ver_str = get_windows_version_str(version)
    out_dir = output_dir if output_dir is not None else NUITKA_BUILD_DIR

    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--assume-yes-for-downloads",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={ico_path}",
        "--output-filename=TidalFastDJ.exe",
        f"--output-dir={out_dir}",
        "--enable-plugin=pyside6",
        f"--company-name={COMPANY_NAME}",
        f"--product-name={PRODUCT_NAME}",
        f"--file-version={ver_str}",
        f"--product-version={ver_str}",
        f"--file-description={FILE_DESCRIPTION}",
        f"--copyright={COPYRIGHT_TEXT}",
    ]

    for mod in NUITKA_INCLUDE_MODULES:
        cmd.append(f"--include-module={mod}")

    for mod in NUITKA_BYTECODE_MODULES:
        cmd.append(f"--noinclude-custom-mode={mod}:bytecode")

    for mod in NUITKA_NOFOLLOW_IMPORTS:
        cmd.append(f"--nofollow-import-to={mod}")

    cmd.append(str(BASE_DIR / "main_qt.py"))
    return cmd


def build_pyinstaller_command(ico_path: Path, version_file: Path) -> list[str]:
    """Construye la línea de comandos de respaldo de PyInstaller (`--onedir --windowed --noupx`)."""
    return [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--noupx",
        "--specpath",
        str(BASE_DIR / "build" / "pyinstaller"),
        "--name",
        "TidalFastDJ",
        "--icon",
        str(ico_path),
        "--version-file",
        str(version_file),
        "--collect-data",
        "certifi",
        "--hidden-import",
        "google.genai",
        "--hidden-import",
        "google.genai.types",
        "--hidden-import",
        "requests",
        "--hidden-import",
        "edge_tts",
        "--hidden-import",
        "tidalapi",
        "--hidden-import",
        "mpv",
        "--hidden-import",
        "ui.callbacks",
        "--hidden-import",
        "ui_qt.main_window",
        "--hidden-import",
        "ui_qt.models",
        "--hidden-import",
        "ui_qt.widgets_qt",
        "--hidden-import",
        "ui_qt.dj_console_qt",
        "--hidden-import",
        "ui_qt.browser_views_qt",
        "--hidden-import",
        "ui_qt.settings_view_qt",
        "--hidden-import",
        "ui_qt.settings_tabs",
        "--hidden-import",
        "ui_qt.settings_tabs.common",
        "--hidden-import",
        "ui_qt.settings_tabs.account_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.appearance_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.audio_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.cache_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.integrations_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.memory_tab",
        "--hidden-import",
        "ui_qt.settings_tabs.voices_tab",
        "--hidden-import",
        "ui_qt.lyrics_panel_qt",
        "--hidden-import",
        "windows_media",
        "--hidden-import",
        "lyrics_service",
        "--hidden-import",
        "integrations",
        "--hidden-import",
        "audio_analyzer",
        "--hidden-import",
        "loopback_spectrum",
        "--hidden-import",
        "track_preloader",
        "--hidden-import",
        "cache_manager",
        "--hidden-import",
        "ui_qt.theme_qss",
        "--hidden-import",
        "ui_qt.cover_cache_qt",
        # Excluir módulos pesados/dev/legacy no utilizados para mantener liviano el paquete
        *[
            arg
            for mod in (
                "hypothesis",
                "pytest",
                "mypy",
                "unittest",
                "pydoc",
                "doctest",
                "tkinter",
                "_tkinter",
                "PIL.ImageTk",
                "matplotlib",
                "numpy",
                "scipy",
                "pandas",
                "PySide6.QtWebEngineCore",
                "PySide6.QtWebEngineWidgets",
                "PySide6.QtWebEngineQuick",
                "PySide6.Qt3DCore",
                "PySide6.Qt3DRender",
                "PySide6.Qt3DInput",
                "PySide6.Qt3DLogic",
                "PySide6.Qt3DExtras",
                "PySide6.QtQml",
                "PySide6.QtQuick",
                "PySide6.QtQuickWidgets",
                "PySide6.QtQuick3D",
                "PySide6.QtMultimedia",
                "PySide6.QtMultimediaWidgets",
                "PySide6.QtPdf",
                "PySide6.QtPdfWidgets",
                "PySide6.QtCharts",
                "PySide6.QtDataVisualization",
                "PySide6.QtBluetooth",
                "PySide6.QtNfc",
                "PySide6.QtPositioning",
                "PySide6.QtSensors",
                "PySide6.QtSerialPort",
                "PySide6.QtSql",
                "PySide6.QtTest",
                "PySide6.QtXml",
                "PySide6.QtDesigner",
                "PySide6.QtHelp",
                "PySide6.QtOpenGL",
                "PySide6.QtOpenGLWidgets",
                "PySide6.QtPrintSupport",
                "PySide6.QtSvg",
                "PySide6.QtSvgWidgets",
                "PySide6.QtWebChannel",
                "PySide6.QtWebSockets",
            )
            for arg in ("--exclude-module", mod)
        ],
        str(BASE_DIR / "main_qt.py"),
    ]


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Empaqueta TidalFast DJ en un directorio portable (Nuitka por defecto o PyInstaller)."
    )
    parser.add_argument(
        "--backend",
        choices=("nuitka", "pyinstaller"),
        default="nuitka",
        help="Compilador a utilizar: 'nuitka' (por defecto, nativo C) o 'pyinstaller' (respaldo).",
    )
    parser.add_argument(
        "--include-secrets",
        action="store_true",
        default=False,
        help="Incluye .env, session.json, memoria y cachés locales (solo para copia personal).",
    )
    return parser.parse_args(argv)


def _find_tidalfast_dsp_pyd() -> Optional[Path]:
    """Localiza el módulo compilado opcional `tidalfast_dsp*.pyd` si existe."""
    search_dirs = (BASE_DIR, BASE_DIR / "libs", BASE_DIR / "tidalfast_dsp")
    for directory in search_dirs:
        if directory.is_dir():
            matches = sorted(directory.glob("tidalfast_dsp*.pyd"))
            if matches:
                return matches[0]
    spec = importlib.util.find_spec("tidalfast_dsp")
    if spec is not None and spec.origin:
        origin_path = Path(spec.origin)
        if origin_path.is_file() and origin_path.suffix.lower() == ".pyd":
            return origin_path
        if origin_path.name == "__init__.py" and origin_path.parent.is_dir():
            matches = sorted(origin_path.parent.glob("tidalfast_dsp*.pyd"))
            if matches:
                return matches[0]
    return None


def _copy_runtime_resources(
    target_dir: Path,
    ico_path: Path,
    preserved_dir: Optional[Path],
) -> None:
    """Copia skins, icono, libmpv-2.dll y archivos de configuración/usuario al directorio destino."""
    skins_dst = target_dir / "skins"
    if skins_dst.exists():
        shutil.rmtree(skins_dst)
    shutil.copytree(BASE_DIR / "skins", skins_dst)

    assets_dst = target_dir / "assets"
    assets_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ico_path, assets_dst / "tidalfast.ico")

    libs_dst = target_dir / "libs"
    libs_dst.mkdir(parents=True, exist_ok=True)
    libmpv_src = BASE_DIR / "libs" / "libmpv-2.dll"
    if not libmpv_src.is_file():
        libmpv_src = BASE_DIR / "libmpv-2.dll"
    if libmpv_src.is_file():
        shutil.copy2(libmpv_src, libs_dst / "libmpv-2.dll")
        print(f"Incluida: {libs_dst / 'libmpv-2.dll'}")
    else:
        print(f"AVISO: No se encontró libmpv-2.dll; colócala manualmente en {libs_dst}/")

    smtc_src = BASE_DIR / "libs" / "tidalfast_win.dll"
    if not smtc_src.is_file():
        smtc_src = BASE_DIR / "tidalfast_win.dll"
    if smtc_src.is_file():
        shutil.copy2(smtc_src, libs_dst / "tidalfast_win.dll")
        print(f"Incluida: {libs_dst / 'tidalfast_win.dll'}")
    else:
        print("INFO: tidalfast_win.dll no encontrada (opcional; SMTC usará fallback no-op).")

    dsp_pyd_src = _find_tidalfast_dsp_pyd()
    if dsp_pyd_src is not None and dsp_pyd_src.is_file():
        shutil.copy2(dsp_pyd_src, target_dir / dsp_pyd_src.name)
        print(f"Incluida: {target_dir / dsp_pyd_src.name}")
    else:
        print("INFO: tidalfast_dsp*.pyd no encontrado (opcional; análisis DSP usará fallback no-op).")

    if preserved_dir is not None:
        env_example_src = BASE_DIR / ".env.example"
        if env_example_src.is_file():
            shutil.copy2(env_example_src, target_dir / ".env.example")
        for data_file in USER_DATA_FILES:
            src_file = preserved_dir / data_file
            if src_file.is_file():
                dst_file = target_dir / data_file
                shutil.copy2(src_file, dst_file)
                if data_file == "dj_memory.db":
                    for suf in SQLITE_SIDECAR_SUFFIXES:
                        sidecar_src = preserved_dir / f"{data_file}{suf}"
                        sidecar_dst = target_dir / f"{data_file}{suf}"
                        if sidecar_src.is_file():
                            shutil.copy2(sidecar_src, sidecar_dst)
                        elif sidecar_dst.exists():
                            sidecar_dst.unlink(missing_ok=True)
        for cache_dir_name in ("cover_cache", "voice_cache"):
            src_dir = preserved_dir / cache_dir_name
            dst_dir = target_dir / cache_dir_name
            if src_dir.is_dir():
                shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
    else:
        for filename in get_extra_root_files(False):
            src = BASE_DIR / filename
            if src.is_file():
                shutil.copy2(src, target_dir / filename)
        print(
            "Build limpio: .env, session.json, memoria y cachés personales excluidos "
            "(usa --include-secrets para copia personal autocontenida)."
        )


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    backend = str(args.backend)
    include_secrets = bool(args.include_secrets)
    _stop_running_local_instances()
    ico_path = generate_ico_file(BASE_DIR / "assets" / "tidalfast.ico")
    preserved_dir = _snapshot_existing_user_data() if include_secrets else None

    try:
        if backend == "nuitka":
            NUITKA_BUILD_DIR.mkdir(parents=True, exist_ok=True)
            cmd = build_nuitka_command(ico_path, output_dir=NUITKA_BUILD_DIR)
            print("Ejecutando Nuitka (--standalone)...")
            result = subprocess.run(cmd, cwd=BASE_DIR)
            if result.returncode != 0:
                return result.returncode

            nuitka_dist_dir = NUITKA_BUILD_DIR / "main_qt.dist"
            if not nuitka_dist_dir.is_dir():
                print(f"ERROR: No se encontró la salida de Nuitka en {nuitka_dist_dir}")
                return 1

            if DIST_APP_DIR.exists():
                shutil.rmtree(DIST_APP_DIR)
            DIST_APP_DIR.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(nuitka_dist_dir, DIST_APP_DIR)
        else:
            version_file = _write_windows_version_file(BASE_DIR / "build")
            cmd = build_pyinstaller_command(ico_path, version_file)
            print("Ejecutando PyInstaller (--onedir --windowed --noupx)...")
            result = subprocess.run(cmd, cwd=BASE_DIR)
            if result.returncode != 0:
                return result.returncode

        _copy_runtime_resources(DIST_APP_DIR, ico_path, preserved_dir)

        # Crear carpeta portable completa lista para llevar
        portable_dir = BASE_DIR / "TidalFastDJ_Portable"
        if portable_dir.exists():
            shutil.rmtree(portable_dir)
        shutil.copytree(DIST_APP_DIR, portable_dir)
        for doc_name in get_portable_doc_files():
            doc_src = BASE_DIR / doc_name
            if doc_src.is_file():
                shutil.copy2(doc_src, portable_dir / doc_name)

        if include_secrets:
            for data_file in USER_DATA_FILES:
                if (portable_dir / data_file).is_file():
                    print(f"Incluida memoria/caché: {portable_dir / data_file}")
                if data_file == "dj_memory.db":
                    for suf in SQLITE_SIDECAR_SUFFIXES:
                        sidecar_path = portable_dir / f"{data_file}{suf}"
                        if sidecar_path.is_file():
                            print(f"Incluido sidecar SQLite: {sidecar_path}")
            for cache_dir_name in ("cover_cache", "voice_cache"):
                dst_dir = portable_dir / cache_dir_name
                dst_dir.mkdir(parents=True, exist_ok=True)
                count = sum(1 for _ in dst_dir.rglob("*") if _.is_file())
                print(f"Incluida caché {cache_dir_name}/ ({count} archivos)")
    finally:
        if preserved_dir is not None:
            shutil.rmtree(preserved_dir, ignore_errors=True)

    if include_secrets:
        config_lines = (
            "  - .env y session.json (configuración y sesión TIDAL)\n"
            "  - dj_memory.db, dj_memory.json, user_prefs.json, track_cache.json, cover_cache/ y voice_cache/\n"
        )
    else:
        config_lines = (
            "  - .env.example (copia como '.env' y agrega tu GEMINI_API_KEY si deseas AI DJ;\n"
            "    la sesión de TIDAL se crea al iniciar por primera vez en session.json)\n"
        )

    runtime_line = (
        "  - TidalFastDJ.exe + librerías nativas compiladas con Nuitka\n"
        if backend == "nuitka"
        else "  - TidalFastDJ.exe + _internal/ (todas las librerías Python compiladas)\n"
    )

    readme_portable = portable_dir / "LEEME_PORTABLE.txt"
    readme_portable.write_text(
        "TidalFast AI DJ — Edición Portable\n"
        "==================================\n\n"
        "Esta carpeta es 100% autocontenida (no requiere instalar Python ni dependencias).\n"
        "Puedes copiar o mover toda la carpeta 'TidalFastDJ_Portable' a otro disco o PC.\n\n"
        "Cómo iniciar:\n"
        "  - Haz doble clic en TidalFastDJ.exe\n\n"
        "Contenido incluido:\n"
        f"{runtime_line}"
        "  - libs/libmpv-2.dll (motor de audio Hi-Res FLAC + EQ)\n"
        "  - skins/ (temas editables JSON)\n"
        "  - assets/tidalfast.ico\n"
        "  - LICENSE y THIRD_PARTY_LICENSES.txt (licencia MIT y avisos de terceros)\n"
        f"{config_lines}",
        encoding="utf-8",
    )

    print(f"\nEmpaquetado completado con éxito ({backend}):")
    print(f"  Ejecutable dist:     {DIST_APP_DIR / 'TidalFastDJ.exe'}")
    print(f"  Carpeta portable:    {portable_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
