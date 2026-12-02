"""Turns flagged results into a plain-English draft.

Two summarizers share one interface:
  ClaudeSummarizer    calls the Claude API (Anthropic Python SDK)
  TemplateSummarizer  no API call; deterministic text, used when no API key
                      is set so the pipeline still runs end to end

The LLM only ever sees numbers the pipeline already computed. It is asked to
explain and recommend, not to calculate, and the draft is always reviewed by a
person before it goes anywhere.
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
bullets. Use only the numbers provided; never invent or recompute figures. When you \
give a likely reason, present it as a hypothesis to check (for example "likely", \
"worth checking whether"), because you cannot see the ad accounts themselves.

Use exactly these Markdown sections:
## Headline
Two or three sentences: total spend, conversions and pipeline vs the usual week, and \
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
    scorecard: pd.DataFrame, flags: list[Flag], week_start: date, history_weekly: pd.DataFrame
) -> dict:
    """Compact JSON the LLM reads: totals, platform rollup, flags, and notable wins."""
    week_end = week_start + timedelta(days=6)
    metrics = ["spend", "impressions", "clicks", "conversions", "opportunities", "pipeline"]

    def totals(df: pd.DataFrame) -> dict:
        t = df[metrics].sum()
        return {k: round(float(v), 2) for k, v in t.items()}

    hist = history_weekly[history_weekly["week_start"] < week_start]
    n_weeks = max(hist["week_start"].nunique(), 1)
    baseline_totals = {k: round(v / n_weeks, 2) for k, v in totals(hist).items()}

    by_platform = []
    for platform, grp in scorecard.groupby("platform"):
        ph = hist[hist["platform"] == platform]
        by_platform.append(
            {
                "platform": platform,
                "this_week": totals(grp),
                "weekly_average": {k: round(v / n_weeks, 2) for k, v in totals(ph).items()},
            }
        )

    # Wins: pipeline well above normal on real deal volume, for campaigns with no flags.
    flagged = {(f.platform, f.campaign_name) for f in flags}
    wins = []
    for _, row in scorecard.iterrows():
        base = row.get("pipeline_baseline")
        if (row["platform"], row["campaign_name"]) in flagged:
            continue
        if base and not pd.isna(base) and row["pipeline"] > 1.5 * base and row["opportunities"] >= 4:
            wins.append(
                {
                    "platform": row["platform"],
                    "campaign": row["campaign_name"],
                    "pipeline": round(float(row["pipeline"]), 0),
                    "pipeline_weekly_average": round(float(base), 0),
                }
            )

    return {
        "report_week": f"{week_start.isoformat()} to {week_end.isoformat()}",
        "baseline": f"average of the previous {n_weeks} weeks",
        "totals_this_week": totals(scorecard),
        "totals_weekly_average": baseline_totals,
        "by_platform": by_platform,
        "flags": [f.to_dict() for f in flags],
        "wins": wins,
    }


class ClaudeSummarizer:
    name = "claude"

    def __init__(self, settings: Settings):
        import anthropic

        self.client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
        self.model = settings.llm.get("model", "claude-opus-5-5")
        self.effort = settings.llm.get("effort", "medium")
        self.max_tokens = int(settings.llm.get("max_tokens", 16000))

    def summarize(self, payload: dict) -> str:
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=SYSTEM_PROMPT,
            output_config={"effort": self.effort},
            # If the model declines for policy reasons, the API retries on a
            # server-chosen fallback model inside the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[
                {
                    "role": "user",
                    "content": "Here is this week's data as JSON. Write the weekly note.\n\n"
                    + json.dumps(payload, indent=2, default=str),
                }
            ],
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

    def summarize(self, payload: dict) -> str:
        t, b = payload["totals_this_week"], payload["totals_weekly_average"]

        def delta(k: str) -> str:
            if not b.get(k):
                return ""
            c = (t[k] - b[k]) / b[k]
            return f" ({'+' if c >= 0 else ''}{c:.0%} vs average)"

        lines = [
            "## Headline",
            f"Spend was {t['spend']:,.0f}{delta('spend')}, with {t['conversions']:,.0f} conversions"
            f"{delta('conversions')} and {t['pipeline']:,.0f} in new pipeline{delta('pipeline')}. "
            f"{len(payload['flags'])} issue(s) were flagged for review.",
            "",
            "## What changed",
        ]
        if not payload["flags"]:
            lines.append("- Nothing crossed a threshold this week.")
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
            "pipeline_drop": "lead quality changes or a lag in CRM attribution",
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
            "pipeline_drop": "Check with sales ops that new opportunities carry UTM attribution.",
        }
        for i, ((_, name), fs) in enumerate(grouped.items(), 1):
            lines.append(f"{i}. {name}: {steps.get(_primary_rule(fs), 'Investigate recent changes.')}")
        if payload["wins"]:
            lines += ["", "## Wins worth noting"]
            for w in payload["wins"]:
                lines.append(
                    f"- **{w['campaign']}** ({platform_label(w['platform'])}) generated {w['pipeline']:,.0f} in pipeline "
                    f"vs a weekly average of {w['pipeline_weekly_average']:,.0f}."
                )
        lines += [
            "",
            "## Needs your context",
            "- Were there planned budget, bid or creative changes this week?",
            "- Any tracking, website or form changes that could affect conversions?",
        ]
        return "\n".join(lines)


def _primary_rule(flags: list[dict]) -> str:
    """When a campaign has several flags, explain the most diagnostic one.

    A conversion-rate drop explains a CPA spike, so it wins over CPA.
    """
    rules = [f["rule"] for f in flags]
    for preferred in ("overspend", "underspend", "conversion_rate_drop", "ctr_drop", "cpa_spike", "pipeline_drop"):
        if preferred in rules:
            return preferred
    return rules[0]


def build_summarizer(settings: Settings, no_llm: bool):
    if not no_llm and env("ANTHROPIC_API_KEY"):
        return ClaudeSummarizer(settings)
    if not no_llm:
        log.warning("ANTHROPIC_API_KEY not set, writing a template draft instead of an LLM summary")
    return TemplateSummarizer()
