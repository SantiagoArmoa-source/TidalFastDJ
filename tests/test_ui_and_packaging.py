from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_exe
from config import APP_VERSION
from skin_manager import SkinManager


class UIAndPackagingTests(unittest.TestCase):
    def test_skin_manager_custom_bg_property(self) -> None:
        sm = SkinManager()
        self.assertEqual(sm.custom_bg_image, "")

    def test_skin_manager_set_custom_bg_rejects_disallowed_extensions_and_thread_safe(self) -> None:
        import tempfile
        import threading

        with tempfile.TemporaryDirectory(prefix="tf_skin_ext_") as tmp:
            tmp_dir = Path(tmp)
            valid_png = tmp_dir / "background.png"
            valid_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            bad_txt = tmp_dir / "notes.txt"
            bad_txt.write_text("not an image", encoding="utf-8")
            bad_exe = tmp_dir / "payload.exe"
            bad_exe.write_bytes(b"MZ\x90\x00")
            no_ext = tmp_dir / "plainfile"
            no_ext.write_bytes(b"\x00" * 16)

            sm = SkinManager(skins_dir=tmp_dir / "skins")
            sm.set_custom_bg_image(valid_png)
            valid_override = sm.custom_bg_image
            self.assertEqual(Path(valid_override).resolve(), valid_png.resolve())

            for bad_path in (bad_txt, bad_exe, no_ext):
                with self.assertRaises(ValueError):
                    sm.set_custom_bg_image(bad_path)
            self.assertEqual(sm.custom_bg_image, valid_override)

            errors: list[Exception] = []
            barrier = threading.Barrier(4)
            available_ids = [s.skin_id for s in sm.list_skins()]

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for step in range(25):
                        sm.select_skin(available_ids[(idx + step) % len(available_ids)])
                        sm.list_skins()
                        _ = sm.active_skin
                        sm.set_custom_bg_image(valid_png if step % 2 == 0 else None)
                        sm.cycle_skin()
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
            self.assertEqual(errors, [])

    def test_build_exe_defaults_to_nuitka_and_excludes_secrets(self) -> None:
        default_args = build_exe.parse_args([])
        self.assertEqual(default_args.backend, "nuitka")
        self.assertFalse(default_args.include_secrets)
        self.assertEqual(build_exe.get_extra_root_files(False), (".env.example",))

        pyinstaller_args = build_exe.parse_args(["--backend", "pyinstaller", "--include-secrets"])
        self.assertEqual(pyinstaller_args.backend, "pyinstaller")
        self.assertTrue(pyinstaller_args.include_secrets)
        self.assertEqual(
            build_exe.get_extra_root_files(True),
            (".env.example", ".env", "session.json"),
        )

    def test_nuitka_command_metadata_inclusions_and_exclusions(self) -> None:
        ico_path = ROOT / "assets" / "tidalfast.ico"
        expected_ver = build_exe.get_windows_version_str(APP_VERSION)
        cmd = build_exe.build_nuitka_command(ico_path)

        self.assertIn("nuitka", cmd)
        self.assertIn("--standalone", cmd)
        self.assertNotIn("--onefile", cmd)
        self.assertIn("--assume-yes-for-downloads", cmd)
        self.assertIn("--windows-console-mode=disable", cmd)
        self.assertIn(f"--windows-icon-from-ico={ico_path}", cmd)
        self.assertIn("--output-filename=TidalFastDJ.exe", cmd)
        self.assertIn("--enable-plugin=pyside6", cmd)

        # Metadatos nativos de Windows
        self.assertIn("--company-name=Santiago Armoa", cmd)
        self.assertIn("--product-name=TidalFast DJ", cmd)
        self.assertIn(f"--file-version={expected_ver}", cmd)
        self.assertIn(f"--product-version={expected_ver}", cmd)
        self.assertIn("--file-description=TidalFast DJ - Desktop TIDAL Player", cmd)
        self.assertIn("--copyright=Copyright (c) 2026 Santiago Armoa (MIT License)", cmd)
        self.assertRegex(expected_ver, r"^\d+\.\d+\.\d+\.0$")

        # Inclusiones explícitas para módulos con carga diferida (LazyModule)
        for mod in ("tidalapi", "google.genai", "edge_tts", "requests"):
            self.assertIn(f"--include-module={mod}", cmd)
        self.assertIn("--noinclude-custom-mode=google.genai.types:bytecode", cmd)

        # Exclusiones defensivas
        for mod in ("tkinter", "_tkinter", "PIL.ImageTk", "hypothesis", "pytest"):
            self.assertIn(f"--nofollow-import-to={mod}", cmd)

        self.assertEqual(cmd[-1], str(ROOT / "main_qt.py"))

    def test_pyinstaller_fallback_command_has_noupx_and_version_file(self) -> None:
        ico_path = ROOT / "assets" / "tidalfast.ico"
        ver_file = ROOT / "build" / "version_info.txt"
        cmd = build_exe.build_pyinstaller_command(ico_path, ver_file)

        self.assertIn("PyInstaller", cmd)
        self.assertIn("--onedir", cmd)
        self.assertIn("--windowed", cmd)
        self.assertIn("--noupx", cmd)
        self.assertIn("--specpath", cmd)
        self.assertIn(str(ROOT / "build" / "pyinstaller"), cmd)
        self.assertIn("--version-file", cmd)
        self.assertIn(str(ver_file), cmd)
        self.assertEqual(cmd[-1], str(ROOT / "main_qt.py"))

    def test_windows_version_file_generation_uses_app_version(self) -> None:
        import tempfile

        expected_ver = build_exe.get_windows_version_str(APP_VERSION)
        with tempfile.TemporaryDirectory(prefix="tf_verinfo_") as tmp:
            ver_file = build_exe._write_windows_version_file(Path(tmp))
            self.assertTrue(ver_file.is_file())
            content = ver_file.read_text(encoding="utf-8")
            self.assertIn(expected_ver, content)
            self.assertIn("Santiago Armoa", content)
            self.assertIn("TidalFast DJ", content)

    def test_third_party_licenses_and_portable_packaging(self) -> None:
        licenses_path = ROOT / "THIRD_PARTY_LICENSES.txt"
        self.assertTrue(licenses_path.is_file(), "THIRD_PARTY_LICENSES.txt debe existir en la raíz")
        content = licenses_path.read_text(encoding="utf-8")
        self.assertGreater(len(content), 20_000)
        self.assertIn("GNU LESSER GENERAL PUBLIC LICENSE", content)
        self.assertIn("Version 3, 29 June 2007", content)
        self.assertIn("GNU GENERAL PUBLIC LICENSE", content)
        self.assertIn("Version 2.1, February 1999", content)
        self.assertIn("Apache License", content)
        self.assertIn("libmpv-2.dll", content)

        portable_docs = build_exe.get_portable_doc_files()
        self.assertIn("README.md", portable_docs)
        self.assertIn("LICENSE", portable_docs)
        self.assertIn("THIRD_PARTY_LICENSES.txt", portable_docs)
        for doc in portable_docs:
            self.assertTrue((ROOT / doc).is_file(), f"Falta documento portable requerido: {doc}")
        self.assertTrue((ROOT / ".env.example").is_file())

    def test_snapshot_and_copy_runtime_resources_handles_sqlite_db_and_clean_build(self) -> None:
        import shutil
        import sqlite3
        import tempfile
        from contextlib import closing
        from dj_memory import DJMemory

        self.assertIn("dj_memory.db", build_exe.USER_DATA_FILES)
        self.assertIn("dj_memory.json", build_exe.USER_DATA_FILES)
        self.assertEqual(build_exe.get_extra_root_files(False), (".env.example",))

        with tempfile.TemporaryDirectory(prefix="tf_build_db_") as tmp:
            tmp_dir = Path(tmp)
            src_dir = tmp_dir / "src"
            src_dir.mkdir()
            db_path = src_dir / "dj_memory.db"
            ico_path = ROOT / "assets" / "tidalfast.ico"

            with DJMemory(path=db_path) as mem:
                mem.record_track_played("777", "Packaged Track", "Packaged Artist")
                # Snapshotting while the WAL DB is open verifies consistent backup without corrupting data
                staging = build_exe._snapshot_existing_user_data(sources=[src_dir])
                self.addCleanup(lambda p=staging: shutil.rmtree(p, ignore_errors=True))

            staged_db = staging / "dj_memory.db"
            self.assertTrue(staged_db.is_file())
            with closing(sqlite3.connect(f"{staged_db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
                rows = conn.execute("SELECT track_id, title, artist FROM track_events").fetchall()
            self.assertIn(("777", "Packaged Track", "Packaged Artist"), rows)

            # Con preserved_dir se copia dj_memory.db; en build limpio NO se incluye
            target_secrets = tmp_dir / "dist_secrets"
            target_secrets.mkdir()
            build_exe._copy_runtime_resources(target_secrets, ico_path, staging)
            self.assertTrue((target_secrets / "dj_memory.db").is_file())

            target_clean = tmp_dir / "dist_clean"
            target_clean.mkdir()
            build_exe._copy_runtime_resources(target_clean, ico_path, None)
            self.assertFalse((target_clean / "dj_memory.db").exists())
            self.assertFalse((target_clean / "dj_memory.json").exists())
            self.assertFalse((target_clean / "lyrics_cache.json").exists())
            self.assertTrue((target_clean / ".env.example").is_file())
            self.assertNotIn("lyrics_cache.json", build_exe.USER_DATA_FILES)


if __name__ == "__main__":
    unittest.main()
