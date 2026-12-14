"""Script de empaquetado de TidalFast DJ en un solo directorio (PyInstaller --onedir).

Genera `dist/TidalFastDJ/TidalFastDJ.exe` listo para abrir sin consola, incluyendo:
- `libs/libmpv-2.dll`
- `skins/*.json` (editables por el usuario)
- `.env.example` (y copia `.env` / `session.json` locales si existen para uso inmediato)
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from app_icons import generate_ico_file
from config import APP_VERSION

BASE_DIR = Path(__file__).resolve().parent
DIST_APP_DIR = BASE_DIR / "dist" / "TidalFastDJ"


def _write_windows_version_file(target_dir: Path) -> Path:
    """Genera un archivo de metadatos de versión Windows (PE) para PyInstaller."""
    parts = [int(p) for p in APP_VERSION.split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    v_tuple = tuple(parts[:4])
    ver_str = ".".join(str(x) for x in v_tuple)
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
          StringStruct('CompanyName', 'TidalFast'),
          StringStruct('FileDescription', 'TidalFast AI DJ'),
          StringStruct('FileVersion', '{ver_str}'),
          StringStruct('InternalName', 'TidalFastDJ'),
          StringStruct('OriginalFilename', 'TidalFastDJ.exe'),
          StringStruct('ProductName', 'TidalFast AI DJ'),
          StringStruct('ProductVersion', '{APP_VERSION}'),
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


def _snapshot_existing_user_data() -> Path:
    """Respalda memoria y cachés existentes antes de que PyInstaller limpie `dist/TidalFastDJ`."""
    import tempfile

    staging = Path(tempfile.mkdtemp(prefix="tidalfast_preserve_"))
    sources = [DIST_APP_DIR, BASE_DIR / "TidalFastDJ_Portable", BASE_DIR]

    for fname in (".env", "session.json", "dj_memory.json", "track_cache.json", "user_prefs.json"):
        candidates = [s / fname for s in sources if (s / fname).is_file()]
        if candidates:
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            shutil.copy2(newest, staging / fname)

    for dname in ("cover_cache", "voice_cache"):
        dst = staging / dname
        dst.mkdir(parents=True, exist_ok=True)
        for s in sources:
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


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Empaqueta TidalFast DJ en un directorio con PyInstaller (--onedir --windowed)."
    )
    parser.add_argument(
        "--include-secrets",
        action="store_true",
        default=False,
        help="Incluye .env, session.json, memoria y cachés locales (solo para copia personal).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    include_secrets = bool(args.include_secrets)
    _stop_running_local_instances()
    ico_path = generate_ico_file(BASE_DIR / "assets" / "tidalfast.ico")
    version_file = _write_windows_version_file(BASE_DIR / "build")
    preserved_dir = _snapshot_existing_user_data() if include_secrets else None

    try:
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onedir",
            "--windowed",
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
            "ui_qt.settings_view_qt",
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

        print("Ejecutando PyInstaller (--onedir --windowed)...")
        result = subprocess.run(cmd, cwd=BASE_DIR)
        if result.returncode != 0:
            return result.returncode

        # Copiar recursos externos editables junto a TidalFastDJ.exe
        skins_dst = DIST_APP_DIR / "skins"
        if skins_dst.exists():
            shutil.rmtree(skins_dst)
        shutil.copytree(BASE_DIR / "skins", skins_dst)

        assets_dst = DIST_APP_DIR / "assets"
        assets_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ico_path, assets_dst / "tidalfast.ico")

        libs_dst = DIST_APP_DIR / "libs"
        libs_dst.mkdir(parents=True, exist_ok=True)
        libmpv_src = BASE_DIR / "libs" / "libmpv-2.dll"
        if not libmpv_src.is_file():
            libmpv_src = BASE_DIR / "libmpv-2.dll"
        if libmpv_src.is_file():
            shutil.copy2(libmpv_src, libs_dst / "libmpv-2.dll")
            print(f"Incluida: {libs_dst / 'libmpv-2.dll'}")
        else:
            print("AVISO: No se encontró libmpv-2.dll; colócala manualmente en dist/TidalFastDJ/libs/")

        if preserved_dir is not None:
            env_example_src = BASE_DIR / ".env.example"
            if env_example_src.is_file():
                shutil.copy2(env_example_src, DIST_APP_DIR / ".env.example")
            # Restaurar credenciales, memoria y cachés preservadas (siempre la versión más reciente)
            for data_file in (".env", "session.json", "dj_memory.json", "track_cache.json", "user_prefs.json"):
                src_file = preserved_dir / data_file
                if src_file.is_file():
                    shutil.copy2(src_file, DIST_APP_DIR / data_file)
            for cache_dir_name in ("cover_cache", "voice_cache"):
                src_dir = preserved_dir / cache_dir_name
                dst_dir = DIST_APP_DIR / cache_dir_name
                if src_dir.is_dir():
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
        else:
            for filename in get_extra_root_files(False):
                src = BASE_DIR / filename
                if src.is_file():
                    shutil.copy2(src, DIST_APP_DIR / filename)
            print(
                "Build limpio: .env, session.json, memoria y cachés personales excluidos "
                "(usa --include-secrets para copia personal autocontenida)."
            )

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
            for data_file in (".env", "session.json", "dj_memory.json", "track_cache.json", "user_prefs.json"):
                if (portable_dir / data_file).is_file():
                    print(f"Incluida memoria/caché: {portable_dir / data_file}")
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
            "  - dj_memory.json, user_prefs.json, track_cache.json, cover_cache/ y voice_cache/\n"
        )
    else:
        config_lines = (
            "  - .env.example (copia como '.env' y agrega tu GEMINI_API_KEY si deseas AI DJ;\n"
            "    la sesión de TIDAL se crea al iniciar por primera vez en session.json)\n"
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
        "  - TidalFastDJ.exe + _internal/ (todas las librerías Python compiladas)\n"
        "  - libs/libmpv-2.dll (motor de audio Hi-Res FLAC + EQ)\n"
        "  - skins/ (temas editables JSON)\n"
        "  - assets/tidalfast.ico\n"
        "  - LICENSE y THIRD_PARTY_LICENSES.txt (licencia MIT y avisos de terceros)\n"
        f"{config_lines}",
        encoding="utf-8",
    )

    print("\nEmpaquetado completado con éxito:")
    print(f"  Ejecutable dist:     {DIST_APP_DIR / 'TidalFastDJ.exe'}")
    print(f"  Carpeta portable:    {portable_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
