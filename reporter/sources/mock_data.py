"""Deterministic sample data, so the whole pipeline runs without any credentials.

Each campaign has a "normal" profile (daily spend, CPC, CTR, conversion rate).
Values are generated from a seed built from the campaign and the date, so the
same day always gives the same numbers no matter what date range is requested.

To make the demo interesting, a few problems are planted in the most recent
complete week (`anomaly_week_start`):
  * Meta "Prospecting - Lookalike 1%" overspends (budget cap was raised)
  * Google Ads "Search - Non-Brand" CPCs jump, so CPA spikes
  * LinkedIn "Lead Gen Forms - Ebook" conversion rate drops by half
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import pandas as pd

from ..schema import normalize_ads, normalize_crm


@dataclass(frozen=True)
class Profile:
    platform: str
    campaign_id: str
    name: str
    daily_spend: float
    cpc: float
    ctr: float
    cvr: float           # conversions / clicks
    opp_rate: float      # opportunities / conversions
    avg_deal: float      # pipeline per opportunity


CAMPAIGNS: list[Profile] = [
    Profile("google_ads", "1101", "Search - Brand", 145, 2.10, 0.080, 0.110, 0.20, 18000),
    Profile("google_ads", "1102", "Search - Non-Brand", 390, 6.20, 0.035, 0.080, 0.15, 22000),
    Profile("google_ads", "1103", "PMax - Demo Requests", 290, 3.10, 0.015, 0.050, 0.12, 20000),
    Profile("linkedin", "5201", "ABM - Enterprise Tier 1", 340, 9.50, 0.0060, 0.040, 0.30, 45000),
    Profile("linkedin", "5202", "Thought Leadership - Retargeting", 115, 5.40, 0.0090, 0.025, 0.15, 30000),
    Profile("linkedin", "5203", "Lead Gen Forms - Ebook", 260, 6.50, 0.0070, 0.120, 0.08, 25000),
    Profile("meta", "9301", "Prospecting - Lookalike 1%", 240, 1.60, 0.012, 0.030, 0.06, 12000),
    Profile("meta", "9302", "Retargeting - Site Visitors", 95, 1.20, 0.020, 0.045, 0.10, 15000),
    Profile("meta", "9303", "Webinar Promo - Q4", 75, 1.40, 0.015, 0.060, 0.05, 15000),
]

# Weekday multipliers (Mon..Sun): B2B traffic dips on weekends.
WEEKDAY = [1.10, 1.12, 1.10, 1.05, 0.95, 0.80, 0.78]


def _rng(*parts: object) -> np.random.Generator:
    seed = zlib.crc32("|".join(str(p) for p in parts).encode())
    return np.random.default_rng(seed)


def _anomaly(profile: Profile, day: date, anomaly_week_start: date | None) -> dict[str, float]:
    """Multipliers applied to a campaign's profile during the planted bad week."""
    m = {"spend": 1.0, "cpc": 1.0, "ctr": 1.0, "cvr": 1.0, "opp_rate": 1.0}
    if anomaly_week_start is None:
        return m
    if not (anomaly_week_start <= day < anomaly_week_start + timedelta(days=7)):
        return m
    if profile.name == "Prospecting - Lookalike 1%":
        m.update(spend=1.85, cvr=0.80)                 # overspend, weaker traffic
    elif profile.name == "Search - Non-Brand":
        m.update(cpc=1.50, cvr=0.90)                   # competitor bidding up auctions
    elif profile.name == "Lead Gen Forms - Ebook":
        m.update(cvr=0.35)                             # form broken / creative fatigue
    elif profile.name == "ABM - Enterprise Tier 1":
        m.update(opp_rate=1.6)                         # a good-news story too
    return m


def generate(start: date, end: date, anomaly_week_start: date | None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (ads_daily, crm_daily) for every mock campaign in [start, end]."""
    ad_rows, crm_rows = [], []
    day = start
    while day <= end:
        for p in CAMPAIGNS:
            r = _rng(p.platform, p.campaign_id, day.isoformat())
            m = _anomaly(p, day, anomaly_week_start)
            spend = p.daily_spend * WEEKDAY[day.weekday()] * m["spend"] * r.normal(1.0, 0.07)
            cpc = p.cpc * m["cpc"] * r.normal(1.0, 0.05)
            clicks = max(0, int(round(spend / cpc)))
            ctr = max(0.0005, p.ctr * m["ctr"] * r.normal(1.0, 0.06))
            impressions = int(round(clicks / ctr))
            conversions = int(r.poisson(clicks * p.cvr * m["cvr"]))
            ad_rows.append(
                {
                    "date": day,
                    "platform": p.platform,
                    "campaign_id": p.campaign_id,
                    "campaign_name": p.name,
                    "spend": round(spend, 2),
                    "impressions": impressions,
                    "clicks": clicks,
                    "conversions": conversions,
                }
            )
            opps = int(r.binomial(conversions, min(1.0, p.opp_rate * m["opp_rate"]))) if conversions else 0
            pipeline = round(sum(r.lognormal(np.log(p.avg_deal), 0.35) for _ in range(opps)), 2)
            crm_rows.append(
                {
                    "date": day,
                    "platform": p.platform,
                    "campaign_name": p.name,
                    "opportunities": opps,
                    "pipeline": pipeline,
                }
            )
        day += timedelta(days=1)
    return normalize_ads(pd.DataFrame(ad_rows)), normalize_crm(pd.DataFrame(crm_rows))
