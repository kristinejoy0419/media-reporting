"""Builds the configured connectors, choosing live or sample-data mode per source.

Without credentials a source falls back to sample data, which keeps demos and
CI working. Scheduled runs set `require_live` (--require-live), and then a
missing credential is an error instead: a real report never quietly contains
sample numbers.
"""
from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from ..config import Settings, has_env
from .base import AdSource, CrmSource
from .mock_data import generate

log = logging.getLogger(__name__)


class MissingCredentials(RuntimeError):
    """A source has no credentials and the run requires live data."""


class MockAdSource(AdSource):
    mode = "mock"

    def __init__(self, platform: str, anomaly_week_start: date | None, currency: str = "USD", tz: str = "UTC"):
        self.platform = platform
        self.anomaly_week_start = anomaly_week_start
        self.currency, self.timezone = currency, tz
        # Mirror the real platforms: LinkedIn only reports conversions by click date.
        self.conversion_basis = "click_date" if platform in ("linkedin", "reddit") else "conversion_date"

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        ads, _ = generate(start, end, self.anomaly_week_start)
        return ads[ads["platform"] == self.platform].reset_index(drop=True)

    def fetch_ad_urls(self) -> list[dict]:
        from .mock_data import SAMPLE_AD_URLS

        return [dict(r) for r in SAMPLE_AD_URLS if r["platform"] == self.platform]

    def tracking_checks(self) -> list[dict]:
        sample = {"google_ads": ("Auto-tagging", True, "On: every click carries a gclid"),
                  "meta": ("Meta Pixel", True, "Last fired 1 hour ago")}
        if self.platform not in sample:
            return []
        check, ok, detail = sample[self.platform]
        return [{"platform": self.platform, "check": check, "ok": ok, "detail": detail}]


class MockCrmSource(CrmSource):
    name = "mock"
    mode = "mock"

    def __init__(self, anomaly_week_start: date | None, name: str = "mock"):
        self.anomaly_week_start = anomaly_week_start
        self.name = name  # the CRM this sample data is standing in for
        self.stats: dict = {}

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        _, crm = generate(start, end, self.anomaly_week_start)
        self.stats = {"records": int(crm["opportunities"].sum()), "not_ad_platform": 0, "organic_or_untagged": 0,
                      "filtered_out": 0, "paid_records": int(crm["opportunities"].sum()),
                      "paid_pipeline": float(crm["pipeline"].sum())}
        return crm


def _missing(what: str, settings: Settings, force_mock: bool) -> None:
    if settings.require_live and not force_mock:
        raise MissingCredentials(f"{what}: no credentials found and this run requires live data")
    log.warning("%s: no credentials found, using sample data", what)


def build_ad_sources(settings: Settings, force_mock: bool, anomaly_week_start: date | None) -> list[AdSource]:
    sources: list[AdSource] = []
    wanted = _platforms_from_filter(settings)
    for platform, enabled in settings.sources.items():
        if not enabled or (wanted and platform not in wanted):
            continue
        sources.append(_build_ad_source(platform, settings, force_mock, anomaly_week_start))
    return sources


def _platforms_from_filter(settings: Settings) -> set[str]:
    """A utm_source filter (e.g. only linkedin) also limits which ad platforms are pulled."""
    values = settings.filters.get("utm_source") or []
    source_map = {str(k).lower(): v for k, v in settings.attribution.get("utm_source_to_platform", {}).items()}
    return {source_map.get(v.lower(), v.lower()) for v in values}


def _build_ad_source(platform: str, settings: Settings, force_mock: bool, anomaly: date | None) -> AdSource:
    conversions_by = settings.raw.get("conversions_by", "conversion_date")
    if not force_mock:
        if platform == "google_ads":
            from . import google_ads

            if has_env(*google_ads.REQUIRED_ENV):
                return google_ads.GoogleAdsSource(conversions_by)
        elif platform == "linkedin":
            from . import linkedin

            if linkedin.is_configured():
                return linkedin.LinkedInSource()
        elif platform == "meta":
            from . import meta

            if has_env(*meta.REQUIRED_ENV):
                return meta.MetaSource(
                    settings.raw.get("meta_conversion_action_types", ["lead"]), conversions_by=conversions_by
                )
        elif platform == "dv360":
            from . import dv360

            if dv360.is_configured():
                return dv360.DV360Source()
        elif platform == "reddit":
            from . import reddit

            if reddit.is_configured():
                return reddit.RedditSource(timezone=settings.reporting["timezone"])
        else:
            raise ValueError(f"Unknown ad platform: {platform}")
        _missing(platform, settings, force_mock)
    rep = settings.reporting
    return MockAdSource(platform, anomaly, rep["currency"], rep["timezone"])


def build_crm_source(settings: Settings, force_mock: bool, anomaly_week_start: date | None) -> CrmSource:
    from . import crm

    kind = settings.crm
    if kind not in ("hubspot", "salesforce", "csv", "mock"):
        raise ValueError(f"Unknown crm '{kind}'. Use hubspot, salesforce, csv or mock.")
    attribution = crm.Attribution.from_settings(settings)
    fields = settings.raw.get("crm_fields", {})
    if not force_mock:
        if kind == "hubspot" and crm.HubSpotSource.is_configured():
            return crm.HubSpotSource(fields["hubspot"], attribution)
        if kind == "salesforce" and crm.SalesforceSource.is_configured():
            return crm.SalesforceSource(fields["salesforce"], attribution)
        if kind == "csv" and crm.CsvCrmSource.is_configured():
            return crm.CsvCrmSource(attribution, fields=fields.get("csv"))
        if kind == "mock":
            if settings.require_live:
                raise MissingCredentials("crm: mock CRM selected but this run requires live data")
        else:
            _missing(f"crm {kind}", settings, force_mock)
    return MockCrmSource(anomaly_week_start, name=kind)
