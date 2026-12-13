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


if __name__ == "__main__":
    unittest.main()
