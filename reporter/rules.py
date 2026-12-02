"""Rules engine: compares each campaign's report week with its budget and its usual range.

A metric is flagged only when BOTH are true:
  1. it moved by more than the configured percentage vs the baseline, and
  2. the move is bigger than chance would explain for that campaign's volume
     (a z-test on conversion/click counts for rates, or the baseline weeks'
     spread for pipeline).
That double check keeps small, naturally noisy campaigns from crying wolf.
Budget pacing is a straight comparison with the weekly share of monthly budget.
"""
from __future__ import annotations

import calendar
from dataclasses import asdict, dataclass
from datetime import date

import numpy as np
import pandas as pd

from .config import Settings


@dataclass
class Flag:
    platform: str
    campaign_name: str
    rule: str
    severity: str          # high | medium
    metric: str
    current: float
    baseline: float
    change_pct: float      # +0.42 = up 42%
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)


# (rule name, metric, direction, threshold key, volume guard)
PERFORMANCE_RULES = [
    ("cpa_spike", "cpa", "up", "cpa_spike_pct", "conversions"),
    ("conversion_rate_drop", "cvr", "down", "cvr_drop_pct", "clicks"),
    ("ctr_drop", "ctr", "down", "ctr_drop_pct", "clicks"),
    ("pipeline_drop", "pipeline", "down", "pipeline_drop_pct", None),
]

PLATFORM_LABELS = {"google_ads": "Google Ads", "linkedin": "LinkedIn", "meta": "Meta"}


def platform_label(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, platform)


LABELS = {
    "cpa": "CPA",
    "cvr": "conversion rate",
    "ctr": "CTR",
    "pipeline": "pipeline",
    "spend": "spend",
}


def weekly_budget(monthly: float, week_start: date) -> float:
    """Share of the month's budget that falls in this week (handles month boundaries)."""
    total = 0.0
    for i in range(7):
        d = week_start + pd.Timedelta(days=i)
        days_in_month = calendar.monthrange(d.year, d.month)[1]
        total += monthly / days_in_month
    return total


def _severity(change: float, threshold: float) -> str:
    return "high" if abs(change) >= 2 * threshold else "medium"


def evaluate(weekly: pd.DataFrame, report_week_start: date, settings: Settings) -> tuple[pd.DataFrame, list[Flag]]:
    """Return (scorecard, flags).

    scorecard has one row per campaign for the report week, with baseline
    averages and pacing next to the actual values.
    """
    r = settings.rules
    z = float(r.get("z_threshold", 2.0))
    min_weeks = int(r.get("min_baseline_weeks", 3))
    min_conv = float(r.get("min_conversions", 5))
    min_clicks = float(r.get("min_clicks", 100))

    current = weekly[weekly["week_start"] == report_week_start]
    history = weekly[weekly["week_start"] < report_week_start]
    flags: list[Flag] = []
    rows = []

    for _, cur in current.iterrows():
        key = (cur["platform"], cur["campaign_name"])
        hist = history[(history["platform"] == key[0]) & (history["campaign_name"] == key[1])]
        row = cur.to_dict()
        row["baseline_weeks"] = len(hist)

        # --- Budget pacing ---------------------------------------------------
        monthly = settings.budget_for(*key)
        if monthly:
            wb = weekly_budget(monthly, report_week_start)
            pacing = cur["spend"] / wb if wb else np.nan
            row["weekly_budget"] = round(wb, 2)
            row["pacing"] = pacing
            over, under = float(r.get("overspend_pct", 0.10)), float(r.get("underspend_pct", 0.25))
            if pacing > 1 + over:
                flags.append(
                    Flag(*key, "overspend", _severity(pacing - 1, over), "spend", cur["spend"], wb, pacing - 1,
                         f"Spent {pacing:.0%} of its weekly budget ({cur['spend']:,.0f} vs {wb:,.0f}).")
                )
            elif pacing < 1 - under:
                flags.append(
                    Flag(*key, "underspend", _severity(1 - pacing, under), "spend", cur["spend"], wb, pacing - 1,
                         f"Spent only {pacing:.0%} of its weekly budget ({cur['spend']:,.0f} vs {wb:,.0f}).")
                )
        else:
            row["weekly_budget"] = np.nan
            row["pacing"] = np.nan

        # --- Performance vs usual range -------------------------------------
        for rule, metric, direction, tkey, guard in PERFORMANCE_RULES:
            mean = _baseline(hist, metric)
            row[f"{metric}_baseline"] = mean
            if len(hist) < min_weeks or pd.isna(cur[metric]) or pd.isna(mean) or not mean:
                continue
            if guard == "conversions" and hist["conversions"].mean() < min_conv:
                continue
            if guard == "clicks" and (
                hist["clicks"].mean() < min_clicks
                or (metric == "cvr" and hist["conversions"].mean() < min_conv)
            ):
                continue
            change = (cur[metric] - mean) / mean
            threshold = float(r.get(tkey))
            moved = change >= threshold if direction == "up" else change <= -threshold
            if moved and _abnormal(metric, cur, hist, mean, z):
                label = LABELS[metric]
                fmt = _fmt(metric)
                flags.append(
                    Flag(*key, rule, _severity(change, threshold), metric, float(cur[metric]), float(mean), float(change),
                         f"{label} {'rose' if change > 0 else 'fell'} {abs(change):.0%} "
                         f"({fmt(cur[metric])} vs a {len(hist)}-week average of {fmt(mean)}).")
                )
        rows.append(row)

    scorecard = pd.DataFrame(rows)
    order = {"high": 0, "medium": 1}
    flags.sort(key=lambda f: (order[f.severity], -abs(f.change_pct)))
    return scorecard, flags


# Ratio metrics are pooled over the baseline (total spend / total conversions),
# which is steadier than averaging weekly ratios.
RATIOS = {"cpa": ("spend", "conversions"), "cvr": ("conversions", "clicks"), "ctr": ("clicks", "impressions")}


def _baseline(hist: pd.DataFrame, metric: str) -> float:
    if metric in RATIOS:
        num, den = RATIOS[metric]
        d = hist[den].sum()
        return hist[num].sum() / d if d else np.nan
    return hist[metric].mean() if len(hist) else np.nan


def _abnormal(metric: str, cur: pd.Series, hist: pd.DataFrame, mean: float, z: float) -> bool:
    """Is this week outside the campaign's usual range, given how much data it has?

    Rates use a binomial/Poisson test, because a campaign with 20 conversions a
    week swings far more by chance than one with 500. Pipeline, which is lumpy
    deal-sized money, uses the spread of the baseline weeks instead.
    """
    if metric in ("cvr", "ctr"):
        num, den = RATIOS[metric]
        n = cur[den]
        if not n or mean <= 0 or mean >= 1:
            return False
        se = np.sqrt(mean * (1 - mean) / n)
        return abs(cur[metric] - mean) / se > z
    if metric == "cpa":
        # Conversions we'd expect at the usual CPA for this week's spend.
        expected = cur["spend"] / mean
        if expected <= 0:
            return False
        return (expected - cur["conversions"]) / np.sqrt(expected) > z
    std = hist[metric].std(ddof=1)
    if not std or np.isnan(std):
        return True
    return abs(cur[metric] - mean) > z * std


def _fmt(metric: str):
    if metric in ("ctr", "cvr"):
        return lambda v: f"{v:.2%}"
    if metric in ("cpa", "cpc", "cost_per_opp"):
        return lambda v: f"{v:,.2f}"
    return lambda v: f"{v:,.0f}"


def flags_frame(flags: list[Flag]) -> pd.DataFrame:
    cols = list(Flag.__dataclass_fields__)
    return pd.DataFrame([f.to_dict() for f in flags], columns=cols)
