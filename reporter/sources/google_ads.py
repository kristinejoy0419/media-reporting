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


# --- landing page URLs for the UTM audit ---------------------------------------
# The URL a visitor lands on is the final URL plus the most specific final URL
# suffix that is set: ad, then ad group, then campaign, then account.
# Performance Max has no ads; its URLs live on asset groups.
AD_URL_QUERY = """
    SELECT
      campaign.id, campaign.name, campaign.final_url_suffix,
      ad_group.name, ad_group.final_url_suffix,
      ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.status,
      ad_group_ad.ad.final_urls, ad_group_ad.ad.final_url_suffix
    FROM ad_group_ad
    WHERE ad_group_ad.status != 'REMOVED'
      AND campaign.status != 'REMOVED'
"""
ASSET_GROUP_URL_QUERY = """
    SELECT
      campaign.id, campaign.name, campaign.final_url_suffix,
      asset_group.id, asset_group.name, asset_group.status, asset_group.final_urls
    FROM asset_group
    WHERE asset_group.status != 'REMOVED'
      AND campaign.status != 'REMOVED'
"""
ACCOUNT_SUFFIX_QUERY = "SELECT customer.final_url_suffix FROM customer LIMIT 1"
AUTO_TAGGING_QUERY = "SELECT customer.auto_tagging_enabled FROM customer LIMIT 1"


def pick_suffix(*levels: tuple[str, str]) -> tuple[str, str]:
    """First non-empty (level, suffix), most specific first."""
    for level, suffix in levels:
        if suffix:
            return suffix, level
    return "", ""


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

    def fetch_ad_urls(self) -> list[dict]:
        """Every non-removed ad and Performance Max asset group, with its final URL and suffix."""
        account_suffix = ""
        for r in self._search(ACCOUNT_SUFFIX_QUERY):
            account_suffix = r.customer.final_url_suffix
        rows = []
        for r in self._search(AD_URL_QUERY):
            suffix, level = pick_suffix(("ad", r.ad_group_ad.ad.final_url_suffix), ("ad group", r.ad_group.final_url_suffix),
                                        ("campaign", r.campaign.final_url_suffix), ("account", account_suffix))
            for url in list(r.ad_group_ad.ad.final_urls) or [""]:
                rows.append({"platform": "google_ads", "campaign_id": str(r.campaign.id), "campaign_name": r.campaign.name,
                             "group_name": r.ad_group.name, "ad_id": str(r.ad_group_ad.ad.id),
                             "ad_name": r.ad_group_ad.ad.name or f"Ad {r.ad_group_ad.ad.id}",
                             "status": r.ad_group_ad.status.name, "url": url, "suffix": suffix, "suffix_level": level})
        for r in self._search(ASSET_GROUP_URL_QUERY):
            suffix, level = pick_suffix(("campaign", r.campaign.final_url_suffix), ("account", account_suffix))
            for url in list(r.asset_group.final_urls) or [""]:
                rows.append({"platform": "google_ads", "campaign_id": str(r.campaign.id), "campaign_name": r.campaign.name,
                             "group_name": r.asset_group.name, "ad_id": f"ag-{r.asset_group.id}",
                             "ad_name": f"Asset group: {r.asset_group.name}", "status": r.asset_group.status.name,
                             "url": url, "suffix": suffix, "suffix_level": level})
        return rows

    def tracking_checks(self) -> list[dict]:
        """Auto-tagging adds gclid to every click; without it, conversion imports can't match clicks."""
        enabled = any(r.customer.auto_tagging_enabled for r in self._search(AUTO_TAGGING_QUERY))
        return [{"platform": self.platform, "check": "Auto-tagging", "ok": enabled,
                 "detail": "On: every click carries a gclid" if enabled
                 else "Off: turn on auto-tagging in Account settings so clicks carry a gclid"}]
