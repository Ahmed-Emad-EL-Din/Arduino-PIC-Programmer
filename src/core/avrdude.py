"""Arduino board metadata and safe avrdude firmware-upload helper."""
from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional


class FlashError(RuntimeError):
    """Arduino firmware upload failed or required build assets are missing."""


class FlashCancelled(FlashError):
    """The user cancelled avrdude; firmware may need to be uploaded again."""


@dataclass(frozen=True)
class Board:
    key: str
    label: str
    mcu: str
    avrdude_part: str
    bootloader_baud: int
    reset_cap_note: str = ""
    firmware_flash_supported: bool = True
    alternate_bootloader_baud: Optional[int] = None


@dataclass(frozen=True)
class FlashResult:
    output: str
    board_key: str
    baud: int
    fallback_used: bool = False


BOARDS: List[Board] = [
    Board("uno", "Arduino Uno", "ATmega328P", "m328p", 115200),
    Board("nano_new", "Arduino Nano (new bootloader)", "ATmega328P", "m328p", 115200,
          alternate_bootloader_baud=57600),
    Board("nano_old", "Arduino Nano (old bootloader)", "ATmega328P", "m328p", 115200,
          alternate_bootloader_baud=57600),
    Board("pro_mini_5v", "Arduino Pro Mini (5 V / 16 MHz)", "ATmega328P", "m328p", 57600,
          "Use only the 5 V / 16 MHz variant. A 3.3 V Pro Mini is not compatible with this 5 V PIC circuit."),
    Board("mega2560", "Arduino Mega 2560", "ATmega2560", "m2560", 115200),
    Board("leonardo", "Arduino Leonardo", "ATmega32U4", "m32u4", 57600,
          firmware_flash_supported=False),
    Board("micro", "Arduino Micro", "ATmega32U4", "m32u4", 57600,
          firmware_flash_supported=False),
]
BOARD_BY_KEY: Dict[str, Board] = {b.key: b for b in BOARDS}

# A pinned official Windows x64 release asset. Its SHA-256 comes from the
# avrdudes/avrdude GitHub Releases API and is verified before extraction.
AVRDUDE_VERSION = "8.3"
AVRDUDE_DOWNLOAD_URL = (
    "https://github.com/avrdudes/avrdude/releases/download/v8.3/"
    "avrdude-v8.3-windows-x64.zip"
)
AVRDUDE_SHA256 = "8630c7d8bb9682a1685aaa9ad42550ae1131c9d13528f0d20975368ba615e9b0"
AVRDUDE_DOWNLOAD_BYTES = 7_657_431


def _resource_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parents[2]


def _user_avrdude_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Arduino-PIC-Programmer" / "tools" / f"avrdude-{AVRDUDE_VERSION}"


def can_download_avrdude() -> bool:
    """The automatic fallback package currently targets Windows x64 releases."""
    return (
        sys.platform == "win32"
        and sys.maxsize > 2**32
        and platform.machine().casefold() in ("amd64", "x86_64")
    )


def find_avrdude() -> Optional[Path]:
    override = os.environ.get("ARDPICPROG_AVRDUDE")
    candidates = [Path(override)] if override else []
    root = _resource_root()
    candidates += [
        root / "tools" / "avrdude" / "avrdude.exe",
        root / "tools" / "avrdude" / "avrdude",
        root / "tools" / "avrdude.exe",
        root / "tools" / "avrdude",
        _user_avrdude_dir() / "avrdude.exe",
        _user_avrdude_dir() / "avrdude",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    from shutil import which
    found = which("avrdude") or which("avrdude.exe")
    return Path(found) if found else None


def find_avrdude_conf(avrdude: Path) -> Optional[Path]:
    root = _resource_root()
    candidates = [
        root / "tools" / "avrdude" / "avrdude.conf",
        root / "tools" / "avrdude.conf",
        avrdude.parent / "avrdude.conf",
    ]
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def avrdude_available() -> bool:
    executable = find_avrdude()
    return bool(executable and find_avrdude_conf(executable))


def _extract_verified_avrdude(archive: Path, stage: Path) -> None:
    """Extract only the expected executable, config, and DLLs; ignore archive paths."""
    with zipfile.ZipFile(archive) as bundle:
        entries = [item for item in bundle.infolist() if not item.is_dir()]
        selected: dict[str, zipfile.ZipInfo] = {}
        for entry in entries:
            basename = Path(entry.filename.replace("\\\\", "/")).name
            lower = basename.casefold()
            if lower in ("avrdude.exe", "avrdude.conf") or lower.endswith(".dll"):
                selected.setdefault(basename, entry)
        required = {"avrdude.exe", "avrdude.conf"}
        found = {name.casefold() for name in selected}
        if not required.issubset(found):
            raise FlashError("The verified avrdude archive is missing avrdude.exe or avrdude.conf.")
        stage.mkdir(parents=True, exist_ok=True)
        for basename, entry in selected.items():
            target = stage / basename
            with bundle.open(entry) as source, target.open("wb") as destination:
                shutil.copyfileobj(source, destination)
        if (stage / "avrdude.exe").stat().st_size == 0:
            raise FlashError("The downloaded avrdude executable is empty; nothing was installed.")


def download_avrdude(
    progress: Optional[Callable[[str], None]] = None,
    cancel_requested: Optional[Callable[[], bool]] = None,
) -> Path:
    """Download the pinned official Windows bundle, verify SHA-256, and install per-user."""
    if not can_download_avrdude():
        raise FlashError(
            "Automatic avrdude download is currently supported on Windows x64 only. "
            "Install avrdude and its configuration file manually, then retry."
        )
    destination = _user_avrdude_dir()
    cached_exe = destination / "avrdude.exe"
    if cached_exe.is_file() and (destination / "avrdude.conf").is_file():
        return cached_exe

    parent = destination.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="avrdude-download-", dir=parent) as temporary:
            temporary_root = Path(temporary)
            archive = temporary_root / "avrdude.zip"
            digest = hashlib.sha256()
            request = urllib.request.Request(
                AVRDUDE_DOWNLOAD_URL,
                headers={"User-Agent": "Arduino-PIC-Programmer/avrdude-bootstrap"},
            )
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    total = int(response.headers.get("Content-Length") or AVRDUDE_DOWNLOAD_BYTES)
                    received = 0
                    with archive.open("wb") as output:
                        while True:
                            if cancel_requested and cancel_requested():
                                raise FlashCancelled(
                                    "Download cancelled before avrdude started; no Arduino flash command was sent."
                                )
                            chunk = response.read(64 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                            digest.update(chunk)
                            received += len(chunk)
                            if progress:
                                percent = min(100, int(received * 100 / max(1, total)))
                                progress(
                                    f"Downloading avrdude v{AVRDUDE_VERSION}: {percent}% "
                                    f"({received // 1024:,} KB of {max(1, total) // 1024:,} KB)"
                                )
            except FlashCancelled:
                raise
            except urllib.error.HTTPError as exc:
                raise FlashError(
                    f"GitHub could not provide avrdude (HTTP {exc.code}). Check your internet "
                    "connection and retry. No Arduino firmware was sent."
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise FlashError(
                    "Could not reach GitHub to download avrdude. Check your internet connection "
                    "and retry. No Arduino firmware was sent."
                ) from exc

            actual_hash = digest.hexdigest()
            if actual_hash.casefold() != AVRDUDE_SHA256.casefold():
                raise FlashError(
                    "The avrdude download failed its SHA-256 integrity check. Nothing was installed; "
                    "check your connection and retry later."
                )
            stage = temporary_root / "verified"
            try:
                _extract_verified_avrdude(archive, stage)
            except (zipfile.BadZipFile, OSError) as exc:
                raise FlashError(f"The verified avrdude archive could not be extracted: {exc}") from exc
            if destination.exists():
                shutil.rmtree(destination)
            stage.replace(destination)
    except FlashCancelled:
        raise
    except FlashError:
        raise
    except OSError as exc:
        raise FlashError(f"Could not install avrdude into your user data folder: {exc}") from exc

    if progress:
        progress(f"avrdude v{AVRDUDE_VERSION} downloaded and verified.")
    return cached_exe


def firmware_hex(board_key: str) -> Path:
    path = _resource_root() / "firmware" / "precompiled" / f"{board_key}.hex"
    if not path.is_file():
        raise FlashError(
            f"Precompiled ProgramPic firmware for {board_key} is not included in this build. "
            "Rebuild the firmware package before using Flash Arduino."
        )
    return path


def _stop_avrdude(process: subprocess.Popen) -> tuple[str, str]:
    """Terminate avrdude promptly, escalating to kill if it will not exit."""
    try:
        process.terminate()
    except OSError:
        pass
    try:
        stdout, stderr = process.communicate(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        stdout, stderr = process.communicate()
    return stdout or "", stderr or ""


def _run_avrdude(
    command: list[str], cancel_requested: Optional[Callable[[], bool]] = None
) -> subprocess.CompletedProcess:
    launch_options = {}
    if os.name == "nt":
        launch_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if cancel_requested is None:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
                **launch_options,
            )

        if cancel_requested():
            raise FlashCancelled("Upload cancelled before avrdude started; no Arduino flash command was sent.")
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **launch_options,
        )
        deadline = time.monotonic() + 180
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.1)
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if cancel_requested():
                    stdout, stderr = _stop_avrdude(process)
                    details = _avrdude_output(
                        subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                    )
                    suffix = f"\n\nRecent avrdude output:\n{details}" if details else ""
                    raise FlashCancelled(
                        "Upload cancelled. The Arduino may contain an incomplete ProgramPic sketch; "
                        "keep it connected and retry the firmware upload before using PIC actions."
                        + suffix
                    )
                if time.monotonic() >= deadline:
                    stdout, stderr = _stop_avrdude(process)
                    details = _avrdude_output(
                        subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                    )
                    suffix = f"\n\nRecent avrdude output:\n{details}" if details else ""
                    raise FlashError("avrdude timed out after 180 seconds." + suffix)
    except FlashCancelled:
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FlashError(f"Could not run avrdude: {exc}") from exc


def _avrdude_output(result: subprocess.CompletedProcess) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part).strip()


def _is_bootloader_sync_error(output: str) -> bool:
    lowered = output.casefold()
    return any(
        marker in lowered
        for marker in ("not in sync", "stk500_getsync", "programmer is not responding")
    )


def _command(avrdude: Path, conf: Path, image: Path, board: Board,
             port: str, baud: int) -> list[str]:
    return [
        str(avrdude), "-C", str(conf), "-v", "-p", board.avrdude_part,
        "-c", "arduino", "-P", port, "-b", str(baud),
        "-D", "-U", f"flash:w:{image}:i",
    ]


def flash_firmware(
    board_key: str,
    port: str,
    cancel_requested: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> FlashResult:
    board = BOARD_BY_KEY.get(board_key)
    if board is None:
        raise FlashError(f"Unsupported Arduino board: {board_key}")
    if not board.firmware_flash_supported:
        raise FlashError(
            f"Firmware upload for {board.label} needs a bootloader-port reset flow that is not implemented yet. "
            "Upload ProgramPic from Arduino IDE instead; the PIC programming connection can still use the board once firmware is installed."
        )
    if not port:
        raise FlashError("Select a serial port before flashing firmware.")
    image = firmware_hex(board_key)
    avrdude = find_avrdude()
    conf = find_avrdude_conf(avrdude) if avrdude else None
    if avrdude is None or conf is None:
        if progress:
            progress("Required avrdude files are missing; preparing the verified download…")
        avrdude = download_avrdude(progress, cancel_requested)
        conf = find_avrdude_conf(avrdude)
    if conf is None:
        raise FlashError(
            "avrdude.conf is still missing after installation. Nothing was flashed; "
            "repair the app package or install avrdude with its configuration file."
        )
    if progress:
        progress(f"Uploading ProgramPic to {board.label} on {port} with avrdude…")

    result = _run_avrdude(
        _command(avrdude, conf, image, board, port, board.bootloader_baud),
        cancel_requested,
    )
    output = _avrdude_output(result)
    if result.returncode == 0:
        actual_board_key = board.key
        if board.key in ("nano_new", "nano_old"):
            actual_board_key = "nano_new" if board.bootloader_baud == 115200 else "nano_old"
        return FlashResult(
            output or f"ProgramPic firmware uploaded to {BOARD_BY_KEY[actual_board_key].label} on {port}.",
            actual_board_key,
            board.bootloader_baud,
        )

    alternate_baud = board.alternate_bootloader_baud
    if alternate_baud is None or not _is_bootloader_sync_error(output):
        raise FlashError(output or f"avrdude exited with status {result.returncode}")

    try:
        retry = _run_avrdude(
            _command(avrdude, conf, image, board, port, alternate_baud),
            cancel_requested,
        )
    except FlashCancelled:
        raise
    except FlashError as exc:
        raise FlashError(
            f"Nano bootloader did not synchronize at {board.bootloader_baud} baud, and the "
            f"automatic retry at {alternate_baud} baud could not complete.\n\n"
            f"First attempt:\n{output}\n\nRetry error:\n{exc}"
        ) from exc

    retry_output = _avrdude_output(retry)
    if retry.returncode == 0:
        actual_board_key = (
            "nano_new" if alternate_baud == 115200 else "nano_old"
        ) if board.key in ("nano_new", "nano_old") else board.key
        actual_board = BOARD_BY_KEY[actual_board_key]
        return FlashResult(
            f"Initial attempt at {board.bootloader_baud} baud did not synchronize. "
            f"Upload succeeded using the alternate {alternate_baud}-baud Nano bootloader "
            f"setting; the app will remember {actual_board.label}.\n\n{retry_output}",
            actual_board_key,
            alternate_baud,
            fallback_used=True,
        )

    raise FlashError(
        f"Nano upload failed at both supported bootloader speeds "
        f"({board.bootloader_baud} and {alternate_baud} baud).\n\n"
        "Check that the selected COM port belongs to the Nano and is not open in another "
        "serial tool. The app tried both standard Nano bootloaders. If both attempts report "
        "not-in-sync, press Reset just before retrying and check that the board's reset/auto-reset "
        "circuit is not held down.\n\n"
        f"Attempt at {board.bootloader_baud} baud:\n{output}\n\n"
        f"Attempt at {alternate_baud} baud:\n{retry_output}"
    )
