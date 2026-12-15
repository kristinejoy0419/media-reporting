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
    Profile("dv360", "7401", "Programmatic - ABM Display", 180, 4.80, 0.0012, 0.030, 0.10, 30000),
    Profile("dv360", "7402", "CTV - Brand Awareness", 210, 9.00, 0.0006, 0.010, 0.05, 20000),
    Profile("reddit", "8501", "Reddit - r/sysadmin Conversation", 90, 1.10, 0.0045, 0.030, 0.06, 18000),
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


# Sample ads for the UTM audit, with the tagging mistakes teams actually make
# planted in a few of them. Columns follow utm_audit.AD_COLUMNS.
_SITE = "https://www.yourco.com"
_GOOD_SUFFIX = "utm_source=google&utm_medium=cpc&utm_campaign={campaign}&utm_id={{campaignid}}"
SAMPLE_AD_URLS: list[dict] = [
    # Google Ads: a campaign-level suffix tags every ad in a campaign.
    *[{"platform": "google_ads", "campaign_id": "1101", "campaign_name": "Search - Brand", "group_name": "Brand core",
       "ad_id": f"g11{i}", "ad_name": f"RSA brand {i}", "status": "ENABLED", "url": f"{_SITE}/",
       "suffix": _GOOD_SUFFIX.format(campaign="mkt_dd_all_amer_us_en_pu_sem-gg_acq_br-pr_2026-12_brand_x_x"), "suffix_level": "campaign"} for i in range(1, 5)],
    *[{"platform": "google_ads", "campaign_id": "1102", "campaign_name": "Search - Non-Brand", "group_name": g,
       "ad_id": f"g12{i}", "ad_name": f"RSA {g.lower()} {i}", "status": "ENABLED", "url": f"{_SITE}/platform/",
       "suffix": _GOOD_SUFFIX.format(campaign="mkt_dd_all_amer_us_en_pu_sem-gg_acq_nb-pr_2026-12_reporting-software_x_x"), "suffix_level": "campaign"}
      for i, g in enumerate(["Reporting software", "Reporting software", "Dashboards"], 1)],
    # An ad-level suffix someone typed by hand overrides the campaign one.
    {"platform": "google_ads", "campaign_id": "1102", "campaign_name": "Search - Non-Brand", "group_name": "Competitors",
     "ad_id": "g124", "ad_name": "RSA competitor 1", "status": "ENABLED", "url": f"{_SITE}/compare/",
     "suffix": "utm_source=Google&utm_medium=CPC&utm_campaign=Search - Non-Brand", "suffix_level": "ad"},
    # Performance Max: no suffix at all.
    *[{"platform": "google_ads", "campaign_id": "1103", "campaign_name": "PMax - Demo Requests", "group_name": g,
       "ad_id": f"ag-13{i}", "ad_name": f"Asset group: {g}", "status": "ENABLED", "url": f"{_SITE}/demo/",
       "suffix": "", "suffix_level": ""} for i, g in enumerate(["Mid-market", "Enterprise"], 1)],

    # LinkedIn: tags live in each post's link.
    *[{"platform": "linkedin", "campaign_id": "5201", "campaign_name": "ABM - Enterprise Tier 1", "group_name": "",
       "ad_id": f"l21{i}", "ad_name": f"Enterprise case study {i}", "status": "ACTIVE",
       "url": f"{_SITE}/customers/enterprise/?utm_source=linkedin&utm_medium=paid_social&utm_campaign=mkt_abm_all_amer_us_en_co_soc-li_acq_tal-1f_2026-12_enterprise-tier-1_x_x&utm_content=case_study_{i}",
       "suffix": "", "suffix_level": ""} for i in range(1, 4)],
    # A parameter that isn't in the taxonomy: a person decides whether it stays.
    {"platform": "linkedin", "campaign_id": "5201", "campaign_name": "ABM - Enterprise Tier 1", "group_name": "",
     "ad_id": "l214", "ad_name": "Enterprise ROI calculator", "status": "ACTIVE",
     "url": f"{_SITE}/roi/?utm_source=linkedin&utm_medium=paid_social&utm_campaign=mkt_abm_all_amer_us_en_co_soc-li_acq_tal-1f_2026-12_enterprise-tier-1_x_x&utm_campaign_id=5201",
     "suffix": "", "suffix_level": ""},
    # Tagged like an organic post, so its pipeline would be counted as organic.
    *[{"platform": "linkedin", "campaign_id": "5202", "campaign_name": "Thought Leadership - Retargeting", "group_name": "",
       "ad_id": f"l22{i}", "ad_name": f"Founder post {i}", "status": "ACTIVE",
       "url": f"{_SITE}/blog/state-of-b2b-paid-media/?utm_source=linkedin&utm_medium=social&utm_campaign=mkt_abm_all_amer_us_en_aw_soc-li_acq_rt_2026-12_thought-leadership_x_x",
       "suffix": "", "suffix_level": ""} for i in range(1, 3)],
    # A misspelled parameter, so utm_campaign never arrives.
    {"platform": "linkedin", "campaign_id": "5203", "campaign_name": "Lead Gen Forms - Ebook", "group_name": "",
     "ad_id": "l231", "ad_name": "Ebook single image", "status": "ACTIVE",
     "url": f"{_SITE}/ebook/paid-media-benchmarks/?utm_source=linkedin&utm_medium=paid_social&utm_campain=ebook_q4",
     "suffix": "", "suffix_level": ""},
    {"platform": "linkedin", "campaign_id": "5203", "campaign_name": "Lead Gen Forms - Ebook", "group_name": "",
     "ad_id": "l232", "ad_name": "Ebook carousel", "status": "PAUSED",
     "url": f"{_SITE}/ebook/paid-media-benchmarks/?utm_source=linkedin&utm_medium=paid_social&utm_campaign=mkt_dd_all_amer_us_en_co_soc-li_acq_pr_2026-12_ebook_x_x",
     "suffix": "", "suffix_level": ""},

    # Meta: the link is clean, the ad's URL parameters carry the tags.
    *[{"platform": "meta", "campaign_id": "9301", "campaign_name": "Prospecting - Lookalike 1%", "group_name": "LAL 1% US",
       "ad_id": f"m31{i}", "ad_name": f"Video {i}", "status": "ACTIVE", "url": f"{_SITE}/demo/",
       "suffix": "utm_source=fb&utm_medium=paidsocial&utm_campaign={{campaign.name}}", "suffix_level": "ad URL parameters"}
      for i in range(1, 4)],
    # Tags both in the link and in URL parameters, and on http.
    *[{"platform": "meta", "campaign_id": "9302", "campaign_name": "Retargeting - Site Visitors", "group_name": "Visitors 30d",
       "ad_id": f"m32{i}", "ad_name": f"Testimonial {i}", "status": "ACTIVE",
       "url": "http://yourco.com/pricing?utm_source=facebook",
       "suffix": "utm_source=facebook&utm_medium=paid_social&utm_campaign=mkt_dd_all_amer_us_en_pu_soc-fb_acq_w-rt_2026-12_site-visitors_x_x",
       "suffix_level": "ad URL parameters"} for i in range(1, 3)],
    # Copied from a Google ad: the wrong utm_source and medium for Meta.
    {"platform": "meta", "campaign_id": "9303", "campaign_name": "Webinar Promo - Q4", "group_name": "Webinar registrants LAL",
     "ad_id": "m331", "ad_name": "Webinar speaker card", "status": "ACTIVE",
     "url": f"{_SITE}/webinars/q4-planning/?utm_source=google&utm_medium=cpc&utm_campaign=mkt_dd_all_amer_us_en_co_soc-fb_acq_pr_2026-12_webinar-q4_x_x",
     "suffix": "", "suffix_level": ""},
    {"platform": "meta", "campaign_id": "9303", "campaign_name": "Webinar Promo - Q4", "group_name": "Webinar registrants LAL",
     "ad_id": "m332", "ad_name": "Webinar countdown", "status": "ACTIVE",
     "url": f"{_SITE}/webinars/q4-planning/?utm_source=facebook&utm_medium=paid_social&utm_campaign=mkt_dd_all_amer_us_en_co_soc-fb_acq_pr_2026-12_webinar-q4_x_x",
     "suffix": "", "suffix_level": ""},

    # DV360: tags live on each creative's click-through URL.
    *[{"platform": "dv360", "campaign_id": "7401", "campaign_name": "Programmatic - ABM Display", "group_name": "Tier 1 accounts",
       "ad_id": f"d71{i}", "ad_name": f"ABM display 300x250 v{i}", "status": "ACTIVE",
       "url": f"{_SITE}/platform/?utm_source=dv360&utm_medium=display&utm_campaign=mkt_abm_all_amer_us_en_aw_dsp-dv_acq_tal_2026-12_abm-display_x_x",
       "suffix": "", "suffix_level": ""} for i in (1, 3)],
    {"platform": "dv360", "campaign_id": "7401", "campaign_name": "Programmatic - ABM Display", "group_name": "Tier 1 accounts",
     "ad_id": "d712", "ad_name": "ABM display 728x90", "status": "ACTIVE",
     "url": f"{_SITE}/platform/?utm_source=DV360&utm_medium=programmatic&utm_campaign=mkt_abm_all_amer_us_en_aw_dsp-dv_acq_tal_2026-12_abm-display_x_x",
     "suffix": "", "suffix_level": ""},
    # Points at last year's event page, which now 404s.
    {"platform": "dv360", "campaign_id": "7402", "campaign_name": "CTV - Brand Awareness", "group_name": "CTV 30s",
     "ad_id": "d721", "ad_name": "CTV 30s brand film", "status": "ACTIVE",
     "url": f"{_SITE}/events/old-summit/?utm_source=dv360&utm_medium=video&utm_campaign=mkt_dd_all_amer_us_en_aw_vid-dv_acq_pr_2026-12_ctv-brand_x_x",
     "suffix": "", "suffix_level": ""},
    # Reddit: a vanity landing page whose redirect strips the query string.
    {"platform": "reddit", "campaign_id": "8501", "campaign_name": "Reddit - r/sysadmin Conversation", "group_name": "r/sysadmin",
     "ad_id": "r811", "ad_name": "Promoted post: how we cut reporting to minutes", "status": "ACTIVE",
     "url": f"{_SITE}/lp/reddit-sysadmin/?utm_source=reddit&utm_medium=paid_social&utm_campaign=mkt_dd_all_amer_us_en_co_soc-rd_acq_pr_2026-12_sysadmin_x_x",
     "suffix": "", "suffix_level": ""},
]
