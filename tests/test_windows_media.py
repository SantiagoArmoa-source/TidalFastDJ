from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import windows_media as wm


class _FakeFunc:
    def __init__(self, impl):
        self._impl = impl
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._impl(*args)


class _FakeSmtcLib:
    def __init__(self, *, create_handle: int = 12345) -> None:
        self.create_handle = create_handle
        self.saved_cb = None
        self.meta_calls: list[tuple] = []
        self.state_calls: list[tuple] = []
        self.timeline_calls: list[tuple] = []
        self.destroyed: list[int] = []

        self.tfwin_create = _FakeFunc(self._create)
        self.tfwin_set_metadata = _FakeFunc(self._set_meta)
        self.tfwin_set_playback_state = _FakeFunc(self._set_state)
        self.tfwin_set_timeline = _FakeFunc(self._set_timeline)
        self.tfwin_destroy = _FakeFunc(self._destroy)
        self.tfwin_last_error = _FakeFunc(lambda: b"fake-err")

    def _create(self, _hwnd, cb, _ud):
        self.saved_cb = cb
        return self.create_handle

    def _set_meta(self, handle, title, artist, album, cover):
        self.meta_calls.append((handle, title, artist, album, cover))
        return 1

    def _set_state(self, handle, state):
        self.state_calls.append((handle, state))
        return 1

    def _set_timeline(self, handle, pos_ms, dur_ms):
        self.timeline_calls.append((handle, pos_ms, dur_ms))
        return 1

    def _destroy(self, handle):
        self.destroyed.append(handle)


class WindowsMediaTests(unittest.TestCase):
    def test_noop_on_non_windows_and_missing_dll(self) -> None:
        ctrl_linux = wm.WindowsMediaController(_platform_name="Linux")
        self.assertFalse(ctrl_linux.attach(1234))
        self.assertFalse(ctrl_linux.is_active)
        self.assertFalse(ctrl_linux.set_metadata(title="A", artist="B"))
        self.assertFalse(ctrl_linux.set_playback_state("playing"))
        self.assertFalse(ctrl_linux.set_timeline(1.0, 100.0))
        ctrl_linux.close()

        with tempfile.TemporaryDirectory() as tmp:
            missing_dll = Path(tmp) / "does_not_exist.dll"
            ctrl_missing = wm.WindowsMediaController(
                dll_path=missing_dll,
                _platform_name="Windows",
            )
            self.assertFalse(ctrl_missing.attach(1234))
            self.assertFalse(ctrl_missing.is_active)
            ctrl_missing.close()

    def test_attach_failure_returns_false_cleanly(self) -> None:
        fake = _FakeSmtcLib(create_handle=0)
        with tempfile.TemporaryDirectory() as tmp:
            dll = Path(tmp) / "tidalfast_win.dll"
            dll.write_bytes(b"MZ")
            ctrl = wm.WindowsMediaController(
                dll_path=dll,
                _platform_name="Windows",
                _lib_loader=lambda _p: fake,
            )
            self.assertFalse(ctrl.attach(999))
            self.assertFalse(ctrl.is_active)
            ctrl.close()

    def test_metadata_state_timeline_command_dispatch_and_idempotent_close(self) -> None:
        received: list[str] = []
        fake = _FakeSmtcLib(create_handle=4242)
        with tempfile.TemporaryDirectory() as tmp:
            dll = Path(tmp) / "tidalfast_win.dll"
            dll.write_bytes(b"MZ")
            ctrl = wm.WindowsMediaController(
                on_command=received.append,
                dll_path=dll,
                timeline_interval_sec=5.0,
                _platform_name="Windows",
                _lib_loader=lambda _p: fake,
            )
            self.assertTrue(ctrl.attach(888))
            self.assertTrue(ctrl.is_active)
            # Re-attach is a safe no-op
            self.assertTrue(ctrl.attach(888))

            self.assertTrue(
                ctrl.set_metadata(
                    title="Clocks",
                    artist="Coldplay",
                    album="AROBTTH",
                    cover_url="https://example.invalid/c.jpg",
                )
            )
            self.assertEqual(len(fake.meta_calls), 1)
            _, t_b, a_b, al_b, cov_b = fake.meta_calls[0]
            self.assertEqual(t_b, b"Clocks")
            self.assertEqual(a_b, b"Coldplay")
            self.assertEqual(al_b, b"AROBTTH")
            self.assertEqual(cov_b, b"https://example.invalid/c.jpg")

            # Redundant state updates are coalesced
            self.assertTrue(ctrl.set_playback_state("playing"))
            self.assertTrue(ctrl.set_playback_state("playing"))
            self.assertTrue(ctrl.set_playback_state("paused"))
            self.assertEqual(
                fake.state_calls,
                [(4242, wm.STATE_PLAYING), (4242, wm.STATE_PAUSED)],
            )

            # Timeline throttles small steady ticks but sends jumps & force=True
            self.assertTrue(ctrl.set_timeline(1.0, 180.0, force=True))
            self.assertTrue(ctrl.set_timeline(1.3, 180.0))
            self.assertEqual(len(fake.timeline_calls), 1)
            self.assertTrue(ctrl.set_timeline(15.0, 180.0))
            self.assertEqual(len(fake.timeline_calls), 2)

            # Incoming commands map cleanly through ctypes trampoline
            assert fake.saved_cb is not None
            for code in (
                wm.CMD_PLAY,
                wm.CMD_PAUSE,
                wm.CMD_PLAY_PAUSE,
                wm.CMD_NEXT,
                wm.CMD_PREVIOUS,
                wm.CMD_STOP,
                999,
            ):
                fake.saved_cb(code, 0)
            self.assertEqual(received, ["play", "pause", "play_pause", "next", "previous", "stop"])

            # Idempotent close prevents further callbacks/calls
            ctrl.close()
            ctrl.close()
            self.assertFalse(ctrl.is_active)
            self.assertEqual(fake.destroyed, [4242])
            fake.saved_cb(wm.CMD_NEXT, 0)
            self.assertEqual(len(received), 6)
            self.assertFalse(ctrl.set_playback_state("stopped"))


if __name__ == "__main__":
    unittest.main()
