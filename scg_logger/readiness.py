"""Channel admission and exported-data checks; constant readings are legitimate."""

import csv
from collections import Counter
from pathlib import Path

MISSING = {"", "(null)", "null", "nan", "n/a", "unavailable", "not supported", "—", "--"}


def populated(value):
    return value is not None and str(value).strip().casefold() not in MISSING


class ChannelReadiness:
    """Require repeated complete snapshots of the same configured channel list.

    UI population is provisional: no timestamp is exposed for an unchanged value.
    Export validation supplies independent evidence that fields reached the file.
    """

    def __init__(self, expected, confirmations=3):
        if not isinstance(expected, list) or any(not isinstance(name, str) for name in expected):
            raise ValueError("The configured channel list is invalid")
        self.expected = list(expected)
        if not self.expected or any(not name.strip() for name in self.expected):
            raise ValueError("The configured channel list is empty or invalid")
        self.confirmations = confirmations
        self.streak = 0

    def observe(self, channels):
        names = [channel.get("name", "") for channel in channels]
        changed = Counter(names) != Counter(self.expected)
        missing = [
            channel.get("name", "Unnamed channel")
            for channel in channels
            if not populated(channel.get("value"))
        ]
        self.streak = self.streak + 1 if not changed and not missing else 0
        return {
            "ready": self.streak >= self.confirmations,
            "expected_count": len(self.expected),
            "populated_count": sum(populated(c.get("value")) for c in channels),
            "missing": missing,
            "configuration_changed": changed,
            "confirmations": self.streak,
        }


def audit_csv(path: str | Path, expected):
    """Audit actual saved columns without assuming the CSV and host clocks match.

    The first fully populated row is a file offset, not the host readiness marker.
    Later blank rows are reported rather than silently treating them as valid.
    """
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        for row in reader:
            if row == ["[Channel Information]"]:
                break
        else:
            raise ValueError("VCM CSV has no channel information")
        next(reader)  # Native channel identifiers.
        names = next(reader)
        positions = {}
        for index, name in enumerate(names):
            positions.setdefault(name, []).append(index)
        wanted = Counter(expected)
        absent = [name for name, count in wanted.items() if len(positions.get(name, [])) < count]
        columns = [
            (name, index)
            for name, count in wanted.items()
            for index in positions.get(name, [])[:count]
        ]
        for row in reader:
            if row == ["[Channel Data]"]:
                break
        else:
            raise ValueError("VCM CSV has no channel data")
        totals = [0] * len(columns)
        rows = 0
        complete_rows = 0
        first_complete = None
        incomplete_after_ready = 0
        malformed = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(names):
                malformed += 1
                continue
            rows += 1
            present = [populated(row[index]) for _, index in columns]
            totals = [total + int(valid) for total, valid in zip(totals, present)]
            complete = bool(columns) and not absent and all(present)
            if complete:
                complete_rows += 1
                if first_complete is None:
                    first_complete = row[0]
            elif first_complete is not None:
                incomplete_after_ready += 1
        never = absent + [name for (name, _), total in zip(columns, totals) if not total]
        return {
            "ok": bool(rows and complete_rows)
            and not never
            and not incomplete_after_ready
            and not malformed,
            "rows": rows,
            "complete_rows": complete_rows,
            "first_complete_offset_s": first_complete,
            "incomplete_rows_after_first_complete": incomplete_after_ready,
            "malformed_rows": malformed,
            "missing_columns": absent,
            "never_populated": list(dict.fromkeys(never)),
            "fields": [
                {"name": name, "column": index, "populated_rows": total}
                for (name, index), total in zip(columns, totals)
            ],
            "freshness": "Population only; constant values have no independently verified update age",
        }
