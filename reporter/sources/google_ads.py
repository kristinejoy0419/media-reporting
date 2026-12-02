"""Google Ads API connector (official `google-ads` client library, GAQL query)."""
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

QUERY = """
    SELECT
      segments.date,
      campaign.id,
      campaign.name,
      metrics.cost_micros,
      metrics.impressions,
      metrics.clicks,
      metrics.conversions
    FROM campaign
    WHERE segments.date BETWEEN '{start}' AND '{end}'
      AND campaign.status != 'REMOVED'
"""


class GoogleAdsSource(AdSource):
    platform = "google_ads"

    def __init__(self) -> None:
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

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        service = self.client.get_service("GoogleAdsService")
        query = QUERY.format(start=start.isoformat(), end=end.isoformat())
        rows = []
        for batch in service.search_stream(customer_id=self.customer_id, query=query):
            for r in batch.results:
                rows.append(
                    {
                        "date": r.segments.date,
                        "platform": self.platform,
                        "campaign_id": r.campaign.id,
                        "campaign_name": r.campaign.name,
                        "spend": r.metrics.cost_micros / 1_000_000,
                        "impressions": r.metrics.impressions,
                        "clicks": r.metrics.clicks,
                        "conversions": r.metrics.conversions,
                    }
                )
        return normalize_ads(pd.DataFrame(rows))
