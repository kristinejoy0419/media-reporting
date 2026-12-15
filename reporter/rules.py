"""Rules engine: compares each campaign's report period with its budget and its usual range.

A metric is flagged only when BOTH are true:
  1. it moved by more than the configured percentage vs the baseline, and
  2. the move is bigger than chance would explain for that campaign's volume
     (a z-test on conversion/click counts for rates, or the baseline weeks'
     spread for pipeline).
That double check keeps small, naturally noisy campaigns from crying wolf.
Budget pacing is a straight comparison with the period's share of monthly budget.

Two timing caveats are built in:
  * Conversion lag. Platforms that date conversions by click (LinkedIn) keep
    adding conversions to recent days, so their CPA/CVR flags are marked
    provisional (and capped at medium) until the period is
    `conversion_maturity_days` old.
  * Pipeline lag. Pipeline is judged on a trailing multi-week window
    (combine.pipeline_trend), not on the report period alone.
"""
from __future__ import annotations

import calendar
from dataclasses import asdict, dataclass
from datetime import date, timedelta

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
    owner: str = ""
    provisional: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# (rule name, metric, direction, threshold key, volume guard)
PERFORMANCE_RULES = [
    ("cpa_spike", "cpa", "up", "cpa_spike_pct", "conversions"),
    ("conversion_rate_drop", "cvr", "down", "cvr_drop_pct", "clicks"),
    ("ctr_drop", "ctr", "down", "ctr_drop_pct", "clicks"),
]

# Rules whose numbers depend on conversions, so conversion lag can distort them.
CONVERSION_RULES = {"cpa_spike", "conversion_rate_drop"}

PLATFORM_LABELS = {"google_ads": "Google Ads", "linkedin": "LinkedIn", "meta": "Meta", "dv360": "DV360",
                   "reddit": "Reddit"}


def platform_label(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, platform)


LABELS = {
    "cpa": "CPA",
    "cvr": "conversion rate",
    "ctr": "CTR",
    "pipeline": "pipeline",
    "spend": "spend",
}


def period_budget(monthly: float, start: date, end: date) -> float:
    """Share of the monthly budget that falls in [start, end] (handles month boundaries)."""
    total = 0.0
    d = start
    while d <= end:
        total += monthly / calendar.monthrange(d.year, d.month)[1]
        d += timedelta(days=1)
    return total


def weekly_budget(monthly: float, week_start: date) -> float:
    return period_budget(monthly, week_start, week_start + timedelta(days=6))


def _severity(change: float, threshold: float) -> str:
    return "high" if abs(change) >= 2 * threshold else "medium"


def evaluate(
    periods: pd.DataFrame,
    window,
    settings: Settings,
    today: date | None = None,
    conversion_basis: dict[str, str] | None = None,
    trend: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, list[Flag]]:
    """Return (scorecard, flags).

    `periods` comes from combine.to_periods. `window` is a combine.Window, or a
    plain date for a Monday-start week compared with the earlier weeks in `periods`.
    The scorecard has one row per campaign for the report period, with
    baseline averages and pacing next to the actual values.
    """
    from .combine import Window

    if not isinstance(window, Window):
        window = Window(window, window + timedelta(days=6), "baseline")
    if "period_start" not in periods.columns and "week_start" in periods.columns:
        periods = periods.rename(columns={"week_start": "period_start"})
    today = today or date.today()
    conversion_basis = conversion_basis or {}
    r = settings.rules
    z = float(r.get("z_threshold", 2.0))
    min_weeks = int(r.get("min_baseline_weeks", 3)) if window.compare == "baseline" else 1
    min_conv = float(r.get("min_conversions", 5))
    min_clicks = float(r.get("min_clicks", 100))
    maturity = int(settings.raw.get("conversion_maturity_days", 7))
    immature = (today - window.end).days < maturity

    current = periods[periods["period_start"] == window.start]
    history = periods[periods["period_start"] != window.start]
    if window.compare == "baseline":
        history = history[history["period_start"] < window.start]
    flags: list[Flag] = []
    rows = []

    for _, cur in current.iterrows():
        key = (cur["platform"], cur["campaign_name"])
        owner = settings.owner_for(*key)
        hist = history[(history["platform"] == key[0]) & (history["campaign_name"] == key[1])]
        row = cur.to_dict()
        row["baseline_periods"] = len(hist)
        row["owner"] = owner

        # --- Budget pacing ---------------------------------------------------
        monthly = settings.budget_for(*key)
        if monthly:
            wb = period_budget(monthly, window.start, window.end)
            pacing = cur["spend"] / wb if wb else np.nan
            row["period_budget"] = round(wb, 2)
            row["pacing"] = pacing
            over, under = float(r.get("overspend_pct", 0.10)), float(r.get("underspend_pct", 0.25))
            if pacing > 1 + over:
                flags.append(
                    Flag(*key, "overspend", _severity(pacing - 1, over), "spend", float(cur["spend"]), round(wb, 2),
                         float(pacing - 1), f"Spent {pacing:.0%} of its budget for the period ({cur['spend']:,.0f} vs {wb:,.0f}).",
                         owner)
                )
            elif pacing < 1 - under:
                flags.append(
                    Flag(*key, "underspend", _severity(1 - pacing, under), "spend", float(cur["spend"]), round(wb, 2),
                         float(pacing - 1), f"Spent only {pacing:.0%} of its budget for the period ({cur['spend']:,.0f} vs {wb:,.0f}).",
                         owner)
                )
        else:
            row["period_budget"] = np.nan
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
                severity = _severity(change, threshold)
                detail = (f"{label} {'rose' if change > 0 else 'fell'} {abs(change):.0%} "
                          f"({fmt(cur[metric])} vs {fmt(mean)} for {window.compare_label}).")
                provisional = (
                    rule in CONVERSION_RULES and immature and conversion_basis.get(key[0]) == "click_date"
                )
                if provisional:
                    severity = "medium"
                    detail += (f" Provisional: {platform_label(key[0])} counts conversions on the click date, "
                               "so recent days can still fill in.")
                flags.append(
                    Flag(*key, rule, severity, metric, float(cur[metric]), float(mean), float(change), detail,
                         owner, provisional)
                )
        rows.append(row)

    # --- Pipeline on a trailing window ----------------------------------------
    if trend is not None and not trend.empty:
        p = settings.pipeline
        drop, min_opps = float(p["drop_pct"]), float(p["min_opportunities"])
        for _, t in trend.iterrows():
            base = t.get("pipeline_window_baseline")
            if pd.isna(base) or not base or t.get("opps_window_baseline", 0) < min_opps:
                continue
            change = (t["pipeline_window"] - base) / base
            if change <= -drop:
                key = (t["platform"], t["campaign_name"])
                flags.append(
                    Flag(*key, "pipeline_trend_drop", _severity(change, drop), "pipeline", float(t["pipeline_window"]),
                         float(base), float(change),
                         f"Pipeline over the last {int(p['window_weeks'])} weeks fell {abs(change):.0%} "
                         f"({t['pipeline_window']:,.0f} vs a usual {int(p['window_weeks'])}-week "
                         f"{base:,.0f}).", settings.owner_for(*key))
                )

    scorecard = pd.DataFrame(rows)
    if trend is not None and not scorecard.empty and not trend.empty:
        scorecard = scorecard.merge(
            trend[["platform", "campaign_name", "pipeline_window", "pipeline_window_baseline"]],
            on=["platform", "campaign_name"], how="left",
        )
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
