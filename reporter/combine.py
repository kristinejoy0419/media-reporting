"""Puts ad platform data and CRM pipeline side by side, by campaign and period."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

from .schema import CRM_METRICS, METRICS

COMPARE_LABELS = {
    "baseline": "average of the previous {n} periods",
    "previous": "the previous period",
    "last_year": "the same period last year",
    "previous_month": "the previous month ({range})",
    "previous_quarter": "the previous quarter ({range})",
    "custom": "{range}",
}


def _fmt_range(s: date, e: date) -> str:
    if s.year == e.year:
        return f"{s:%b} {s.day} to {e:%b} {e.day}, {e.year}"
    return f"{s:%b} {s.day}, {s.year} to {e:%b} {e.day}, {e.year}"


def _month_start(d: date, months_back: int = 0) -> date:
    m = d.year * 12 + d.month - 1 - months_back
    return date(m // 12, m % 12 + 1, 1)


def previous_month(start: date) -> tuple[date, date]:
    """The full calendar month before the one the report starts in."""
    first = _month_start(start, 1)
    return first, _month_start(start) - timedelta(days=1)


def previous_quarter(start: date, fy_start_month: int = 1) -> tuple[date, date]:
    """The full fiscal quarter before the one the report starts in."""
    offset = (start.month - fy_start_month) % 3  # months since this quarter began
    q_start = _month_start(start, offset)
    return _month_start(q_start, 3), q_start - timedelta(days=1)


@dataclass
class Window:
    """The period being reported on and the periods it is compared with.

    "baseline" compares with the average of the previous `n` periods of the
    same length, "previous" with the one just before, and "last_year" with the
    same dates 52 weeks earlier (same weekdays). "previous_month" and
    "previous_quarter" compare with the last full calendar month or fiscal
    quarter before the report starts, and "custom" with any date range. The
    rules compare rates (CPL, conversion rate, CTR), so a comparison period of a
    different length is still a fair comparison.
    """

    start: date
    end: date
    compare: str = "baseline"
    baselines: list[tuple[date, date]] = field(default_factory=list)

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def is_week(self) -> bool:
        return self.days == 7 and self.start.weekday() == 0

    @property
    def label(self) -> str:
        if self.start.year == self.end.year:
            return f"{self.start:%b} {self.start.day} to {self.end:%b} {self.end.day}, {self.end.year}"
        return f"{self.start:%b} {self.start.day}, {self.start.year} to {self.end:%b} {self.end.day}, {self.end.year}"

    @property
    def compare_label(self) -> str:
        rng = _fmt_range(*self.baselines[0]) if self.baselines else ""
        label = COMPARE_LABELS[self.compare].format(n=len(self.baselines), range=rng)
        return label.replace("period", "week") if self.is_week else label

    def fetch_ranges(self, pipeline_weeks: int = 0) -> list[tuple[date, date]]:
        """Date ranges to pull, merged so each API is called as few times as possible."""
        ranges = [(self.start, self.end), *self.baselines]
        if pipeline_weeks:
            ranges.append((self.end - timedelta(weeks=pipeline_weeks) + timedelta(days=1), self.end))
        ranges.sort()
        merged: list[list[date]] = []
        for s, e in ranges:
            if merged and s <= merged[-1][1] + timedelta(days=1):
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return [(s, e) for s, e in merged]


def report_window(
    today: date,
    baseline_periods: int,
    week_ending: date | None = None,
    start: date | None = None,
    end: date | None = None,
    compare: str = "baseline",
    compare_start: date | None = None,
    compare_end: date | None = None,
    fy_start_month: int = 1,
) -> Window:
    """Build the report window.

    Default: the most recent complete Monday-Sunday week before `today` (or the
    week ending on `week_ending`). `start`/`end` report on any date range.
    """
    if compare not in COMPARE_LABELS:
        raise ValueError(f"compare must be one of {sorted(COMPARE_LABELS)}")
    if start is None or end is None:
        if week_ending is None:
            week_ending = today - timedelta(days=today.weekday() + 1)  # last Sunday
        end = week_ending
        start = end - timedelta(days=6)
    if end < start:
        raise ValueError("end date is before start date")
    length = timedelta(days=(end - start).days + 1)
    if compare == "custom":
        if compare_start is None or compare_end is None:
            raise ValueError("compare custom needs a comparison start and end date")
        if compare_end < compare_start:
            raise ValueError("comparison end date is before its start date")
        if compare_end >= start:
            raise ValueError("the comparison range must end before the report period starts")
        return Window(start, end, compare, [(compare_start, compare_end)])
    if compare == "previous_month":
        return Window(start, end, compare, [previous_month(start)])
    if compare == "previous_quarter":
        return Window(start, end, compare, [previous_quarter(start, fy_start_month)])
    if compare == "last_year":
        baselines = [(start - timedelta(weeks=52), end - timedelta(weeks=52))]
    else:
        n = 1 if compare == "previous" else baseline_periods
        baselines = [(start - i * length, end - i * length) for i in range(1, n + 1)]
    return Window(start, end, compare, baselines)


def combine_daily(ads: pd.DataFrame, crm: pd.DataFrame, stats: dict | None = None) -> pd.DataFrame:
    """Join daily ad rows with daily CRM rows on (date, platform, campaign).

    A CRM row is matched by campaign ID first (utm_id carrying the platform's
    campaign ID survives renames), then by campaign name, case-insensitively.
    CRM rows that match no ad campaign are kept with zero spend so pipeline
    never silently disappears; `stats` gets how much pipeline that was.
    """
    ads = ads.copy()
    crm = crm.copy()
    if "campaign_id" not in crm.columns:
        crm["campaign_id"] = ""
    ads["_key"] = ads["campaign_name"].astype(str).str.strip().str.lower()
    crm["_key"] = crm["campaign_name"].astype(str).str.strip().str.lower()

    # ID match: map (platform, campaign_id) -> the ad campaign's name key.
    id_to_key = {
        (p, str(i)): k for p, i, k in ads[["platform", "campaign_id", "_key"]].drop_duplicates().itertuples(index=False)
    }
    by_id = [id_to_key.get((p, str(i))) if i else None for p, i in zip(crm["platform"], crm["campaign_id"])]
    crm["_key"] = [k if k else fallback for k, fallback in zip(by_id, crm["_key"])]

    ad_keys = set(zip(ads["platform"], ads["_key"]))
    matched = pd.Series([(p, k) in ad_keys for p, k in zip(crm["platform"], crm["_key"])], index=crm.index, dtype=bool)
    if stats is not None:
        total = float(crm["pipeline"].sum())
        unmatched = crm.loc[~matched]
        stats.update(
            {
                "pipeline_total": total,
                "pipeline_unmatched": float(unmatched["pipeline"].sum()),
                "unmatched_share": float(unmatched["pipeline"].sum() / total) if total else 0.0,
                "unmatched_campaigns": sorted(set(unmatched["campaign_name"].astype(str)) - {""})[:10],
                "matched_by_id": int(sum(1 for k in by_id if k)),
            }
        )

    crm = crm.groupby(["date", "platform", "_key"], as_index=False)[CRM_METRICS].sum()
    merged = ads.merge(crm, on=["date", "platform", "_key"], how="outer")
    # Fill names/ids for CRM-only rows from any other row with the same key.
    names = ads.drop_duplicates(["platform", "_key"]).set_index(["platform", "_key"])
    missing = merged["campaign_name"].isna()
    if missing.any():
        idx = list(zip(merged.loc[missing, "platform"], merged.loc[missing, "_key"]))
        merged.loc[missing, "campaign_name"] = [names["campaign_name"].get(i, i[1]) for i in idx]
        merged.loc[missing, "campaign_id"] = [names["campaign_id"].get(i, "") for i in idx]
    for col in METRICS + CRM_METRICS:
        merged[col] = merged[col].fillna(0.0)
    return merged.drop(columns="_key").sort_values(["date", "platform", "campaign_name"]).reset_index(drop=True)


def add_ratios(df: pd.DataFrame) -> pd.DataFrame:
    """Derived efficiency metrics. Division by zero becomes NaN, not inf."""
    df = df.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        df["ctr"] = df["clicks"] / df["impressions"].replace(0, np.nan)
        df["cpc"] = df["spend"] / df["clicks"].replace(0, np.nan)
        df["cvr"] = df["conversions"] / df["clicks"].replace(0, np.nan)
        df["cpa"] = df["spend"] / df["conversions"].replace(0, np.nan)
        df["cost_per_opp"] = df["spend"] / df["opportunities"].replace(0, np.nan)
        df["pipeline_roas"] = df["pipeline"] / df["spend"].replace(0, np.nan)
    return df


def to_periods(daily: pd.DataFrame, window: Window) -> pd.DataFrame:
    """Roll daily rows up to the report period and each comparison period.

    Each row gets `period_start` (the first day of its period); days outside
    every period are dropped.
    """
    df = daily.copy()
    dates = pd.to_datetime(df["date"]).dt.date
    df["period_start"] = None
    for s, e in [(window.start, window.end), *window.baselines]:
        df.loc[(dates >= s) & (dates <= e), "period_start"] = s
    df = df.dropna(subset=["period_start"])
    periods = df.groupby(["period_start", "platform", "campaign_id", "campaign_name"], as_index=False, dropna=False)[
        METRICS + CRM_METRICS
    ].sum()
    return add_ratios(periods).sort_values(["period_start", "platform", "campaign_name"]).reset_index(drop=True)


def to_weekly(daily: pd.DataFrame) -> pd.DataFrame:
    """Roll daily rows up to Monday-start weeks per campaign (used for trend history)."""
    df = daily.copy()
    d = pd.to_datetime(df["date"])
    df["week_start"] = (d - pd.to_timedelta(d.dt.weekday, unit="D")).dt.date
    weekly = df.groupby(["week_start", "platform", "campaign_id", "campaign_name"], as_index=False, dropna=False)[
        METRICS + CRM_METRICS
    ].sum()
    return add_ratios(weekly).sort_values(["week_start", "platform", "campaign_name"]).reset_index(drop=True)


def pipeline_trend(daily: pd.DataFrame, end: date, window_weeks: int, baseline_windows: int) -> pd.DataFrame:
    """Trailing pipeline per campaign: the last `window_weeks` weeks vs the windows before.

    Pipeline lands weeks after the click, so a single week of it is mostly
    noise; a trailing window smooths that out.
    """
    if daily.empty:
        return pd.DataFrame(columns=["platform", "campaign_name", "pipeline_window", "opps_window",
                                     "pipeline_window_baseline", "opps_window_baseline", "baseline_windows"])
    length = timedelta(weeks=window_weeks)
    dates = pd.to_datetime(daily["date"]).dt.date
    frames = []
    for i in range(baseline_windows + 1):
        w_end = end - i * length
        w_start = w_end - length + timedelta(days=1)
        part = daily[(dates >= w_start) & (dates <= w_end)]
        g = part.groupby(["platform", "campaign_name"], as_index=False)[["pipeline", "opportunities"]].sum()
        g["w"] = i
        frames.append(g)
    allw = pd.concat(frames, ignore_index=True)
    cur = allw[allw["w"] == 0].rename(columns={"pipeline": "pipeline_window", "opportunities": "opps_window"})
    base = allw[allw["w"] > 0]
    # Average over the windows we actually have data for (a new campaign has fewer).
    n = base.groupby(["platform", "campaign_name"])["w"].nunique().rename("baseline_windows")
    base = base.groupby(["platform", "campaign_name"])[["pipeline", "opportunities"]].sum()
    base = base.join(n)
    base["pipeline_window_baseline"] = base["pipeline"] / base["baseline_windows"]
    base["opps_window_baseline"] = base["opportunities"] / base["baseline_windows"]
    out = cur.drop(columns="w").merge(
        base[["pipeline_window_baseline", "opps_window_baseline", "baseline_windows"]].reset_index(),
        on=["platform", "campaign_name"], how="outer",
    )
    return out.fillna({"pipeline_window": 0.0, "opps_window": 0.0, "baseline_windows": 0})
