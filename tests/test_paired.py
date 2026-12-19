import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from scg_logger.paired import Bundle, PairedSession

APP = None


def setUpModule():
    global APP
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    APP = QApplication.instance() or QApplication([])


class FakeProcess(QObject):
    message = Signal(dict)
    ended = Signal(int)

    def __init__(self):
        super().__init__()
        self.busy = False
        self.calls = []
        self.stop_calls = 0
        self.audit_result = {"ok": True, "rows": 10}

    def running(self):
        return self.busy

    def start(self, args):
        assert not self.busy
        self.calls.append(args)
        self.busy = True

    def stop(self):
        self.stop_calls += 1

    def finish(self, data=None, code=0):
        if data:
            self.message.emit(data)
        if (
            not code
            and self.calls
            and self.calls[-1][0] == "export"
            and "--vcm-csv" in self.calls[-1]
        ):
            self.message.emit({"vcm_audit": self.audit_result})
        self.busy = False
        self.ended.emit(code)


class PairedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worker, self.bridge, self.exporter = [FakeProcess() for _ in range(3)]
        self.probe = FakeProcess()
        self.pair = PairedSession(
            self.worker, self.tmp.name, bridge=self.bridge, exporter=self.exporter, probe=self.probe
        )
        self.addCleanup(self.pair.timer.stop)
        self.addCleanup(self.pair.probe_timer.stop)
        self.recorded = []
        self.pair.record.connect(self.record)

    def record(self, path):
        self.recorded.append(path)
        path.write_bytes(b"test database placeholder")
        self.worker.busy = True

    def start(self, tune_version=""):
        with patch("scg_logger.paired.os.name", "nt"):
            self.pair.start(tune_version)

    def reply(self, action, ok=True):
        self.bridge.finish(
            {
                "scanner_action": action,
                "ok": ok,
                "scanner_pid": 123,
                "channel_names": ["Engine RPM", "Idle Desired RPM"],
                "detail": "" if ok else "Test failure",
            }
        )

    def ready(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.reply("start")
        self.admit()

    def snapshot(self, missing=False):
        if not self.probe.running():
            self.pair.poll_channels()
        self.probe.finish(
            {
                "scanner_action": "channels",
                "ok": True,
                "channels": [
                    {"name": "Engine RPM", "value": "0 rpm"},
                    {"name": "Idle Desired RPM", "value": "(null)" if missing else "944 rpm"},
                ],
            }
        )

    def admit(self):
        for _ in range(3):
            self.snapshot()

    def test_preflight_failure_never_opens_serial_or_stops_existing_vcm_log(self):
        self.start()
        self.reply("check", False)
        self.assertFalse(self.pair.active)
        self.assertEqual(self.recorded, [])
        self.assertEqual([call[1] for call in self.bridge.calls], ["check"])

    def test_missing_field_blocks_official_window_without_restarting_recorders(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.reply("start")
        for _ in range(3):
            self.snapshot(missing=True)
        self.assertEqual(self.pair.phase, "preparing")
        self.assertIn("Idle Desired RPM", self.pair.readiness_summary)
        self.assertEqual(self.pair.bundle.data["official_windows"], [])
        self.assertEqual(self.worker.stop_calls, 0)
        self.assertEqual([c[1] for c in self.bridge.calls], ["check", "start"])
        self.assertTrue(self.recorded[0].is_file())

    def test_timeout_keeps_setup_capture_and_manual_recheck_does_not_restart(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.reply("start")
        self.snapshot(missing=True)
        self.pair.readiness_deadline = 0
        self.pair.poll_channels()
        self.assertEqual(self.pair.phase, "readiness_blocked")
        self.assertFalse(self.pair.probe_timer.isActive())
        self.assertTrue(self.worker.running())
        self.pair.recheck_channels()
        self.admit()
        self.assertEqual(self.pair.phase, "recording")
        self.assertEqual(self.worker.stop_calls, 0)
        self.assertEqual([c[1] for c in self.bridge.calls], ["check", "start"])

    def test_lost_channel_closes_window_and_recovery_opens_another(self):
        self.ready()
        self.snapshot(missing=True)
        self.assertEqual(self.pair.phase, "preparing")
        self.assertIn("ended_utc", self.pair.bundle.data["official_windows"][0])
        self.admit()
        self.assertEqual(len(self.pair.bundle.data["official_windows"]), 2)
        self.assertEqual(self.worker.stop_calls, 0)

    def test_stale_scg_prevents_channel_admission_even_with_full_vcm_values(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.reply("start")
        self.pair.last_scg_valid = 0
        self.admit()
        self.assertEqual(self.pair.phase, "preparing")
        self.assertIn("SCG", self.pair.readiness_summary)

    def test_probe_error_is_contained_without_stopping_data_capture(self):
        self.ready()
        self.pair.poll_channels()
        self.probe.finish(code=-1)
        self.assertEqual(self.pair.phase, "preparing")
        self.assertTrue(self.worker.running())
        self.assertEqual(self.worker.stop_calls, 0)

    def test_csv_audit_can_reject_ui_readiness(self):
        self.ready()
        self.exporter.audit_result = {"ok": False, "never_populated": ["Idle Desired RPM"]}
        self.pair.stop()
        self.worker.finish()
        self.reply("stop")
        for name in ("vcm.hpl", "vcm.csv", "scg.csv"):
            (self.pair.bundle.folder / name).write_text("test log")
        self.reply("export")
        self.exporter.finish()
        self.assertEqual(self.pair.bundle.data["status"], "partial")
        self.assertFalse(self.pair.bundle.data["vcm_csv_audit"]["ok"])

    def test_vcm_waits_for_first_scg_sample_and_files_share_folder(self):
        self.start()
        self.reply("check")
        self.assertEqual([call[1] for call in self.bridge.calls], ["check"])
        self.worker.message.emit({"state": "retrying"})
        self.assertEqual(self.pair.phase, "starting_scg")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.assertEqual(self.bridge.calls[-1], ["-Action", "start", "-ScannerId", "123"])
        self.assertEqual(self.recorded[0].parent, self.pair.bundle.folder)
        self.reply("start")
        self.assertEqual(self.pair.phase, "preparing")

    def test_stop_waits_for_both_recorders_then_exports(self):
        self.ready()
        self.pair.stop()
        self.reply("stop")
        self.assertEqual(self.bridge.calls[-1][1], "stop")
        self.worker.finish()
        self.assertEqual(self.bridge.calls[-1][1], "export")
        for name in ("vcm.hpl", "vcm.csv"):
            (self.pair.bundle.folder / name).write_text("test log")
        self.reply("export")
        self.assertEqual(self.exporter.calls[-1][0], "export")
        (self.pair.bundle.folder / "scg.csv").write_text("test CSV")
        self.exporter.finish()
        saved = json.loads((self.pair.bundle.folder / "session.json").read_text())
        self.assertEqual(saved["status"], "saved")
        self.assertFalse(self.pair.active)

    def test_scg_stop_before_vcm_stop_ack_cannot_export_early(self):
        self.ready()
        self.pair.stop()
        self.worker.finish()
        self.assertEqual(self.bridge.calls[-1][1], "stop")
        self.reply("stop")
        self.assertEqual(self.bridge.calls[-1][1], "export")

    def test_stop_during_start_stops_vcm_after_start_ack(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.pair.stop()
        self.worker.finish()
        self.reply("start")
        self.assertEqual(self.bridge.calls[-1][1], "stop")
        self.assertEqual(self.pair.phase, "stopping")

    def test_failed_start_while_stopping_still_finishes(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.pair.stop()
        self.worker.finish()
        self.reply("start", False)
        self.assertEqual(self.bridge.calls[-1][1], "stop")

    def test_warmup_and_stale_samples_do_not_start_vcm(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "warmup"}})
        self.worker.message.emit({"latest": {"quality": "valid"}, "sample_age_s": 2})
        self.assertEqual(self.pair.phase, "starting_scg")
        self.assertEqual([call[1] for call in self.bridge.calls], ["check"])

    def test_helper_error_exit_does_not_count_as_success(self):
        self.start()
        self.bridge.finish({"scanner_action": "check", "ok": True, "scanner_pid": 123}, code=1)
        self.assertFalse(self.pair.active)
        self.assertEqual(self.recorded, [])

    def test_explicit_start_refusal_does_not_stop_someone_elses_recording(self):
        self.start()
        self.reply("check")
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.bridge.finish(
            {
                "scanner_action": "start",
                "ok": False,
                "invoked_utc": None,
                "detail": "Scanner is already recording.",
            },
            code=1,
        )
        self.worker.finish()
        self.assertEqual([call[1] for call in self.bridge.calls], ["check", "start"])
        self.assertEqual(self.exporter.calls[-1][0], "export")

    def test_manifest_write_failure_still_stops_and_exports(self):
        self.ready()
        with patch.object(self.pair.bundle, "save", side_effect=OSError("Disk unavailable")):
            self.pair.stop()
            self.worker.finish()
            self.reply("stop")
            self.reply("export", False)
            self.exporter.finish(code=1)
        self.assertFalse(self.pair.active)
        self.assertEqual(self.pair.bundle.data["status"], "partial")
        self.assertTrue(any("manifest" in error for error in self.pair.errors))

    def test_final_manifest_failure_cannot_report_saved(self):
        self.ready()
        self.pair.stop()
        self.worker.finish()
        self.reply("stop")
        for name in ("vcm.hpl", "vcm.csv", "scg.csv"):
            (self.pair.bundle.folder / name).write_text("test log")
        self.reply("export")
        with patch.object(self.pair.bundle, "save", side_effect=OSError("Disk unavailable")):
            self.exporter.finish()
        self.assertFalse(self.pair.active)
        self.assertEqual(self.pair.bundle.data["status"], "partial")

    def test_stop_during_preflight_does_not_start_either_recorder(self):
        self.start()
        self.pair.stop()
        self.reply("check")
        self.assertFalse(self.pair.active)
        self.assertEqual(self.recorded, [])
        self.assertEqual([call[1] for call in self.bridge.calls], ["check"])

    def test_scg_crash_marks_bundle_partial_even_when_outputs_exist(self):
        self.ready()
        self.pair.stop()
        self.worker.finish(code=1)
        self.reply("stop")
        for name in ("vcm.hpl", "vcm.csv", "scg.csv"):
            (self.pair.bundle.folder / name).write_text("test log")
        self.reply("export")
        self.exporter.finish()
        self.assertEqual(self.pair.bundle.data["status"], "partial")

    def test_unconfirmed_vcm_stop_preserves_scg_and_marks_partial(self):
        self.ready()
        self.pair.stop()
        self.worker.finish()
        self.bridge.finish(code=-1)
        self.assertEqual(self.exporter.calls[-1][0], "export")
        self.assertNotIn("export", [call[1] for call in self.bridge.calls])
        self.exporter.finish(code=1)
        self.assertEqual(self.pair.bundle.data["status"], "partial")
        self.assertIn("vcm.hpl", self.pair.bundle.data["missing_files"])
        self.assertTrue(self.recorded[0].exists())

    def test_timeout_before_scg_data_does_not_start_vcm(self):
        self.start()
        self.reply("check")
        self.pair.timer.timeout.emit()
        self.worker.finish()
        self.assertEqual([call[1] for call in self.bridge.calls], ["check"])
        self.exporter.finish()
        self.assertEqual(self.pair.bundle.data["status"], "partial")

    def test_repeated_stop_is_idempotent(self):
        self.ready()
        self.pair.stop()
        self.pair.stop()
        self.assertEqual(self.worker.stop_calls, 1)
        self.assertEqual([call[1] for call in self.bridge.calls].count("stop"), 1)

    def test_start_label_is_saved_before_recording_and_reused_at_export(self):
        self.start(" v012 ")
        self.reply("check")
        saved = json.loads((self.pair.bundle.folder / "session.json").read_text())
        self.assertEqual(saved["tune_version"], "v012")
        self.assertEqual(saved["tune_version_source"], "user_reported")
        self.assertTrue(self.recorded[0].parent.name.endswith("-v012"))
        self.worker.message.emit({"latest": {"quality": "valid"}})
        self.reply("start")
        self.pair.stop()
        self.worker.finish()
        self.reply("stop")
        self.reply("export")
        self.assertEqual(self.exporter.calls[-1][-2:], ["--tune-version", "v012"])
        self.assertEqual(len(self.exporter.calls), 1)

    def test_folder_label_cannot_escape_session_root(self):
        bundle = Bundle(self.tmp.name, '../v012: "test"/\\bad?')
        self.assertEqual(bundle.folder.parent.resolve(), Path(self.tmp.name).resolve())
        self.assertIn("v012-test-bad", bundle.folder.name)
        self.assertEqual(bundle.data["tune_version"], '../v012: "test"/\\bad?')

    def test_bundle_names_are_unique_and_manifest_is_readable(self):
        first, second = Bundle(self.tmp.name), Bundle(self.tmp.name)
        self.assertNotEqual(first.folder, second.folder)
        self.assertEqual(
            json.loads((first.folder / "session.json").read_text())["status"], "starting"
        )
        self.assertFalse((first.folder / "session.tmp").exists())


if __name__ == "__main__":
    unittest.main()
