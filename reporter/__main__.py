"""Command line entry point.

    python -m reporter run                 # live where credentials exist, sample data elsewhere
    python -m reporter run --mock          # everything on sample data
    python -m reporter run --week-ending 2026-11-29
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

from .config import load_settings
from .pipeline import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reporter", description="Weekly paid media report")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="Run the weekly report")
    r.add_argument("--mock", action="store_true", help="Use sample data for every source")
    r.add_argument("--no-llm", action="store_true", help="Skip the Claude call and write a template draft")
    r.add_argument("--local", action="store_true", help="Write CSVs and draft files only (no Sheets/BigQuery/Gmail)")
    r.add_argument("--crm", choices=["hubspot", "salesforce", "csv", "mock"], help="Override the CRM set in settings.yaml")
    r.add_argument("--week-ending", type=date.fromisoformat, help="Sunday that ends the report week (YYYY-MM-DD)")
    r.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    if args.crm:
        settings.raw["crm"] = args.crm
    result = run(
        settings,
        week_ending=args.week_ending,
        mock=args.mock,
        no_llm=args.no_llm,
        local_only=args.local,
    )

    print(f"Report week: {result.week_start} to {result.week_end}")
    print("Sources:   " + ", ".join(f"{k}={v}" for k, v in result.modes.items()))
    print(f"Flags:     {len(result.flags)}")
    for f in result.flags:
        print(f"  [{f.severity}] {f.platform} / {f.campaign_name}: {f.detail}")
    print(f"Data:      {result.store_location}")
    for p in result.delivery["files"]:
        print(f"Draft:     {p}")
    if result.delivery.get("gmail_draft_id"):
        print(f"Gmail draft created: {result.delivery['gmail_draft_id']} (review and send from Gmail)")
    if result.errors:
        print("Errors:    " + "; ".join(result.errors))
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
