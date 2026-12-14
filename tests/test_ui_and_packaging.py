from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_exe
from skin_manager import SkinManager


class UIAndPackagingTests(unittest.TestCase):
    def test_skin_manager_custom_bg_property(self) -> None:
        sm = SkinManager()
        self.assertEqual(sm.custom_bg_image, "")

    def test_build_exe_excludes_secrets_by_default(self) -> None:
        default_args = build_exe.parse_args([])
        self.assertFalse(default_args.include_secrets)
        self.assertEqual(build_exe.get_extra_root_files(False), (".env.example",))

        secret_args = build_exe.parse_args(["--include-secrets"])
        self.assertTrue(secret_args.include_secrets)
        self.assertEqual(
            build_exe.get_extra_root_files(True),
            (".env.example", ".env", "session.json"),
        )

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
        self.assertIn("LICENSE", portable_docs)
        self.assertIn("THIRD_PARTY_LICENSES.txt", portable_docs)


if __name__ == "__main__":
    unittest.main()
