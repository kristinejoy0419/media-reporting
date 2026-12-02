"""The weekly run: extract -> combine -> store -> rules -> summarize -> draft."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

from . import combine, rules
from .config import Settings
from .deliver import deliver, render
from .schema import empty_ads, empty_crm
from .sources import build_ad_sources, build_crm_source
from .stores import build_store
from .summarize import build_payload, build_summarizer

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    week_start: date
    week_end: date
    modes: dict[str, str]
    flags: list[rules.Flag]
    scorecard: pd.DataFrame
    summary: str
    store_location: str
    delivery: dict
    errors: list[str] = field(default_factory=list)


def scorecard_markdown(scorecard: pd.DataFrame) -> str:
    view = scorecard[
        ["platform", "campaign_name", "spend", "pacing", "conversions", "cpa", "cvr", "opportunities", "pipeline"]
    ].copy()
    from .rules import platform_label

    view["platform"] = view["platform"].map(platform_label)
    view["spend"] = view["spend"].map(lambda v: f"{v:,.0f}")
    view["pacing"] = view["pacing"].map(lambda v: "" if pd.isna(v) else f"{v:.0%}")
    view["conversions"] = view["conversions"].map(lambda v: f"{v:,.0f}")
    view["cpa"] = view["cpa"].map(lambda v: "" if pd.isna(v) else f"{v:,.2f}")
    view["cvr"] = view["cvr"].map(lambda v: "" if pd.isna(v) else f"{v:.1%}")
    view["opportunities"] = view["opportunities"].map(lambda v: f"{v:,.0f}")
    view["pipeline"] = view["pipeline"].map(lambda v: f"{v:,.0f}")
    view.columns = ["Platform", "Campaign", "Spend", "Pacing", "Conv.", "CPA", "CVR", "Opps", "Pipeline"]
    header = "| " + " | ".join(view.columns) + " |"
    sep = "|" + "|".join(["---"] * len(view.columns)) + "|"
    body = ["| " + " | ".join(str(v) for v in row) + " |" for row in view.values]
    return "\n".join([header, sep, *body])


def run(
    settings: Settings,
    today: date | None = None,
    week_ending: date | None = None,
    mock: bool = False,
    no_llm: bool = False,
    local_only: bool = False,
) -> RunResult:
    today = today or date.today()
    history_start, week_start, week_end = combine.report_window(today, settings.baseline_weeks, week_ending)
    log.info("Report week %s to %s, baseline from %s", week_start, week_end, history_start)

    # 1. Extract ----------------------------------------------------------------
    ad_sources = build_ad_sources(settings, mock, anomaly_week_start=week_start)
    crm_source = build_crm_source(settings, mock, anomaly_week_start=week_start)
    modes = {s.platform: s.mode for s in ad_sources} | {f"crm:{crm_source.name}": crm_source.mode}
    errors: list[str] = []
    frames = []
    for src in ad_sources:
        try:
            frames.append(src.fetch_daily(history_start, week_end))
        except Exception as exc:  # one platform failing shouldn't sink the report
            log.exception("%s fetch failed", src.platform)
            errors.append(f"{src.platform}: {exc}")
    ads = pd.concat(frames, ignore_index=True) if frames else empty_ads()
    try:
        crm = crm_source.fetch_daily(history_start, week_end)
    except Exception as exc:
        log.exception("CRM fetch failed")
        errors.append(f"crm: {exc}")
        crm = empty_crm()

    # 2. Combine ----------------------------------------------------------------
    daily = combine.combine_daily(ads, crm)
    weekly = combine.to_weekly(daily)

    # 3. Rules ------------------------------------------------------------------
    scorecard, flags = rules.evaluate(weekly, week_start, settings)

    # 4. Store ------------------------------------------------------------------
    store = build_store(settings, local_only)
    location = store.write(
        week_start,
        {"daily": daily, "weekly": weekly, "scorecard": scorecard, "flags": rules.flags_frame(flags)},
    )

    # 5. Summarize --------------------------------------------------------------
    payload = build_payload(scorecard, flags, week_start, weekly)
    summarizer = build_summarizer(settings, no_llm)
    try:
        summary = summarizer.summarize(payload)
    except Exception as exc:
        log.exception("LLM summary failed, falling back to template")
        errors.append(f"summary: {exc}")
        from .summarize import TemplateSummarizer

        summary = TemplateSummarizer().summarize(payload)
    modes["summary"] = summarizer.name
    if errors:
        summary += "\n\n> **Data gaps this run:** " + "; ".join(errors)

    # 6. Draft for review -------------------------------------------------------
    title = f"{settings.report.get('title', 'Weekly Paid Media Report')}: week of {week_start:%b} {week_start.day}, {week_start.year}"
    full_md, html = render(title, summary, scorecard_markdown(scorecard))
    folder = settings.output_dir / week_start.isoformat()
    delivery = deliver(settings, folder, title, full_md, html, local_only)

    return RunResult(
        week_start, week_end, modes, flags, scorecard, summary, location, delivery, errors
    )
