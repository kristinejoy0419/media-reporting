"""Puts ad platform data and CRM pipeline side by side, by campaign and week."""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from .schema import CRM_METRICS, METRICS


def report_window(today: date, baseline_weeks: int, week_ending: date | None = None) -> tuple[date, date, date]:
    """Return (history_start, report_week_start, report_week_end).

    The report week is the most recent complete Monday-Sunday week before
    `today` (or the week ending on `week_ending` if given).
    """
    if week_ending is None:
        week_ending = today - timedelta(days=today.weekday() + 1)  # last Sunday
    week_start = week_ending - timedelta(days=6)
    history_start = week_start - timedelta(weeks=baseline_weeks)
    return history_start, week_start, week_ending


def combine_daily(ads: pd.DataFrame, crm: pd.DataFrame) -> pd.DataFrame:
    """Join daily ad rows with daily CRM rows on (date, platform, campaign name).

    Campaign names are matched case-insensitively. CRM rows that match no ad
    campaign are kept with zero spend so pipeline never silently disappears.
    """
    ads = ads.copy()
    crm = crm.copy()
    ads["_key"] = ads["campaign_name"].str.strip().str.lower()
    crm["_key"] = crm["campaign_name"].str.strip().str.lower()
    crm = crm.groupby(["date", "platform", "_key"], as_index=False)[CRM_METRICS].sum()
    merged = ads.merge(crm, on=["date", "platform", "_key"], how="outer")
    # Fill names/ids for CRM-only rows from any other row with the same key.
    names = ads.drop_duplicates(["platform", "_key"]).set_index(["platform", "_key"])
    missing = merged["campaign_name"].isna()
    if missing.any():
        idx = list(zip(merged.loc[missing, "platform"], merged.loc[missing, "_key"]))
        merged.loc[missing, "campaign_name"] = [
            names["campaign_name"].get(i, i[1]) for i in idx
        ]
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


def to_weekly(daily: pd.DataFrame) -> pd.DataFrame:
    """Roll daily rows up to Monday-start weeks per campaign."""
    df = daily.copy()
    d = pd.to_datetime(df["date"])
    df["week_start"] = (d - pd.to_timedelta(d.dt.weekday, unit="D")).dt.date
    weekly = df.groupby(["week_start", "platform", "campaign_id", "campaign_name"], as_index=False, dropna=False)[
        METRICS + CRM_METRICS
    ].sum()
    return add_ratios(weekly).sort_values(["week_start", "platform", "campaign_name"]).reset_index(drop=True)
