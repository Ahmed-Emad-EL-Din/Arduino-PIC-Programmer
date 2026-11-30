import hashlib
import io
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.avrdude import (
    FlashCancelled,
    FlashError,
    _run_avrdude,
    download_avrdude,
    flash_firmware,
)


class TestFirmwareUpload(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        tools = self.root / "tools" / "avrdude"
        tools.mkdir(parents=True)
        (tools / "avrdude.exe").write_bytes(b"fake avrdude")
        (tools / "avrdude.conf").write_text("# test config", encoding="ascii")
        firmware = self.root / "firmware" / "precompiled"
        firmware.mkdir(parents=True)
        (firmware / "nano_new.hex").write_text(":00000001FF\n", encoding="ascii")
        (firmware / "nano_old.hex").write_text(":00000001FF\n", encoding="ascii")

    def test_ch340_com_port_uses_selected_nano_bootloader_settings(self):
        result = SimpleNamespace(returncode=0, stdout="avrdude: done", stderr="")
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", return_value=result) as run:
            outcome = flash_firmware("nano_new", "COM4")

        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-P") + 1], "COM4")
        self.assertEqual(args[args.index("-b") + 1], "115200")
        self.assertEqual(run.call_args.kwargs["timeout"], 180)
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")
        self.assertIn("avrdude: done", outcome.output)
        self.assertEqual(outcome.baud, 115200)
        self.assertEqual(outcome.board_key, "nano_new")
        self.assertFalse(outcome.fallback_used)

    def test_nano_tries_115200_first_and_maps_success_to_new_bootloader(self):
        result = SimpleNamespace(returncode=0, stdout="", stderr="upload complete")
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", return_value=result) as run:
            outcome = flash_firmware("nano_old", "COM12")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-P") + 1], "COM12")
        self.assertEqual(args[args.index("-b") + 1], "115200")
        self.assertEqual(outcome.board_key, "nano_new")
        self.assertEqual(outcome.baud, 115200)
        self.assertFalse(outcome.fallback_used)

    def test_nano_upload_retries_the_other_bootloader_baud_after_sync_failure(self):
        first = SimpleNamespace(returncode=1, stdout="", stderr="stk500_getsync: not in sync")
        retry = SimpleNamespace(returncode=0, stdout="avrdude: done", stderr="")
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", side_effect=[first, retry]) as run:
            outcome = flash_firmware("nano_old", "COM4")

        self.assertEqual(run.call_count, 2)
        first_args = run.call_args_list[0].args[0]
        retry_args = run.call_args_list[1].args[0]
        self.assertEqual(first_args[first_args.index("-b") + 1], "115200")
        self.assertEqual(retry_args[retry_args.index("-b") + 1], "57600")
        self.assertEqual(outcome.board_key, "nano_old")
        self.assertEqual(outcome.baud, 57600)
        self.assertTrue(outcome.fallback_used)
        self.assertIn("succeeded using the alternate 57600-baud", outcome.output)

    def test_both_nano_speeds_are_included_in_copyable_failure_details(self):
        first = SimpleNamespace(returncode=1, stdout="", stderr="not in sync at 115200")
        retry = SimpleNamespace(returncode=1, stdout="", stderr="not in sync at 57600")
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", side_effect=[first, retry]):
            with self.assertRaises(FlashError) as caught:
                flash_firmware("nano_old", "COM4")
        message = str(caught.exception)
        self.assertIn("115200 and 57600 baud", message)
        self.assertIn("Attempt at 115200 baud", message)
        self.assertIn("not in sync at 115200", message)
        self.assertIn("not in sync at 57600", message)

    def test_non_sync_avrdude_failure_is_reported(self):
        result = SimpleNamespace(returncode=1, stdout="", stderr="COM4 access denied")
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", return_value=result) as run:
            with self.assertRaisesRegex(FlashError, "COM4 access denied"):
                flash_firmware("nano_new", "COM4")
        run.assert_called_once()

    def test_cancellation_terminates_avrdude_and_reports_recoverable_firmware_state(self):
        class FakeProcess:
            returncode = -15

            def __init__(self, *_args, **_kwargs):
                self.terminated = False

            def communicate(self, timeout=None):
                if not self.terminated:
                    raise subprocess.TimeoutExpired("avrdude", timeout)
                return "", "avrdude stopped"

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.terminated = True

        process = FakeProcess()
        cancel_states = iter((False, True))
        with patch("core.avrdude.subprocess.Popen", return_value=process) as popen:
            with self.assertRaisesRegex(FlashCancelled, "incomplete ProgramPic sketch"):
                _run_avrdude(
                    ["avrdude", "-P", "COM4"],
                    cancel_requested=lambda: next(cancel_states),
                )
        popen.assert_called_once()
        self.assertTrue(process.terminated)

    def test_avrdude_timeout_becomes_a_user_facing_flash_error(self):
        timeout = subprocess.TimeoutExpired("avrdude", 180)
        with patch("core.avrdude._resource_root", return_value=self.root), \
             patch("core.avrdude.subprocess.run", side_effect=timeout):
            with self.assertRaisesRegex(FlashError, "Could not run avrdude"):
                flash_firmware("nano_new", "COM4")


class TestAvrdudeBootstrap(unittest.TestCase):
    class Response:
        def __init__(self, payload: bytes):
            self._stream = io.BytesIO(payload)
            self.headers = {"Content-Length": str(len(payload))}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self._stream.close()

        def read(self, count=-1):
            return self._stream.read(count)

    @staticmethod
    def _archive() -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as bundle:
            bundle.writestr("avrdude-v8.3/avrdude.exe", b"verified executable")
            bundle.writestr("avrdude-v8.3/avrdude.conf", b"verified config")
            bundle.writestr("avrdude-v8.3/libusb-1.0.dll", b"runtime library")
            bundle.writestr("../../unexpected.exe", b"must not be extracted")
        return output.getvalue()

    def test_download_verifies_extracts_and_reports_progress(self):
        payload = self._archive()
        target = Path(tempfile.mkdtemp()) / "tools" / "avrdude-8.3"
        self.addCleanup(lambda: shutil.rmtree(target.parents[1], ignore_errors=True))
        messages = []
        with (
            patch("core.avrdude.can_download_avrdude", return_value=True),
            patch("core.avrdude._user_avrdude_dir", return_value=target),
            patch("core.avrdude.AVRDUDE_SHA256", hashlib.sha256(payload).hexdigest()),
            patch("core.avrdude.urllib.request.urlopen", return_value=self.Response(payload)),
        ):
            executable = download_avrdude(progress=messages.append)

        self.assertEqual(executable, target / "avrdude.exe")
        self.assertEqual(executable.read_bytes(), b"verified executable")
        self.assertEqual((target / "avrdude.conf").read_bytes(), b"verified config")
        self.assertEqual((target / "libusb-1.0.dll").read_bytes(), b"runtime library")
        self.assertNotIn("unexpected.exe", {item.name for item in target.iterdir()})
        self.assertTrue(any("100%" in message for message in messages))
        self.assertIn("downloaded and verified", messages[-1])

    def test_download_reports_clear_offline_guidance(self):
        target = Path(tempfile.mkdtemp()) / "tools" / "avrdude-8.3"
        self.addCleanup(lambda: shutil.rmtree(target.parents[1], ignore_errors=True))
        with (
            patch("core.avrdude.can_download_avrdude", return_value=True),
            patch("core.avrdude._user_avrdude_dir", return_value=target),
            patch(
                "core.avrdude.urllib.request.urlopen",
                side_effect=urllib.error.URLError("offline"),
            ),
        ):
            with self.assertRaisesRegex(FlashError, "internet connection.*No Arduino firmware was sent"):
                download_avrdude()


if __name__ == "__main__":
    unittest.main()
