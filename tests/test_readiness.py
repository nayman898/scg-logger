import csv
import tempfile
import unittest
from pathlib import Path

from scg_logger.readiness import ChannelReadiness, audit_csv


class ChannelReadinessTests(unittest.TestCase):
    def test_three_complete_snapshots_accept_constant_zero_and_no(self):
        gate = ChannelReadiness(["RPM", "FMEM"])
        channels = [{"name": "RPM", "value": "0 rpm"}, {"name": "FMEM", "value": "No"}]
        self.assertFalse(gate.observe(channels)["ready"])
        self.assertFalse(gate.observe(channels)["ready"])
        self.assertTrue(gate.observe(channels)["ready"])

    def test_blank_resets_streak_and_names_missing_field(self):
        gate = ChannelReadiness(["RPM"])
        gate.observe([{"name": "RPM", "value": "950 rpm"}])
        result = gate.observe([{"name": "RPM", "value": "(null)"}])
        self.assertEqual(result["missing"], ["RPM"])
        self.assertEqual(result["confirmations"], 0)

    def test_configuration_loss_or_duplicate_cannot_pass(self):
        gate = ChannelReadiness(["RPM", "Target"])
        result = gate.observe([{"name": "RPM", "value": "950"}] * 2)
        self.assertTrue(result["configuration_changed"])
        self.assertFalse(result["ready"])

    def test_empty_configuration_is_not_vacuously_ready(self):
        with self.assertRaises(ValueError):
            ChannelReadiness([])


class ExportAuditTests(unittest.TestCase):
    def audit(self, rows, expected=("RPM", "Target"), names=("Offset", "RPM", "Target")):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "vcm.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerows(
                    [
                        ["HP Tuners CSV Log File"],
                        ["[Channel Information]"],
                        list(range(len(names))),
                        names,
                        ["s", "rpm", "rpm"],
                        [],
                        ["[Channel Data]"],
                        *rows,
                    ]
                )
            return audit_csv(path, expected)

    def test_preserves_setup_rows_and_finds_file_readiness_offset(self):
        result = self.audit([["1", "0", ""], ["2", "0", "944"], ["3", "0", "944"]])
        self.assertTrue(result["ok"])
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["first_complete_offset_s"], "2")

    def test_never_recorded_field_is_reported_even_when_other_values_exist(self):
        result = self.audit([["1", "950", ""], ["2", "949", "(null)"]])
        self.assertFalse(result["ok"])
        self.assertEqual(result["never_populated"], ["Target"])

    def test_dropout_after_first_complete_row_is_not_silently_accepted(self):
        result = self.audit([["1", "950", "944"], ["2", "949", ""]])
        self.assertFalse(result["ok"])
        self.assertEqual(result["incomplete_rows_after_first_complete"], 1)

    def test_missing_or_renamed_column_cannot_pass(self):
        result = self.audit([["1", "950", "944"]], names=("Offset", "RPM", "Other"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing_columns"], ["Target"])

    def test_duplicate_channel_names_need_both_populated_columns(self):
        result = self.audit(
            [["1", "950", ""]], expected=("RPM", "RPM"), names=("Offset", "RPM", "RPM")
        )
        self.assertFalse(result["ok"])

    def test_malformed_data_is_not_claimed_complete(self):
        result = self.audit([["1", "950", "944"], ["2", "949"]])
        self.assertFalse(result["ok"])
        self.assertEqual(result["malformed_rows"], 1)
