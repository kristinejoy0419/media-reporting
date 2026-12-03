"""Google Ads API connector (official `google-ads` client library, GAQL query).

The client library refreshes the OAuth access token from the refresh token on
every run, so there is nothing to rotate by hand. The refresh token itself only
stops working if it's revoked, or if the OAuth app is left in "Testing" mode
(then it expires after 7 days), so publish the app before scheduling.
"""
from __future__ import annotations

from datetime import date

import pandas as pd

from ..config import env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = (
    "GOOGLE_ADS_DEVELOPER_TOKEN",
    "GOOGLE_ADS_CLIENT_ID",
    "GOOGLE_ADS_CLIENT_SECRET",
    "GOOGLE_ADS_REFRESH_TOKEN",
    "GOOGLE_ADS_CUSTOMER_ID",
)

# conversions_by_conversion_date counts each conversion on the day it happened,
# so a finished week doesn't keep growing; metrics.conversions credits the click date.
CONVERSION_METRIC = {
    "conversion_date": "conversions_by_conversion_date",
    "click_date": "conversions",
}

# Removed campaigns are included on purpose: they can still have spent money in
# the window, and leaving them out would break the account-total reconciliation.
QUERY = """
    SELECT
      segments.date,
      campaign.id,
      campaign.name,
      metrics.cost_micros,
      metrics.impressions,
      metrics.clicks,
      metrics.{conversion_metric}
    FROM campaign
    WHERE segments.date BETWEEN '{start}' AND '{end}'
"""

ACCOUNT_QUERY = "SELECT customer.currency_code, customer.time_zone FROM customer LIMIT 1"
TOTAL_QUERY = "SELECT metrics.cost_micros FROM customer WHERE segments.date BETWEEN '{start}' AND '{end}'"


class GoogleAdsSource(AdSource):
    platform = "google_ads"

    def __init__(self, conversions_by: str = "conversion_date") -> None:
        from google.ads.googleads.client import GoogleAdsClient  # optional dependency

        cfg = {
            "developer_token": env("GOOGLE_ADS_DEVELOPER_TOKEN"),
            "client_id": env("GOOGLE_ADS_CLIENT_ID"),
            "client_secret": env("GOOGLE_ADS_CLIENT_SECRET"),
            "refresh_token": env("GOOGLE_ADS_REFRESH_TOKEN"),
            "use_proto_plus": True,
        }
        if env("GOOGLE_ADS_LOGIN_CUSTOMER_ID"):
            cfg["login_customer_id"] = env("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
        self.client = GoogleAdsClient.load_from_dict(cfg)
        self.customer_id = env("GOOGLE_ADS_CUSTOMER_ID").replace("-", "")
        self.conversion_metric = CONVERSION_METRIC[conversions_by]
        self.conversion_basis = conversions_by

    def _search(self, query: str):
        service = self.client.get_service("GoogleAdsService")
        for batch in service.search_stream(customer_id=self.customer_id, query=query):
            yield from batch.results

    def check(self) -> list[str]:
        for r in self._search(ACCOUNT_QUERY):
            self.currency, self.timezone = r.customer.currency_code, r.customer.time_zone
        return []

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        if self.currency is None:
            self.check()
        query = QUERY.format(start=start.isoformat(), end=end.isoformat(), conversion_metric=self.conversion_metric)
        rows = []
        for r in self._search(query):
            rows.append(
                {
                    "date": r.segments.date,
                    "platform": self.platform,
                    "campaign_id": r.campaign.id,
                    "campaign_name": r.campaign.name,
                    "spend": r.metrics.cost_micros / 1_000_000,
                    "impressions": r.metrics.impressions,
                    "clicks": r.metrics.clicks,
                    "conversions": getattr(r.metrics, self.conversion_metric),
                }
            )
        return normalize_ads(pd.DataFrame(rows))

    def fetch_account_total(self, start: date, end: date) -> float | None:
        query = TOTAL_QUERY.format(start=start.isoformat(), end=end.isoformat())
        return sum(r.metrics.cost_micros for r in self._search(query)) / 1_000_000
