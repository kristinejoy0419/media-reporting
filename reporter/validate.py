"""Data checks that run before anything is summarized.

A "block" issue means the numbers can't be trusted (a platform returned nothing,
duplicate rows, spend that doesn't add up to the account total, a currency we
can't convert). With `checks.block_on_fail` the run stops there and alerts,
so a bad pull never turns into a report. A "warn" issue goes into the draft's
data status section so the reviewer sees it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd

from .schema import METRICS


@dataclass
class Issue:
    level: str      # block | warn
    source: str
    message: str

    def __str__(self) -> str:
        return f"{self.source}: {self.message}"


class DataCheckFailed(RuntimeError):
    def __init__(self, issues: list[Issue]):
        self.issues = issues
        super().__init__("Data checks failed: " + "; ".join(str(i) for i in issues if i.level == "block"))


def convert_currency(df: pd.DataFrame, source: str, currency: str | None, reporting: dict) -> tuple[pd.DataFrame, list[Issue]]:
    """Convert spend into the reporting currency. A missing rate blocks the run."""
    target = reporting["currency"]
    if not currency or currency == target or df.empty:
        return df, []
    rate = (reporting.get("fx_rates") or {}).get(currency)
    if rate is None:
        return df, [Issue("block", source, f"spend is in {currency} but there is no fx_rates.{currency} to convert to {target}")]
    out = df.copy()
    out["spend"] = out["spend"] * float(rate)
    return out, [Issue("warn", source, f"spend converted from {currency} to {target} at {rate}")]


def check_ads(source: str, df: pd.DataFrame, start: date, end: date, account_total: float | None,
              tolerance: float, fx_rate: float = 1.0) -> list[Issue]:
    """Sanity checks on one platform's daily campaign rows."""
    issues: list[Issue] = []
    if df.empty:
        return [Issue("block", source, "returned no rows at all")]
    dates = pd.to_datetime(df["date"]).dt.date
    current = df[(dates >= start) & (dates <= end)]
    if current.empty:
        issues.append(Issue("block", source, f"returned no rows for {start} to {end} but has earlier data"))
    dupes = int(df.duplicated(["date", "platform", "campaign_id"]).sum())
    if dupes:
        issues.append(Issue("block", source, f"{dupes} duplicate campaign-day rows"))
    negatives = [c for c in METRICS if (df[c] < 0).any()]
    if negatives:
        issues.append(Issue("block", source, f"negative values in {', '.join(negatives)}"))
    if not current.empty and float(current["spend"].sum()) > 0:
        by_day = current.assign(_d=pd.to_datetime(current["date"]).dt.date).groupby("_d")["spend"].sum()
        days = pd.date_range(start, end).date
        # a missing day only counts when the pull covers the whole range (sparse pulls skip empty days)
        covers = start in by_day.index and end in by_day.index
        dark = [d for d in days if (d in by_day.index and float(by_day[d]) == 0.0) or (covers and d not in by_day.index)]
        if dark and len(dark) < len(days):
            shown = ", ".join(d.strftime("%b %d") for d in dark[:4])
            issues.append(Issue(
                "warn", source,
                f"no spend on {shown} while other days in the range had spend; check billing, "
                "approvals or a paused account (a declined card pauses delivery without pausing campaigns)",
            ))
    if (df["clicks"] > df["impressions"]).sum() > 0.05 * len(df):
        issues.append(Issue("warn", source, "clicks exceed impressions on more than 5% of rows"))
    if account_total is not None:
        campaign_sum = float(current["spend"].sum())
        total = float(account_total) * fx_rate
        if total or campaign_sum:
            diff = abs(campaign_sum - total) / max(total, campaign_sum)
            if diff > tolerance:
                issues.append(Issue(
                    "block", source,
                    f"campaign spend {campaign_sum:,.2f} doesn't match the account total {total:,.2f} "
                    f"({diff:.1%} apart, limit {tolerance:.0%})",
                ))
    return issues


def check_crm(name: str, crm_stats: dict, match_stats: dict, max_unmatched: float) -> list[Issue]:
    issues: list[Issue] = []
    plat = crm_stats.get("records", 0) - crm_stats.get("not_ad_platform", 0)
    organic = crm_stats.get("organic_or_untagged", 0)
    if plat and organic / plat > 0.5:
        issues.append(Issue(
            "warn", f"crm:{name}",
            f"{organic} of {plat} ad-platform opportunities had no paid identifier and were counted as organic; "
            "check attribution.paid_identifier matches how your team tags paid links",
        ))
    share = match_stats.get("unmatched_share", 0.0)
    if share > max_unmatched:
        names = ", ".join(match_stats.get("unmatched_campaigns", [])[:5])
        issues.append(Issue(
            "warn", f"crm:{name}",
            f"{share:.0%} of paid pipeline matched no ad campaign (UTM campaign names: {names or 'blank'}); "
            "fix the UTMs or pass the campaign ID in utm_id",
        ))
    return issues


def check_timezones(zones: dict[str, str | None], reporting_tz: str) -> list[Issue]:
    return [
        Issue("warn", src, f"reports days in {tz}, not {reporting_tz}; day-level numbers can shift by a few hours")
        for src, tz in zones.items()
        if tz and tz != reporting_tz
    ]
