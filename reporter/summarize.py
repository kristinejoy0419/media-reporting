"""Turns flagged results into a plain-English draft.

Two summarizers share one interface:
  ClaudeSummarizer    calls the Claude API (Anthropic Python SDK)
  TemplateSummarizer  no API call; deterministic text, used when no API key
                      is set so the pipeline still runs end to end

The LLM only ever sees numbers the pipeline already computed. It is asked to
explain and recommend, not to calculate; verify.py then checks every figure in
its draft against those numbers, and the draft is always reviewed by a person
before it goes anywhere.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

import pandas as pd

from .config import Settings, env
from .rules import Flag, platform_label

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are a senior B2B paid media analyst writing the weekly performance note for a \
marketing team. The data comes from Google Ads, LinkedIn Ads, Meta Ads and the CRM, \
and an automated rules engine has already flagged the campaigns that need attention.

Write for busy marketers and sales leaders. Use plain English, short paragraphs and \
bullets. Use only the numbers provided, written as they appear or rounded; never \
invent, add up or recompute figures (percent changes are already in the data as \
fractions: 0.42 means up 42%). Every number you write is checked against the data \
automatically. When you give a likely reason, present it as a hypothesis to check \
(for example "likely", "worth checking whether"), because you cannot see the ad \
accounts themselves.

The report period may be a week or any other range; describe it with the \
"report_period" and "compared_with" values. Read "data_status" first: if a source \
is missing or a data note applies, say so in the headline rather than drawing \
conclusions from partial data. Flags marked "provisional" are based on conversions \
that can still fill in; say so. Pipeline is judged on a trailing multi-week window \
because it lags clicks by weeks; describe it that way. Where a flag has an "owner", \
name them in the next step.

Use exactly these Markdown sections:
## Headline
Two or three sentences: total spend, conversions and pipeline vs the comparison, and \
the one thing the reader most needs to know.
## What changed
One bullet per flagged issue, most serious first, with the numbers.
## Likely reasons
For each issue, the most plausible causes in paid media terms (auction pressure, \
budget or bid changes, creative fatigue, tracking or form breakage, audience \
saturation, seasonality).
## Recommended next steps
Specific, owner-ready actions, ordered by impact. Say what to check first.
## Wins worth noting
Anything that improved meaningfully, if present. Omit the section if nothing did.
## Needs your context
Questions the reviewer should answer before sending (planned changes, launches, \
tracking updates) that would change the interpretation.
"""


def build_payload(
    scorecard: pd.DataFrame,
    flags: list[Flag],
    window,
    periods: pd.DataFrame,
    trend: pd.DataFrame | None = None,
    data_status: dict | None = None,
) -> dict:
    """Compact JSON the LLM reads: totals, platform rollup, flags, wins and data status.

    `window` is a combine.Window (or a week-start date for a weekly report).
    """
    from .combine import Window

    if not isinstance(window, Window):
        window = Window(window, window + timedelta(days=6), "baseline")
    if "period_start" not in periods.columns and "week_start" in periods.columns:
        periods = periods.rename(columns={"week_start": "period_start"})
    metrics = ["spend", "impressions", "clicks", "conversions", "opportunities", "pipeline"]

    def totals(df: pd.DataFrame) -> dict:
        t = df[metrics].sum() if not df.empty else pd.Series(0.0, index=metrics)
        return {k: round(float(v), 2) for k, v in t.items()}

    def changes(now: dict, base: dict) -> dict:
        return {k: round((now[k] - base[k]) / base[k], 4) for k in now if base.get(k)}

    hist = periods[periods["period_start"] != window.start]
    n_periods = max(hist["period_start"].nunique(), 1)
    baseline_totals = {k: round(v / n_periods, 2) for k, v in totals(hist).items()}
    this_period = totals(scorecard) if not scorecard.empty else totals(hist.iloc[0:0])

    by_platform = []
    for platform, grp in (scorecard.groupby("platform") if not scorecard.empty else []):
        ph = hist[hist["platform"] == platform]
        now = totals(grp)
        avg = {k: round(v / n_periods, 2) for k, v in totals(ph).items()}
        by_platform.append({"platform": platform, "this_period": now, "comparison": avg, "change_pct": changes(now, avg)})

    # Wins: trailing pipeline well above normal on real deal volume, for campaigns with no flags.
    flagged = {(f.platform, f.campaign_name) for f in flags}
    wins, trend_rows = [], []
    if trend is not None and not trend.empty:
        for _, t in trend.iterrows():
            base = t.get("pipeline_window_baseline")
            if pd.isna(base) or not base:
                continue
            trend_rows.append({
                "platform": t["platform"], "campaign": t["campaign_name"],
                "pipeline_window": round(float(t["pipeline_window"]), 0),
                "pipeline_window_baseline": round(float(base), 0),
                "change_pct": round(float((t["pipeline_window"] - base) / base), 4),
            })
            if (t["platform"], t["campaign_name"]) in flagged:
                continue
            if t["pipeline_window"] > 1.5 * base and t["opps_window"] >= 4:
                wins.append(trend_rows[-1])

    status = data_status or {}
    return {
        "report_period": f"{window.start.isoformat()} to {window.end.isoformat()}",
        "compared_with": window.compare_label,
        "pipeline_window_weeks": (status.get("pipeline_window_weeks") or 4),
        "data_status": status,
        "totals_this_period": this_period,
        "totals_comparison": baseline_totals,
        "totals_change_pct": changes(this_period, baseline_totals),
        "by_platform": by_platform,
        "flags": [f.to_dict() for f in flags],
        "pipeline_trend": trend_rows,
        "wins": wins,
        "campaign_names": sorted(set(scorecard["campaign_name"].astype(str))) if not scorecard.empty else [],
    }


class ClaudeSummarizer:
    name = "claude"

    def __init__(self, settings: Settings):
        import anthropic

        self.client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
        self.model = settings.llm.get("model", "claude-opus-5-5")
        self.effort = settings.llm.get("effort", "medium")
        self.max_tokens = int(settings.llm.get("max_tokens", 16000))

    def summarize(self, payload: dict, feedback: str | None = None) -> str:
        content = "Here is this period's data as JSON. Write the note.\n\n" + json.dumps(payload, indent=2, default=str)
        if feedback:
            content += "\n\n" + feedback
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=SYSTEM_PROMPT,
            output_config={"effort": self.effort},
            # If the model declines for policy reasons, the API retries on a
            # server-chosen fallback model inside the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("The model declined to write this summary; use the template draft instead.")
        text = "".join(block.text for block in response.content if block.type == "text").strip()
        if response.stop_reason == "max_tokens":
            log.warning("Summary hit max_tokens and may be cut off; raise llm.max_tokens.")
        return text


class TemplateSummarizer:
    """Rule-based draft with the same sections, for running without an API key."""

    name = "template"

    def summarize(self, payload: dict, feedback: str | None = None) -> str:
        t, ch = payload["totals_this_period"], payload["totals_change_pct"]

        def delta(k: str) -> str:
            if k not in ch:
                return ""
            c = ch[k]
            return f" ({'+' if c >= 0 else ''}{c:.0%} vs {payload['compared_with']})"

        lines = [
            "## Headline",
            f"Spend was {t['spend']:,.0f}{delta('spend')}, with {t['conversions']:,.0f} conversions"
            f"{delta('conversions')} and {t['pipeline']:,.0f} in new pipeline{delta('pipeline')}. "
            f"{len(payload['flags'])} issue(s) were flagged for review.",
        ]
        notes = payload.get("data_status", {}).get("notes", [])
        if notes:
            lines.append(f"Data notes to read first: {'; '.join(notes)}.")
        lines += ["", "## What changed"]
        if not payload["flags"]:
            lines.append("- Nothing crossed a threshold this period.")
        for f in payload["flags"]:
            lines.append(f"- **{f['campaign_name']}** ({platform_label(f['platform'])}, {f['severity']}): {f['detail']}")
        # Group flags by campaign so each campaign gets one reason and one step.
        grouped: dict[tuple[str, str], list[dict]] = {}
        for f in payload["flags"]:
            grouped.setdefault((f["platform"], f["campaign_name"]), []).append(f)
        lines += ["", "## Likely reasons"]
        reasons = {
            "overspend": "a budget or bid cap change, or automated bidding expanding delivery",
            "underspend": "limited budget delivery, a narrow audience, or disapproved ads",
            "cpa_spike": "rising CPCs from auction competition, or weaker conversion after a landing page change",
            "conversion_rate_drop": "a broken form or tracking tag, landing page changes, or creative fatigue",
            "ctr_drop": "creative fatigue or a shift in placements or audience",
            "pipeline_trend_drop": "lead quality changes, missing UTMs on new opportunities, or a lag in CRM attribution",
        }
        for (_, name), fs in grouped.items():
            rule = _primary_rule(fs)
            lines.append(f"- {name}: worth checking {reasons.get(rule, 'recent changes')}.")
        lines += ["", "## Recommended next steps"]
        steps = {
            "overspend": "Check the change history for budget edits and reset the cap to plan.",
            "underspend": "Review delivery status, audience size and ad approvals.",
            "cpa_spike": "Review auction insights and search terms; tighten bids or negatives.",
            "conversion_rate_drop": "Submit a test conversion and confirm the tag and form fire.",
            "ctr_drop": "Rotate in fresh creative and review placement reports.",
            "pipeline_trend_drop": "Check with sales ops that new opportunities carry UTM attribution.",
        }
        for i, ((_, name), fs) in enumerate(grouped.items(), 1):
            owner = next((f.get("owner") for f in fs if f.get("owner")), "")
            who = f" (owner: {owner})" if owner else ""
            step = steps.get(_primary_rule(fs), "Investigate recent changes.")
            if any(f.get("provisional") for f in fs):
                step += " Conversions here are provisional; recheck in a few days before acting."
            lines.append(f"{i}. {name}{who}: {step}")
        if payload["wins"]:
            lines += ["", "## Wins worth noting"]
            for w in payload["wins"]:
                lines.append(
                    f"- **{w['campaign']}** ({platform_label(w['platform'])}) generated {w['pipeline_window']:,.0f} in pipeline "
                    f"over the last {payload['pipeline_window_weeks']} weeks vs a usual {w['pipeline_window_baseline']:,.0f}."
                )
        lines += [
            "",
            "## Needs your context",
            "- Were there planned budget, bid or creative changes in this period?",
            "- Any tracking, website or form changes that could affect conversions?",
        ]
        return "\n".join(lines)


def _primary_rule(flags: list[dict]) -> str:
    """When a campaign has several flags, explain the most diagnostic one.

    A conversion-rate drop explains a CPA spike, so it wins over CPA.
    """
    rules = [f["rule"] for f in flags]
    for preferred in ("overspend", "underspend", "conversion_rate_drop", "ctr_drop", "cpa_spike", "pipeline_trend_drop"):
        if preferred in rules:
            return preferred
    return rules[0]


def build_summarizer(settings: Settings, no_llm: bool):
    if not no_llm and env("ANTHROPIC_API_KEY"):
        return ClaudeSummarizer(settings)
    if not no_llm:
        log.warning("ANTHROPIC_API_KEY not set, writing a template draft instead of an LLM summary")
    return TemplateSummarizer()
