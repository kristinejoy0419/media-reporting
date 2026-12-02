"""Builds the configured connectors, choosing live or sample-data mode per source."""
from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from ..config import Settings, has_env
from .base import AdSource, CrmSource
from .mock_data import generate

log = logging.getLogger(__name__)


class MockAdSource(AdSource):
    mode = "mock"

    def __init__(self, platform: str, anomaly_week_start: date | None):
        self.platform = platform
        self.anomaly_week_start = anomaly_week_start

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        ads, _ = generate(start, end, self.anomaly_week_start)
        return ads[ads["platform"] == self.platform].reset_index(drop=True)


class MockCrmSource(CrmSource):
    name = "mock"
    mode = "mock"

    def __init__(self, anomaly_week_start: date | None, name: str = "mock"):
        self.anomaly_week_start = anomaly_week_start
        self.name = name  # the CRM this sample data is standing in for

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        _, crm = generate(start, end, self.anomaly_week_start)
        return crm


def build_ad_sources(settings: Settings, force_mock: bool, anomaly_week_start: date | None) -> list[AdSource]:
    sources: list[AdSource] = []
    for platform, enabled in settings.sources.items():
        if not enabled:
            continue
        sources.append(_build_ad_source(platform, settings, force_mock, anomaly_week_start))
    return sources


def _build_ad_source(platform: str, settings: Settings, force_mock: bool, anomaly: date | None) -> AdSource:
    if not force_mock:
        if platform == "google_ads":
            from . import google_ads

            if has_env(*google_ads.REQUIRED_ENV):
                return google_ads.GoogleAdsSource()
        elif platform == "linkedin":
            from . import linkedin

            if has_env(*linkedin.REQUIRED_ENV):
                return linkedin.LinkedInSource()
        elif platform == "meta":
            from . import meta

            if has_env(*meta.REQUIRED_ENV):
                return meta.MetaSource(settings.raw.get("meta_conversion_action_types", ["lead"]))
        else:
            raise ValueError(f"Unknown ad platform: {platform}")
        log.warning("%s: no credentials found, using sample data", platform)
    return MockAdSource(platform, anomaly)


def build_crm_source(settings: Settings, force_mock: bool, anomaly_week_start: date | None) -> CrmSource:
    from . import crm

    kind = settings.crm
    if kind not in ("hubspot", "salesforce", "csv", "mock"):
        raise ValueError(f"Unknown crm '{kind}'. Use hubspot, salesforce, csv or mock.")
    source_map = settings.attribution.get("utm_source_to_platform", {})
    fields = settings.raw.get("crm_fields", {})
    if not force_mock:
        if kind == "hubspot" and has_env(*crm.HubSpotSource.REQUIRED_ENV):
            return crm.HubSpotSource(fields["hubspot"], source_map)
        if kind == "salesforce" and has_env(*crm.SalesforceSource.REQUIRED_ENV):
            return crm.SalesforceSource(fields["salesforce"], source_map)
        if kind == "csv" and has_env(*crm.CsvCrmSource.REQUIRED_ENV):
            return crm.CsvCrmSource(source_map, fields=fields.get("csv"))
        if kind != "mock":
            log.warning("crm %s: no credentials found, using sample data", kind)
    return MockCrmSource(anomaly_week_start, name=kind)
