"""One report run: extract -> check -> combine -> rules -> summarize -> verify -> store -> draft -> alert."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import pandas as pd

from . import combine, notify, rules, validate
from .health import NEEDS_ATTENTION, SELF_FIXED, RunHealth, with_retries
from .config import Settings
from .deliver import deliver, render
from .schema import empty_ads, empty_crm
from .sources import build_ad_sources, build_crm_source
from .stores import build_store
from .summarize import TemplateSummarizer, build_payload, build_summarizer
from .verify import unverified_numbers

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    window: combine.Window
    modes: dict[str, str]
    flags: list[rules.Flag]
    scorecard: pd.DataFrame
    summary: str
    store_location: str
    delivery: dict
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    verification: str = ""
    health: RunHealth = field(default_factory=RunHealth)

    @property
    def week_start(self) -> date:
        return self.window.start

    @property
    def week_end(self) -> date:
        return self.window.end


def scorecard_markdown(scorecard: pd.DataFrame, window_weeks: int) -> str:
    if scorecard.empty:
        return "_No campaign data for this period._"
    cols = ["platform", "campaign_name", "spend", "pacing", "conversions", "cpa", "cvr", "opportunities", "pipeline"]
    headers = ["Platform", "Campaign", "Spend", "Pacing", "Conv.", "CPA", "CVR", "Opps", "Pipeline"]
    view = scorecard.copy()
    if "pipeline_window" in view.columns:
        cols.append("pipeline_window")
        headers.append(f"Pipeline ({window_weeks} wk)")
    if "owner" in view.columns and view["owner"].astype(bool).any():
        cols.append("owner")
        headers.append("Owner")
    view = view[cols].copy()
    view["platform"] = view["platform"].map(rules.platform_label)
    money = lambda v: "" if pd.isna(v) else f"{v:,.0f}"  # noqa: E731
    view["spend"] = view["spend"].map(money)
    view["pacing"] = view["pacing"].map(lambda v: "" if pd.isna(v) else f"{v:.0%}")
    view["conversions"] = view["conversions"].map(lambda v: f"{v:,.0f}")
    view["cpa"] = view["cpa"].map(lambda v: "" if pd.isna(v) else f"{v:,.2f}")
    view["cvr"] = view["cvr"].map(lambda v: "" if pd.isna(v) else f"{v:.1%}")
    view["opportunities"] = view["opportunities"].map(lambda v: f"{v:,.0f}")
    view["pipeline"] = view["pipeline"].map(money)
    if "pipeline_window" in view.columns:
        view["pipeline_window"] = view["pipeline_window"].map(money)
    header = "| " + " | ".join(headers) + " |"
    sep = "|" + "|".join(["---"] * len(headers)) + "|"
    body = ["| " + " | ".join(str(v) for v in row) + " |" for row in view.values]
    return "\n".join([header, sep, *body])


def status_markdown(status: dict, verification: str, health: RunHealth | None = None) -> str:
    lines = ["## Data status"]
    if health is not None:
        lines.append("- " + health.markdown())
    for name, s in status["sources"].items():
        bits = [s["mode"]]
        if s.get("currency"):
            bits.append(s["currency"])
        if s.get("timezone"):
            bits.append(s["timezone"])
        if s.get("conversions_by"):
            bits.append(f"conversions by {s['conversions_by'].replace('_', ' ')}")
        lines.append(f"- **{name}**: {', '.join(bits)}")
    lines.append(f"- **Compared with**: {status['compared_with']}")
    lines.append(f"- **Pipeline**: judged on the last {status['pipeline_window_weeks']} weeks, because it lags clicks")
    if verification:
        lines.append(f"- **Summary check**: {verification}")
    for note in status["notes"]:
        lines.append(f"- ⚠️ {note}")
    return "\n".join(lines)


def report_title(settings: Settings, window: combine.Window) -> str:
    base = settings.report.get("title", "Paid Media Report")
    if settings.project:
        base = f"{base} · {settings.project}"
    if window.is_week:
        return f"{base}: week of {window.start:%b} {window.start.day}, {window.start.year}"
    return f"{base}: {window.label}"


def run(
    settings: Settings,
    today: date | None = None,
    week_ending: date | None = None,
    mock: bool = False,
    no_llm: bool = False,
    local_only: bool = False,
    start: date | None = None,
    end: date | None = None,
    compare: str = "baseline",
    compare_start: date | None = None,
    compare_end: date | None = None,
    send_alerts: bool = True,
    retry_sleep=None,
) -> RunResult:
    """Run one report. Whatever happens, output/run_health.json says how it went."""
    today = today or date.today()
    window = combine.report_window(today, settings.baseline_weeks, week_ending, start, end, compare,
                                   compare_start, compare_end, int(settings.raw.get("fiscal_year_start_month", 1)))
    title = report_title(settings, window)
    health = RunHealth(period=f"{window.start.isoformat()} to {window.end.isoformat()}")
    alerts = send_alerts and not local_only
    try:
        result = _run(settings, window, title, today, mock, no_llm, local_only, health, retry_sleep)
    except Exception as exc:
        health.failed = True
        if isinstance(exc, validate.DataCheckFailed):
            for issue in exc.issues:
                if issue.level == "block":
                    health.add("checks", issue.source, issue.message)
        else:
            health.add("run", "pipeline", f"{type(exc).__name__}: {exc}")
        health.write(settings.output_dir, title)
        if alerts:
            notify.send(settings, notify.failure_text(title, str(exc), health), "failure")
        raise
    health.write(settings.output_dir, title)
    if alerts:
        headline = result.summary.split("## What changed")[0].replace("## Headline", "").strip()
        notify.send(settings, notify.draft_ready_text(title, headline, len(result.flags), result.delivery,
                                                      result.notes, health), "success")
    return result


def _run(settings: Settings, window: combine.Window, title: str, today: date, mock: bool, no_llm: bool,
         local_only: bool, health: RunHealth, retry_sleep=None) -> RunResult:
    log.info("Report period %s to %s, compared with %s", window.start, window.end, window.compare_label)
    pcfg = settings.pipeline
    window_weeks = int(pcfg["window_weeks"])
    ranges = window.fetch_ranges(pipeline_weeks=window_weeks * (int(pcfg["baseline_windows"]) + 1))
    reporting, checks = settings.reporting, settings.checks
    strict = settings.require_live and not mock
    retry_kw = {"sleep": retry_sleep} if retry_sleep else {}

    def retried(fn, step, source):
        return with_retries(fn, health, step, source, **retry_kw)

    # 1. Build sources and pre-flight (tokens work, nothing about to expire) ------
    ad_sources = build_ad_sources(settings, mock, anomaly_week_start=window.start)
    crm_source = build_crm_source(settings, mock, anomaly_week_start=window.start)
    modes = {s.platform: s.mode for s in ad_sources} | {f"crm:{crm_source.name}": crm_source.mode}
    errors: list[str] = []
    issues: list[validate.Issue] = []
    usable = []
    for src in [*ad_sources, crm_source]:
        name = getattr(src, "platform", None) or f"crm:{src.name}"
        try:
            for w in retried(src.check, "preflight", name):
                issues.append(validate.Issue("warn", name, w))
                health.add("preflight", name, w)
            usable.append(src)
        except Exception as exc:
            log.exception("%s pre-flight check failed", name)
            errors.append(f"{name}: {exc}")
            health.add("preflight", name, str(exc), auto_fix="left this source out of the report")
    if strict and errors:
        raise RuntimeError("Pre-flight failed: " + "; ".join(errors))

    # 2. Extract (each call retried with backoff) ------------------------------------
    frames = []
    for src in ad_sources:
        if src not in usable:
            continue
        try:
            df = pd.concat([retried(lambda s=s, e=e: src.fetch_daily(s, e), "extract", src.platform)
                            for s, e in ranges], ignore_index=True)
            total = (retried(lambda: src.fetch_account_total(window.start, window.end), "extract", src.platform)
                     if src.mode == "live" else None)
        except Exception as exc:  # one platform failing shouldn't sink a non-strict run
            log.exception("%s fetch failed", src.platform)
            errors.append(f"{src.platform}: {exc}")
            health.add("extract", src.platform, str(exc), auto_fix="retried 3 times, then left it out of the report")
            continue
        df, fx_issues = validate.convert_currency(df, src.platform, src.currency, reporting)
        issues += fx_issues
        rate = float((reporting.get("fx_rates") or {}).get(src.currency, 1.0)) if src.currency != reporting["currency"] else 1.0
        issues += validate.check_ads(src.platform, df, window.start, window.end, total,
                                     float(checks["spend_tolerance_pct"]), rate)
        frames.append(df)
    ads = pd.concat(frames, ignore_index=True) if frames else empty_ads()
    crm = empty_crm()
    crm_stats: dict = {}
    if crm_source in usable:
        try:
            crm_frames = []
            for s, e in ranges:
                crm_frames.append(retried(lambda s=s, e=e: crm_source.fetch_daily(s, e), "extract", f"crm:{crm_source.name}"))
                for k, v in (getattr(crm_source, "stats", {}) or {}).items():
                    crm_stats[k] = crm_stats.get(k, 0) + v if isinstance(v, (int, float)) else v
            crm = pd.concat(crm_frames, ignore_index=True)
        except Exception as exc:
            log.exception("CRM fetch failed")
            errors.append(f"crm: {exc}")
            crm_stats = {}
            health.add("extract", f"crm:{crm_source.name}", str(exc),
                       auto_fix="retried 3 times, then reported without pipeline")
    if strict and errors:
        raise RuntimeError("Data pull failed: " + "; ".join(errors))

    # 3. Filter to the UTMs asked for. Live CRM connectors already filter by UTM
    #    (including utm_medium); this also covers the ad side and sample data.
    contains = [t.lower() for t in settings.filters.get("utm_campaign_contains") or []]
    platforms = {s.platform for s in ad_sources}
    if not crm.empty:
        crm = crm[crm["platform"].isin(platforms)]
    for name, frame in (("ads", ads), ("crm", crm)):
        if contains and not frame.empty:
            keep = frame["campaign_name"].astype(str).str.lower().apply(lambda n: any(t in n for t in contains))
            if name == "ads":
                ads = frame[keep]
            else:
                crm = frame[keep]

    # 4. Combine and check ------------------------------------------------------
    match_stats: dict = {}
    daily = combine.combine_daily(ads, crm, match_stats)
    crm_issues = validate.check_crm(crm_source.name, crm_stats, match_stats, float(checks["max_unmatched_pipeline_pct"]))
    issues += crm_issues
    for issue in crm_issues:  # attribution problems need a person to fix the UTMs
        health.add("checks", issue.source, issue.message, auto_fix="reported with the affected pipeline left unmatched")
    zones = {s.platform: s.timezone for s in ad_sources if s in usable}
    issues += validate.check_timezones(zones, reporting["timezone"])
    blocking = [i for i in issues if i.level == "block"]
    if blocking and checks.get("block_on_fail", True) and not mock:
        raise validate.DataCheckFailed(issues)

    # 5. Periods, pipeline trend and rules ----------------------------------------
    periods = combine.to_periods(daily, window)
    trend = combine.pipeline_trend(daily, window.end, window_weeks, int(pcfg["baseline_windows"]))
    basis = {s.platform: s.conversion_basis for s in ad_sources}
    scorecard, flags = rules.evaluate(periods, window, settings, today=today, conversion_basis=basis, trend=trend)

    notes = [str(i) for i in issues] + [f"missing data: {e}" for e in errors]
    status = {
        "sources": {
            **{
                rules.platform_label(s.platform): {
                    "mode": "live" if s.mode == "live" else "SAMPLE DATA",
                    "currency": s.currency, "timezone": s.timezone, "conversions_by": s.conversion_basis,
                }
                for s in ad_sources
            },
            f"CRM ({crm_source.name})": {"mode": "live" if crm_source.mode == "live" else "SAMPLE DATA"},
        },
        "compared_with": window.compare_label,
        "pipeline_window_weeks": window_weeks,
        "unmatched_pipeline_share": round(match_stats.get("unmatched_share", 0.0), 4),
        "notes": notes,
    }

    # 6. Summarize, then check every number in the summary against the data --------
    payload = build_payload(scorecard, flags, window, periods, trend, status)
    summarizer = build_summarizer(settings, no_llm)
    try:
        summary = retried(lambda: summarizer.summarize(payload), "summary", summarizer.name)
        bad = unverified_numbers(summary, payload)
        if bad and summarizer.name != "template":
            log.warning("Summary used numbers not in the data (%s); asking for a rewrite", bad)
            first_bad = bad
            summary = summarizer.summarize(
                payload,
                feedback=f"Your previous draft used these figures that are not in the data: {', '.join(bad)}. "
                         "Rewrite the note using only numbers from the data.",
            )
            bad = unverified_numbers(summary, payload)
            if not bad:
                health.add("summary", summarizer.name, f"draft used figures not in the data ({', '.join(first_bad)})",
                           SELF_FIXED, auto_fix="asked Claude to rewrite it; the rewrite checked out")
        if bad:
            raise ValueError(f"summary used numbers not in the data: {', '.join(bad)}")
        verification = "every figure in the summary matches the data"
    except Exception as exc:
        log.exception("LLM summary failed or didn't verify, falling back to template")
        errors.append(f"summary: {exc}")
        summary = TemplateSummarizer().summarize(payload)
        verification = f"Claude's draft was replaced by the template draft ({exc})"
        health.add("summary", summarizer.name, str(exc), SELF_FIXED,
                   auto_fix="used the template draft, which only uses numbers from the data")
    modes["summary"] = summarizer.name

    # 7. Draft for review -----------------------------------------------------------
    full_md, html = render(title, summary, scorecard_markdown(scorecard, window_weeks),
                           status_markdown(status, verification, health))
    folder = settings.output_dir / window.start.isoformat()
    try:
        delivery = deliver(settings, folder, title, full_md, html, local_only)
    except Exception as exc:  # Gmail failing still leaves the draft files
        log.exception("Delivery failed")
        delivery = {"files": [str(folder / "report_draft.md"), str(folder / "report_draft.html")], "gmail_draft_id": None}
        health.add("delivery", "gmail", str(exc), auto_fix="the draft is still saved as files in the build artifact")

    # 8. Store, with history (incidents included) -------------------------------------
    flags_df = rules.flags_frame(flags)
    report_log = pd.DataFrame([{
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "period_start": window.start, "period_end": window.end, "compared_with": window.compare_label,
        "sources": "; ".join(f"{k}={v}" for k, v in modes.items()),
        "flags": len(flags), "run_health": health.summary_line(), "notes": " | ".join(notes),
        "verification": verification, "summary": summary,
    }])
    tables = {"daily": daily, "periods": periods, "scorecard": scorecard, "flags": flags_df,
              "pipeline_trend": trend, "report_log": report_log, "incidents": health.frame()}
    if settings.project:  # every stored row says which project it belongs to, so history stays per project
        tables = {k: v.assign(project=settings.project) for k, v in tables.items()}
    try:
        store = build_store(settings, local_only)
        location = retried(lambda: store.write(window.start, tables), "store", settings.store)
    except Exception as exc:
        log.exception("Store write failed")
        health.add("store", settings.store, str(exc), auto_fix="wrote local CSVs instead")
        from .stores import CsvStore

        location = CsvStore(settings.output_dir).write(window.start, tables)

    return RunResult(window, modes, flags, scorecard, summary, location, delivery, errors, notes, verification, health)
