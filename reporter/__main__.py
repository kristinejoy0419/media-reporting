"""Command line entry point.

    python -m reporter run                          # last full week, live where credentials exist
    python -m reporter run --mock                   # everything on sample data
    python -m reporter run --week-ending 2026-11-29
    python -m reporter run --start 2026-11-01 --end 2026-11-30 --compare previous_month
    python -m reporter run --utm-source linkedin --utm-medium paid_social --utm-campaign webinar
    python -m reporter run --require-live           # scheduled runs: fail instead of using sample data
    python -m reporter utm-audit --mock             # check every ad URL against the UTM taxonomy
    python -m reporter health-issue                 # open/close the GitHub issue from output/run_health.json

Exit codes: 0 healthy or self-fixed, 1 needs attention (draft made), 2 data checks
failed, 3 the run failed. output/run_health.json says what happened either way.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

from .config import apply_project, load_settings
from .pipeline import run
from .validate import DataCheckFailed


def _csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reporter", description="Paid media report")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="Run the report")
    r.add_argument("--mock", action="store_true", help="Use sample data for every source")
    r.add_argument("--no-llm", action="store_true", help="Skip the Claude call and write a template draft")
    r.add_argument("--local", action="store_true", help="Write CSVs and draft files only (no Sheets/BigQuery/Gmail/Slack)")
    r.add_argument("--require-live", action="store_true",
                   help="Fail if any source lacks credentials or errors, instead of using sample data")
    r.add_argument("--crm", choices=["hubspot", "salesforce", "csv", "mock"], help="Override the CRM set in settings.yaml")
    r.add_argument("--store", choices=["csv", "sheets", "bigquery"], help="Override the store set in settings.yaml")
    r.add_argument("--week-ending", type=date.fromisoformat, help="Sunday that ends the report week (YYYY-MM-DD)")
    r.add_argument("--start", type=date.fromisoformat, help="Custom range start (YYYY-MM-DD); needs --end")
    r.add_argument("--end", type=date.fromisoformat, help="Custom range end (YYYY-MM-DD); needs --start")
    r.add_argument("--compare", default="baseline",
                   choices=["baseline", "previous_month", "previous_quarter", "custom", "previous", "last_year"],
                   help="Compare with the 6-week average (default), the previous month, the previous quarter, "
                        "or a custom range (--compare-start/--compare-end)")
    r.add_argument("--compare-start", type=date.fromisoformat, help="Custom comparison start (YYYY-MM-DD)")
    r.add_argument("--compare-end", type=date.fromisoformat, help="Custom comparison end (YYYY-MM-DD)")
    r.add_argument("--utm-source", type=_csv, help="Only these utm_source values / platforms, comma-separated")
    r.add_argument("--utm-medium", type=_csv, help="Only these utm_medium values, comma-separated")
    r.add_argument("--utm-campaign", type=_csv, help="Only campaigns whose name contains one of these, comma-separated")
    r.add_argument("--project", help="Report on one project from settings.yaml `projects` (its utm_campaign codes); history is kept per project")
    r.add_argument("-v", "--verbose", action="store_true")
    a = sub.add_parser("utm-audit", help="Pull every ad's landing page URL and check it against the UTM taxonomy")
    a.add_argument("--mock", action="store_true", help="Use the sample ads")
    a.add_argument("--local", action="store_true", help="Write files to output/utm_audit only, not Sheets/BigQuery")
    a.add_argument("--platform", type=_csv, help="Only these platforms: google_ads, linkedin, meta, dv360, reddit")
    a.add_argument("--require-live", action="store_true", help="Fail instead of using sample ads for a platform")
    a.add_argument("--daily", action="store_true",
                   help="Daily watch: check pages of new ads only and post new mis-tagged ads to Slack")
    a.add_argument("--no-page-checks", action="store_true", help="Skip the landing page, form and pixel checks")
    a.add_argument("--notify", action="store_true", help="Post the fix list to Slack (as a Google Sheet when UTM_FIXES_SHEET_ID is set)")
    a.add_argument("-v", "--verbose", action="store_true")
    h = sub.add_parser("health-issue", help="Open, update or close the GitHub issue for the latest run's health")
    h.add_argument("--path", default="output/run_health.json")
    h.add_argument("--run-url", default="")
    args = parser.parse_args(argv)
    if args.command == "health-issue":
        from pathlib import Path

        from .github_issue import sync

        print(sync(Path(args.path), args.run_url))
        return 0
    if args.command == "utm-audit":
        return _utm_audit(args)
    if (args.start is None) != (args.end is None):
        parser.error("--start and --end go together")

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    if args.crm:
        settings.raw["crm"] = args.crm
    if args.store:
        settings.raw["store"] = args.store
    if args.require_live:
        settings.raw["require_live"] = True
    filters = settings.raw.setdefault("filters", {})
    for key, value in (("utm_source", args.utm_source), ("utm_medium", args.utm_medium),
                       ("utm_campaign_contains", args.utm_campaign)):
        if value:
            filters[key] = value
    if getattr(args, "project", None):
        try:
            apply_project(settings, args.project)
        except KeyError as exc:
            parser.error(str(exc))

    try:
        result = run(
            settings,
            week_ending=args.week_ending,
            mock=args.mock,
            no_llm=args.no_llm,
            local_only=args.local,
            start=args.start,
            end=args.end,
            compare=args.compare,
            compare_start=args.compare_start,
            compare_end=args.compare_end,
        )
    except DataCheckFailed as exc:
        print("Stopped: the data checks failed, so no draft was written.")
        for issue in exc.issues:
            print(f"  [{issue.level}] {issue}")
        print(f"Run health written to {settings.output_dir / 'run_health.json'}")
        return 2
    except Exception as exc:  # noqa: BLE001 - report it, then fail the job
        logging.getLogger("reporter").exception("Run failed")
        print(f"Run failed: {exc}")
        print(f"Run health written to {settings.output_dir / 'run_health.json'}")
        return 3

    print(f"Report period: {result.window.start} to {result.window.end} (vs {result.window.compare_label})")
    print("Sources:   " + ", ".join(f"{k}={v}" for k, v in result.modes.items()))
    print(f"Flags:     {len(result.flags)}")
    for f in result.flags:
        owner = f" -> {f.owner}" if f.owner else ""
        print(f"  [{f.severity}{', provisional' if f.provisional else ''}] {f.platform} / {f.campaign_name}: {f.detail}{owner}")
    print(f"Summary:   {result.verification}")
    print(f"Health:    {result.health.summary_line()}")
    for i in result.health.incidents:
        print(f"  [{i.status}] {i.source} ({i.step}): {i.what}" + (f" -> {i.how_to_fix}" if i.how_to_fix else ""))
    print(f"Data:      {result.store_location}")
    for p in result.delivery["files"]:
        print(f"Draft:     {p}")
    if result.delivery.get("gmail_draft_id"):
        print(f"Gmail draft created: {result.delivery['gmail_draft_id']} (review and send from Gmail)")
    for n in result.notes:
        print(f"Note:      {n}")
    if result.errors:
        print("Errors:    " + "; ".join(result.errors))
    return 1 if result.health.state == "needs attention" else 0


def _utm_audit(args) -> int:
    from .utm_audit import new_ads_alert, run_audit

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    if args.require_live:
        settings.raw["require_live"] = True
    pages = "off" if args.no_page_checks else ("new" if args.daily else "all")
    result = run_audit(settings, mock=args.mock, platforms=args.platform, local_only=args.local,
                       page_checks=pages, notify=args.notify or args.daily)
    s = result.summary()
    print("Sources:   " + ", ".join(f"{k}={v}" for k, v in result.modes.items()))
    print(f"Checked:   {s['urls']} unique URLs across {s['ads']} ads ({s['new_ads']} new since the last scan)")
    print(f"Result:    {s['compliance_pct']}% compliant: {s['pass']} pass, {s['fix']} fix ready, {s['review']} need review")
    if s["weekly_spend"]:
        print(f"Spend:     ${s['spend_at_risk']:,.0f} of ${s['weekly_spend']:,.0f} a week runs on URLs with problems")
    for _, r in result.urls[result.urls["status"] != "pass"].iterrows():
        print(f"  [{r['status']}] {r['platform_label']} / {r['campaign_name']} ({r['ads']} ads): {r['issues']}")
        if r["clean_url"] and r["clean_url"] != r["final_url"]:
            print(f"      clean: {r['clean_url']}")
    for _, c in result.campaigns[~result.campaigns["consistent"]].iterrows():
        print(f"  [mixed] {c['platform_label']} / {c['campaign_name']} uses several utm_campaign values: "
              f"{c['utm_campaign_values']}")
    for _, t in result.not_live.iterrows():
        print(f"  [not live] {t['platform'] or 'any'} / {t['campaign']} is in the tracker but has no live ads")
    for _, t in result.tracking.iterrows():
        print(f"  [{'ok' if t['ok'] else 'check'}] {t['platform']} {t['check']}: {t['detail']}")
    for _, t in result.unmatched_leads.iterrows():
        print(f"  [leads] {t['leads']} recent leads have utm_campaign '{t['utm_campaign']}', which matches no Salesforce Campaign")
    if args.daily:
        print("Alert:     " + (new_ads_alert(result).splitlines()[0] if new_ads_alert(result) else "no new mis-tagged ads"))
    print(f"Fix list:  {settings.output_dir / 'utm_audit' / 'fixes.csv'} (posted to Slack as a Google Sheet with --notify)")
    print(f"Files:     {settings.output_dir / 'utm_audit'}")
    errors = [k for k, v in result.modes.items() if str(v).startswith("error")]
    return 3 if errors else (1 if s["review"] else 0)

if __name__ == "__main__":
    sys.exit(main())
