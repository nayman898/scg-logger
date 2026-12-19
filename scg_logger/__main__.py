import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="SCG Logger — read-only acquisition")
    sub = parser.add_subparsers(dest="command")
    worker = sub.add_parser("worker")
    worker.add_argument("--session", required=True)
    worker.add_argument("--port", default="")
    worker.add_argument("--identity", default="")
    worker.add_argument("--demo", action="store_true")
    worker.add_argument("--duration", type=float)
    worker.add_argument(
        "--resume",
        action="store_true",
        help="Internal supervisor recovery; same device/profile only",
    )
    export = sub.add_parser("export")
    export.add_argument("session")
    export.add_argument("csv")
    export.add_argument("--tune-version", default="", help="Owner-reported tune label")
    export.add_argument("--vcm-csv", help="Internal paired export: audit the saved VCM CSV")
    export.add_argument("--expected-channels", default="[]")
    sub.add_parser("ports")
    args = parser.parse_args()
    if args.command == "worker":
        from .worker import main as work

        work(args)
    elif args.command == "export":
        from .store import export_csv

        export_csv(args.session, args.csv, tune_version=args.tune_version)
        result = {"exported": args.csv}
        if args.vcm_csv:
            from .readiness import audit_csv

            try:
                expected = json.loads(args.expected_channels)
                if (
                    not isinstance(expected, list)
                    or not expected
                    or any(not isinstance(name, str) or not name.strip() for name in expected)
                ):
                    raise ValueError("No expected VCM channel list was recorded")
                audit = audit_csv(args.vcm_csv, expected)
            except (OSError, ValueError, StopIteration, csv.Error) as exc:
                audit = {"ok": False, "detail": str(exc)}
            report = Path(args.csv).with_name("vcm-coverage.json")
            report.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
            result["vcm_audit"] = audit
        print(json.dumps(result), flush=True)
    elif args.command == "ports":
        from .transport import available_ports

        print(json.dumps({"ports": available_ports()}), flush=True)
    else:
        from .ui import main as ui

        ui()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"SCG Logger: {exc}", file=sys.stderr)
        sys.exit(1)
