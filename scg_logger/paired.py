"""Coordinate independent recorders; keep their files and timing evidence together."""

import json
import os
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from .readiness import ChannelReadiness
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
            "official_windows": [],
            "channel_readiness": {
                "state": "not_checked",
                "evidence": "UI population pending; exported CSV audited after stopping",
            },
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


class ChannelProbe(ScannerBridge):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.deadline = 6


class PairedSession(QObject):
    changed = Signal()
    detail = Signal(str)
    record = Signal(object)

    def __init__(self, worker, root, parent=None, *, bridge=None, exporter=None, probe=None):
        super().__init__(parent)
        self.worker = worker
        self.root = root
        self.bridge = bridge or ScannerBridge(self)
        self.exporter = exporter or Supervisor(self, deadline=120)
        self.probe = probe or ChannelProbe(self)
        self.probe.message.connect(self.channel_message)
        self.probe.ended.connect(self.channel_ended)
        self.probe_timer = QTimer(self)
        self.probe_timer.setInterval(2000)
        self.probe_timer.timeout.connect(self.poll_channels)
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
        self.channel_gate = None
        self.readiness_summary = "Channels have not been checked"
        self.probe_reply = None
        self.readiness_deadline = 0
        self.last_scg_valid = 0
        self.audit_received = False

    def start(self, tune_version=""):
        if (
            self.active
            or self.worker.running()
            or self.bridge.running()
            or self.exporter.running()
            or self.probe.running()
        ):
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
        self.channel_gate = None
        self.last_scg_valid = 0
        self.audit_received = False
        self.readiness_summary = "Checking Scanner configuration"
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
                self.channel_gate = ChannelReadiness(result.get("channel_names") or [])
                self.bundle.data["expected_channels"] = self.channel_gate.expected
                self.bundle.data["scanner_pid"] = self.scanner_pid
                self.note("vcm_ready", **result)
            except (OSError, ValueError, TypeError) as exc:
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
                self.phase = "preparing"
                self.bundle.data["status"] = "preparing"
                self.note("recording_confirmed")
                self.detail.emit(
                    "Capturing setup data; checking all VCM fields. No test window yet."
                )
                self.recheck_channels()
        elif action == "stop":
            # An unconfirmed stop must not be followed by save/export operations.
            self.scanner_stopped = bool(result.get("ok"))
            self.finish_stop()
        elif action == "export":
            self.export_scg()
        self.changed.emit()

    def scg_message(self, data):
        age = data.get("sample_age_s", 0)
        if (
            (data.get("latest") or {}).get("quality") == "valid"
            and isinstance(age, (int, float))
            and 0 <= age < 1
        ):
            self.last_scg_valid = time.monotonic()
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

    def recheck_channels(self):
        """Retry admission without touching either recording or its channel profile."""
        if (
            not self.active
            or self.phase not in ("preparing", "readiness_blocked")
            or self.probe.running()
        ):
            return
        self.phase = "preparing"
        self.channel_gate.streak = 0
        self.readiness_deadline = time.monotonic() + 60
        self.readiness_summary = "Capturing setup data; waiting for all channel values"
        self.probe_timer.setInterval(2000)
        self.probe_timer.start()
        self.poll_channels()
        self.changed.emit()

    def poll_channels(self):
        if not self.active or self.phase not in ("preparing", "recording"):
            return
        if self.phase == "preparing" and time.monotonic() >= self.readiness_deadline:
            self.phase = "readiness_blocked"
            self.probe_timer.stop()
            self.bundle.data["channel_readiness"]["state"] = "blocked"
            self.note("channel_readiness_timeout")
            self.readiness_summary += (
                " · Check limit reached; use Recheck channels after resolving it"
            )
            self.detail.emit(self.readiness_summary)
            self.changed.emit()
            return
        if not self.probe.running():
            self.probe_reply = None
            self.probe.start(["-Action", "channels", "-ScannerId", str(self.scanner_pid)])

    def channel_message(self, data):
        if data.get("scanner_action") == "channels":
            self.probe_reply = data

    def close_official_window(self, reason):
        windows = self.bundle.data["official_windows"]
        if windows and "ended_utc" not in windows[-1]:
            windows[-1].update(
                ended_utc=utc_now(), ended_monotonic_s=time.monotonic(), ended_reason=reason
            )
            self.note("official_window_ended", reason=reason)

    def channel_ended(self, code):
        if not self.active or self.phase not in ("preparing", "recording"):
            return
        result = self.probe_reply or {}
        try:
            if code or not result.get("ok"):
                raise ValueError(result.get("detail") or "Channel check unavailable")
            channels = result.get("channels")
            if not isinstance(channels, list) or any(not isinstance(c, dict) for c in channels):
                raise ValueError("Channel check returned an invalid snapshot")
            state = self.channel_gate.observe(channels)
            scg_fresh = time.monotonic() - self.last_scg_valid < 3
            if not scg_fresh:
                self.channel_gate.streak = 0
                state.update(ready=False, confirmations=0)
            missing = ", ".join(state["missing"]) or "none"
            issue = (
                "Channel configuration changed"
                if state["configuration_changed"]
                else f"Missing: {missing}"
                if state["missing"]
                else "Waiting for fresh valid SCG data"
                if not scg_fresh
                else f"Confirming complete values: {state['confirmations']}/3"
            )
            self.bundle.data["channel_readiness"] = {
                **state,
                "state": "ready" if state["ready"] else "preparing",
                "freshness": "VCM displayed values only; unchanged value age unverified",
            }
        except (ValueError, TypeError) as exc:
            self.channel_gate.streak = 0
            state = {"ready": False}
            issue = str(exc)
            self.bundle.data["channel_readiness"] = {"state": "preparing", "detail": issue}
        if state["ready"]:
            if self.phase != "recording":
                self.phase = "recording"
                self.bundle.data["status"] = "recording"
                self.bundle.data["official_windows"].append(
                    {"started_utc": utc_now(), "started_monotonic_s": time.monotonic()}
                )
                self.note("official_window_started", channel_count=len(self.channel_gate.expected))
                self.detail.emit("All configured values present; official test window started")
            self.readiness_summary = (
                f"Ready · {len(self.channel_gate.expected)} fields present · "
                "display freshness unverified; CSV checked after export"
            )
            self.probe_timer.setInterval(5000)
        else:
            if self.phase == "recording":
                self.close_official_window(issue)
                self.phase = "preparing"
                self.bundle.data["status"] = "preparing"
                self.readiness_deadline = time.monotonic() + 60
                self.probe_timer.setInterval(2000)
            self.readiness_summary = "Setup capture · " + issue
            self.note("channel_check", detail=issue)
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
        self.probe_timer.stop()
        if self.probe.running():
            self.probe.stop()
        if self.bundle:
            self.close_official_window("stop_requested")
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
        elif self.phase in (
            "starting_scg",
            "starting_vcm",
            "preparing",
            "readiness_blocked",
            "recording",
        ):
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
                "--vcm-csv",
                str(self.bundle.folder / "vcm.csv"),
                "--expected-channels",
                json.dumps(self.bundle.data.get("expected_channels", [])),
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
        if "vcm_audit" in data:
            self.audit_received = True
            self.bundle.data["vcm_csv_audit"] = data["vcm_audit"]
            self.note("vcm_csv_audited", ok=bool(data["vcm_audit"].get("ok")))
            if not data["vcm_audit"].get("ok"):
                self.errors.append(
                    "VCM CSV channel coverage is incomplete or could not be verified."
                )

    def export_ended(self, code):
        if code:
            self.errors.append("SCG CSV export failed. The database can be exported later.")
        if not self.audit_received:
            self.errors.append("VCM CSV channel audit did not return a result.")
        self.complete()

    def complete(self):
        self.timer.stop()
        self.probe_timer.stop()
        if self.bundle:
            if not self.bundle.data["official_windows"]:
                self.errors.append("No official test window: channel readiness was not confirmed.")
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
        audit = self.bundle.data.get("vcm_csv_audit", {}) if self.bundle else {}
        self.readiness_summary = (
            "Stopped · exported VCM channel coverage verified"
            if audit.get("ok") and not self.errors
            else "Stopped · channel coverage incomplete or unverified; see session details"
        )
        self.phase = "ready"
        self.active = False
        self.changed.emit()
