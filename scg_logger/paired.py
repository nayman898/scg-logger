"""Coordinate independent recorders; keep their files and timing evidence together."""

import json
import os
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from .supervisor import Supervisor


def utc_now():
    return datetime.now(UTC).isoformat()


class Bundle:
    def __init__(self, root, tune_version=""):
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        tune_version = tune_version.strip()
        # The full label stays in metadata; the folder gets a bounded, safe component.
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", tune_version).strip("-_")[:48]
        if slug:
            name += "-" + slug
        self.folder = Path(root) / ("paired-" + name)
        self.folder.mkdir(parents=True, exist_ok=False)
        self.data = {
            "version": 1,
            "tune_version": tune_version,
            "tune_version_source": "user_reported" if tune_version else "unspecified",
            "created_utc": utc_now(),
            "status": "starting",
            "alignment": "Host action timestamps only; recordings are not sample-synchronized.",
            "vcm_csv_interpolation": False,
            "files": {
                "scg_native": "scg.sqlite",
                "scg_csv": "scg.csv",
                "vcm_native": "vcm.hpl",
                "vcm_csv": "vcm.csv",
            },
            "events": [],
        }
        self.event("created")

    def event(self, kind, **details):
        self.data["events"].append(
            {"event": kind, "utc": utc_now(), "monotonic_s": time.monotonic(), **details}
        )
        self.save()

    def save(self):
        path = self.folder / "session.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)


class ScannerBridge(Supervisor):
    """PowerShell UI Automation can stall, so supervise it as a disposable process."""

    def __init__(self, parent=None):
        super().__init__(parent, deadline=90)

    def launch(self):
        self.buffer.clear()
        self.last = time.monotonic()
        self.stopping = None
        self.terminal_message = False
        script = Path(__file__).parent / "windows" / "scanner.ps1"
        self.process.start(
            "powershell.exe",
            [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                *self.args,
            ],
        )
        self.timer.start()


class PairedSession(QObject):
    changed = Signal()
    detail = Signal(str)
    record = Signal(object)

    def __init__(self, worker, root, parent=None, *, bridge=None, exporter=None):
        super().__init__(parent)
        self.worker = worker
        self.root = root
        self.bridge = bridge or ScannerBridge(self)
        self.exporter = exporter or Supervisor(self, deadline=120)
        self.bridge.message.connect(self.scanner_message)
        self.bridge.ended.connect(self.scanner_ended)
        self.exporter.message.connect(self.export_message)
        self.exporter.ended.connect(self.export_ended)
        self.worker.message.connect(self.scg_message)
        self.worker.ended.connect(self.scg_ended)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(
            lambda: self.fail(
                "No valid SCG sample received within 20 seconds. Scanner was not started."
            )
        )
        self.active = False
        self.bundle = None
        self.phase = "ready"
        self.scanner_pid = None
        self.action = None
        self.reply = False
        self.vcm_attempted = False
        self.scanner_stopped = False
        self.scg_started = False
        self.errors = []

    def start(self, tune_version=""):
        if self.active or self.worker.running() or self.bridge.running() or self.exporter.running():
            return
        if os.name != "nt":
            self.detail.emit("Paired recording requires Windows and VCM Scanner.")
            return
        self.active = True
        self.tune_version = tune_version.strip()
        self.bundle = None
        self.errors = []
        self.vcm_attempted = self.scanner_stopped = self.scg_started = False
        self.scanner_pid = None
        self.phase = "checking"
        self.changed.emit()
        self.command("check")

    def note(self, kind, **details):
        try:
            self.bundle.event(kind, **details)
        except OSError as exc:
            detail = f"Could not update session manifest: {exc}"
            if detail not in self.errors:
                self.errors.append(detail)
                self.detail.emit(detail)

    def command(self, action):
        self.action = action
        self.reply = False
        args = ["-Action", action]
        if self.scanner_pid:
            args += ["-ScannerId", str(self.scanner_pid)]
        if action == "export":
            args += ["-Folder", str(self.bundle.folder)]
        self.bridge.start(args)

    def scanner_message(self, data):
        if data.get("scanner_action") != self.action:
            if data.get("detail"):
                self.detail.emit(data["detail"])
            return
        self.reply = True
        self.result = data
        if self.bundle:
            self.note("vcm_" + data["scanner_action"], **data)

    def scanner_ended(self, code):
        if not self.active:
            return
        result = (
            self.result
            if self.reply
            else {"ok": False, "detail": "Scanner helper ended without confirmation."}
        )
        if code:
            result = {
                **result,
                "ok": False,
                "detail": result.get("detail") or "Scanner helper failed.",
            }
        if not result.get("ok"):
            self.errors.append(result.get("detail", "Scanner action failed."))
            self.detail.emit(self.errors[-1])
        action = self.action
        if result.get("scanner_pid"):
            self.scanner_pid = result["scanner_pid"]
        if action == "check":
            if not result.get("ok") or self.phase == "stopping":
                self.complete()
                return
            try:
                self.bundle = Bundle(self.root, self.tune_version)
                self.bundle.data["scanner_pid"] = self.scanner_pid
                self.note("vcm_ready", **result)
            except OSError as exc:
                self.fail(str(exc))
                return
            self.phase = "starting_scg"
            self.scg_started = True
            self.timer.start(20000)
            self.record.emit(self.bundle.folder / "scg.sqlite")
        elif action == "start":
            # A confirmed refusal did not start our log. Do not stop a recording
            # the user may have started independently while SCG was warming up.
            if not result.get("ok") and "invoked_utc" in result and not result["invoked_utc"]:
                self.vcm_attempted = False
            if self.phase == "stopping":
                self.continue_stop()
            elif not result.get("ok"):
                self.stop()
            else:
                self.phase = "recording"
                self.bundle.data["status"] = "recording"
                self.note("recording_confirmed")
                self.detail.emit("Recording both apps · " + str(self.bundle.folder))
        elif action == "stop":
            # An unconfirmed stop must not be followed by save/export operations.
            self.scanner_stopped = bool(result.get("ok"))
            self.finish_stop()
        elif action == "export":
            self.export_scg()
        self.changed.emit()

    def scg_message(self, data):
        if (
            self.active
            and self.phase == "starting_scg"
            and (data.get("latest") or {}).get("quality") == "valid"
            and data.get("sample_age_s", 0) < 1
        ):
            self.timer.stop()
            self.note("scg_first_sample", quality=data["latest"].get("quality"))
            self.phase = "starting_vcm"
            self.vcm_attempted = True
            self.command("start")
            self.changed.emit()

    def fail(self, detail):
        self.errors.append(detail)
        self.detail.emit(detail)
        self.stop()

    def stop(self):
        if not self.active or self.phase in (
            "stopping",
            "exporting_vcm",
            "exporting_scg",
        ):
            return
        self.timer.stop()
        if self.bundle:
            self.note("stop_requested")
        self.phase = "stopping"
        self.continue_stop()
        self.worker.stop()
        self.changed.emit()

    def continue_stop(self):
        if self.bridge.running():
            return
        if self.vcm_attempted:
            self.command("stop")
        else:
            self.scanner_stopped = False
            self.finish_stop()

    def scg_ended(self, code):
        if not self.active:
            return
        if self.bundle and self.scg_started:
            self.note("scg_stopped", exit_code=code)
            if code:
                self.errors.append(
                    "SCG worker ended unexpectedly; committed samples are preserved."
                )
        if self.phase == "stopping":
            if not self.bridge.running():
                self.finish_stop()
        elif self.phase in ("starting_scg", "starting_vcm", "recording"):
            self.fail("SCG recording ended; stopping the paired session.")

    def finish_stop(self):
        if self.worker.running() or self.bridge.running():
            return
        if not self.bundle:
            self.complete()
        elif self.vcm_attempted and self.scanner_stopped:
            self.phase = "exporting_vcm"
            self.command("export")
        else:
            self.export_scg()

    def export_scg(self):
        self.phase = "exporting_scg"
        source = self.bundle.folder / "scg.sqlite"
        if not source.is_file():
            self.errors.append("No SCG session database was created.")
            self.complete()
            return
        self.exporter.start(
            [
                "export",
                str(source),
                str(source.with_suffix(".csv")),
                "--tune-version",
                self.bundle.data["tune_version"],
            ]
        )
        self.changed.emit()

    def export_message(self, data):
        if data.get("exported"):
            self.note("scg_exported", path=Path(data["exported"]).name)
        elif data.get("detail"):
            self.detail.emit(data["detail"])

    def export_ended(self, code):
        if code:
            self.errors.append("SCG CSV export failed. The database can be exported later.")
        self.complete()

    def complete(self):
        self.timer.stop()
        if self.bundle:
            files = self.bundle.data["files"]
            missing = [
                name
                for name in files.values()
                if not (self.bundle.folder / name).is_file()
                or not (self.bundle.folder / name).stat().st_size
            ]
            self.bundle.data["status"] = "partial" if self.errors or missing else "saved"
            self.bundle.data["errors"] = self.errors
            self.bundle.data["missing_files"] = missing
            self.note("finished")
            if self.errors:
                self.bundle.data["status"] = "partial"
            self.detail.emit(f"Paired session {self.bundle.data['status']} · {self.bundle.folder}")
        self.phase = "ready"
        self.active = False
        self.changed.emit()
