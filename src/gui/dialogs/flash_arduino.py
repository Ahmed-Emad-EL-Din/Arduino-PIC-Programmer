"""Asynchronous Arduino firmware upload dialog."""
from __future__ import annotations

import re

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from .scrollable import fit_dialog_to_screen, scrollable_content

from app.diagnostics import report_exception, show_diagnostic_error
from core.avrdude import (
    AVRDUDE_VERSION,
    BOARDS,
    BOARD_BY_KEY,
    FlashResult,
    avrdude_available,
    can_download_avrdude,
    flash_firmware,
)
from core.serial_link import LinkError, list_serial_ports
from gui.dialogs.firmware_editor import FirmwareEditorDialog
from gui.workers import Worker


class FlashArduinoDialog(QDialog):
    flashed = Signal(str, str)

    def __init__(self, settings, lane=None, parent=None, board_key: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Flash ProgramPic firmware")
        self.settings = settings
        self.lane = lane
        self._worker: Worker | None = None
        self._upload_error = ""
        self._upload_output = ""
        self._upload_succeeded = False
        self._upload_port = ""
        self._upload_board_key = ""
        self._upload_board_label = ""
        self._upload_baud = 0
        self._upload_fallback_used = False
        self._uploading = False
        self._downloading_avrdude = False
        self._avrdude_flash_started = False
        self._close_after_cancel = False
        content = QWidget()
        content_layout = QVBoxLayout(content)
        note = QLabel(
            "Replaces the Arduino sketch. Nano upload tries 115200 first, then 57600 if sync fails. "
            "The ProgramPic runtime link uses 9600 baud; this is separate from upload speed. "
            "The Nano bootloader label reflects which upload speed succeeds."
        )
        note.setWordWrap(True)
        content_layout.addWidget(note)

        form = QFormLayout()
        self.board = QComboBox()
        for board in BOARDS:
            self.board.addItem(board.label, board.key)
        idx = self.board.findData(board_key or settings.board_key)
        self.board.setCurrentIndex(max(0, idx))
        self.port = QComboBox()
        self.rescan = QPushButton("Rescan")
        self.rescan.clicked.connect(self._rescan)
        form.addRow("Board:", self.board)
        form.addRow("Port:", self.port)
        form.addRow("", self.rescan)
        content_layout.addLayout(form)

        self.board_note = QLabel()
        self.board_note.setObjectName("warn")
        self.board_note.setWordWrap(True)
        content_layout.addWidget(self.board_note)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        content_layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        content_layout.addWidget(self.progress)

        layout = QVBoxLayout(self)
        layout.addWidget(scrollable_content(content), 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.edit_source_button = buttons.addButton("Edit Code…", QDialogButtonBox.ButtonRole.ActionRole)
        self.edit_source_button.clicked.connect(lambda: FirmwareEditorDialog(self).exec())
        self.flash_button = buttons.addButton("Flash Firmware", QDialogButtonBox.ButtonRole.ApplyRole)
        self.close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        self.flash_button.clicked.connect(self._flash)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.board.currentIndexChanged.connect(self._update_board_support)
        self._update_board_support()
        self._rescan()
        fit_dialog_to_screen(self, 620, 560, 420, 340)

    def _update_board_support(self) -> None:
        board = BOARD_BY_KEY.get(str(self.board.currentData() or ""))
        supported = bool(board and board.firmware_flash_supported)
        if board and not supported:
            self.board_note.setText(
                f"Firmware upload for {board.label} is not supported in this dialog. "
                "Use Arduino IDE to install ProgramPic; the board can still run it afterward."
            )
            self.board_note.show()
            self.flash_button.setToolTip("Use Arduino IDE for Leonardo/Micro firmware upload.")
        else:
            self.board_note.clear()
            self.board_note.hide()
            self.flash_button.setToolTip("")
        self.flash_button.setEnabled(supported and not self._uploading)

    def _rescan(self) -> None:
        previous = str(self.port.currentData() or self.settings.port or "")
        self.port.clear()
        try:
            ports = list_serial_ports()
        except LinkError as exc:
            self.status.setText(str(exc))
            return
        for item in ports:
            self.port.addItem(item.label(), item.device)
        if not ports:
            self.port.addItem("No serial ports found", "")
        index = self.port.findData(previous)
        if index >= 0:
            self.port.setCurrentIndex(index)

    def _set_uploading(self, active: bool) -> None:
        self._uploading = active
        self.board.setEnabled(not active)
        self.port.setEnabled(not active)
        self.rescan.setEnabled(not active)
        self.close_button.setEnabled(True)
        self.close_button.setText("Cancel upload & close" if active else "Close")
        if active:
            self.progress.setRange(0, 0)
        self.progress.setVisible(active)
        self._update_board_support()

    @staticmethod
    def _output_excerpt(output: str, limit: int = 5000) -> str:
        output = (output or "").strip()
        if len(output) <= limit:
            return output
        return "[Earlier avrdude output omitted]\n" + output[-limit:]

    def _on_upload_progress(self, message: str) -> None:
        if not message:
            return
        self.status.setText(message)
        download = re.search(r"Downloading avrdude.*?:\s*(\d+)%", message)
        self._downloading_avrdude = bool(download)
        if "uploading programpic" in message.casefold():
            self._avrdude_flash_started = True
        if download:
            self.progress.setRange(0, 100)
            self.progress.setValue(int(download.group(1)))
            self.close_button.setText("Cancel download & close")
        else:
            self.progress.setRange(0, 0)
            self.close_button.setText("Cancel upload & close")

    def _on_upload_succeeded(self, result) -> None:
        if isinstance(result, FlashResult):
            self._upload_output = result.output
            self._upload_board_key = result.board_key
            self._upload_board_label = BOARD_BY_KEY[result.board_key].label
            self._upload_baud = result.baud
            self._upload_fallback_used = result.fallback_used
        else:  # Keep mocked/older result providers friendly to the UI.
            self._upload_output = str(result or "")
            board = BOARD_BY_KEY.get(self._upload_board_key)
            self._upload_baud = board.bootloader_baud if board else 0
            self._upload_fallback_used = False
        try:
            self.settings.board_key = self._upload_board_key
            self.settings.port = self._upload_port
            self.settings.sync()
        except Exception as exc:
            self._upload_error = report_exception("Saving firmware upload settings", exc)
            self.status.setText(self._output_excerpt(self._upload_error))
            return

        self._upload_succeeded = True
        fallback_note = (
            f" (auto-retried successfully at {self._upload_baud} baud)"
            if self._upload_fallback_used else ""
        )
        self.status.setText(
            f"Firmware upload completed for {self._upload_board_label} on "
            f"{self._upload_port}{fallback_note}."
        )
        self.flashed.emit(self._upload_port, self._upload_board_key)

    def _on_upload_failed(self, message: str) -> None:
        self._upload_error = str(message)
        self.status.setText(self._output_excerpt(self._upload_error))

    def _on_upload_finished(self) -> None:
        self._worker = None
        self._set_uploading(False)
        if self._close_after_cancel:
            self._close_after_cancel = False
            parent = self.parentWidget()
            if parent is not None and hasattr(parent, "log"):
                if self._upload_succeeded:
                    parent.log(
                        "Arduino firmware upload finished as the close request arrived.",
                        "OK",
                    )
                elif "no arduino flash command was sent" in self._upload_error.casefold():
                    parent.log(
                        "Arduino firmware upload was cancelled before avrdude started; no flash command was sent.",
                        "INFO",
                    )
                else:
                    parent.log(
                        "Arduino firmware upload was cancelled; the sketch may be incomplete. "
                        "Reconnect if needed and upload ProgramPic again before PIC operations.",
                        "WARN",
                    )
            if parent is not None and hasattr(parent, "_refresh_actions"):
                QTimer.singleShot(0, parent._refresh_actions)
            # Let the lane's finished handler release its worker first, so the
            # parent UI cannot remain stuck in a stale busy state.
            QTimer.singleShot(0, self.reject)
            return
        if self._upload_error:
            excerpt = self._output_excerpt(self._upload_error)
            if "check your internet connection" in self._upload_error.casefold():
                QMessageBox.warning(
                    self,
                    "avrdude download unavailable",
                    excerpt + "\n\nNo firmware was sent to the Arduino. Check your connection and retry.",
                )
            else:
                show_diagnostic_error(
                    self,
                    "Firmware upload failed",
                    excerpt,
                    critical=True,
                )
        elif self._upload_succeeded:
            summary = (
                f"ProgramPic firmware uploaded to {self._upload_board_label} "
                f"on {self._upload_port} at {self._upload_baud} baud."
            )
            details = self._output_excerpt(self._upload_output)
            QMessageBox.information(
                self,
                "Firmware uploaded",
                summary + (f"\n\n{details}" if details else ""),
            )

    def _flash(self) -> None:
        if self._uploading:
            return
        if self.lane is not None and self.lane.busy:
            QMessageBox.information(
                self,
                "Programmer busy",
                "Wait for the current hardware operation to finish before uploading firmware.",
            )
            return

        key = str(self.board.currentData() or "")
        port = str(self.port.currentData() or "")
        if not port:
            QMessageBox.warning(self, "Select a port", "Connect the Arduino and select its serial port.")
            return
        board = BOARD_BY_KEY.get(key)
        if board is None or not board.firmware_flash_supported:
            return
        answer = QMessageBox.warning(
            self,
            "Upload firmware?",
            f"Upload ProgramPic firmware to {board.label} on {port}? This replaces the sketch on that board.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        if not avrdude_available():
            if not can_download_avrdude():
                QMessageBox.warning(
                    self,
                    "avrdude is missing",
                    "The app could not find avrdude and its configuration file. Automatic download "
                    "is currently available for Windows x64 only. Install avrdude manually and retry.",
                )
                return
            download_answer = QMessageBox.question(
                self,
                "Download avrdude?",
                f"avrdude is missing. Download the official Windows x64 v{AVRDUDE_VERSION} bundle "
                "(about 7.3 MB) from GitHub? The app verifies its SHA-256 before installing it "
                "in your user profile. An internet connection is required; no firmware is sent "
                "until the download is verified.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if download_answer != QMessageBox.StandardButton.Yes:
                return

        self._upload_error = ""
        self._upload_output = ""
        self._upload_succeeded = False
        self._downloading_avrdude = False
        self._avrdude_flash_started = False
        self._upload_port = port
        self._upload_board_key = key
        self._upload_board_label = board.label
        self.status.setText(
            f"Preparing ProgramPic upload to {board.label} on {port}. "
            "Keep the board connected; the window will remain responsive."
        )
        self._set_uploading(True)

        def upload(progress, _percent, cancel):
            progress("Checking avrdude and preparing the firmware upload…")
            return flash_firmware(
                key,
                port,
                cancel_requested=cancel,
                progress=progress,
            )

        # Keep the worker owned by the parent window, not this dialog, so a
        # close request can cancel avrdude and let its thread release the port.
        worker = Worker(upload, name="Firmware upload", parent=self.parentWidget())
        self._worker = worker
        worker.progressed.connect(self._on_upload_progress)
        worker.succeeded.connect(self._on_upload_succeeded)
        worker.failed.connect(self._on_upload_failed)
        worker.finished.connect(self._on_upload_finished)
        try:
            if self.lane is not None:
                self.lane.start(worker)
            else:
                worker.start()
        except RuntimeError as exc:
            self._worker = None
            self._upload_error = report_exception("Starting firmware upload", exc)
            worker.deleteLater()
            self._set_uploading(False)
            self.status.setText(self._upload_error)
            show_diagnostic_error(
                self, "Firmware upload failed", self._upload_error, critical=True
            )

    def _request_cancel_and_close(self) -> None:
        worker = self._worker
        if worker is None or not worker.isRunning():
            self.reject()
            return
        if self._close_after_cancel:
            return
        if self._avrdude_flash_started:
            close_warning = (
                "Stop avrdude and close this window now? The ProgramPic sketch may be incomplete. "
                "Keep the Arduino connected until this window closes, then upload ProgramPic again "
                "before using PIC actions."
            )
        elif self._downloading_avrdude:
            close_warning = (
                "Cancel the avrdude download and close? No firmware has been sent to the Arduino. "
                "The partial download will be discarded."
            )
        else:
            close_warning = (
                "Cancel upload setup and close? No firmware has been sent to the Arduino."
            )
        answer = QMessageBox.warning(
            self,
            "Stop firmware upload?",
            close_warning,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._close_after_cancel = True
        self.close_button.setEnabled(False)
        self.close_button.setText("Stopping upload…")
        self.flash_button.setEnabled(False)
        self.status.setText("Stopping avrdude and releasing the serial port…")
        worker.request_cancel()
        if self.lane is not None:
            self.lane.cancel()

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._request_cancel_and_close()
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._worker is not None and self._worker.isRunning():
            event.ignore()
            self._request_cancel_and_close()
            return
        super().closeEvent(event)
