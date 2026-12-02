"""LinkedIn Marketing API connector (versioned REST: /rest/adAnalytics)."""
from __future__ import annotations

from datetime import date
from urllib.parse import quote

import pandas as pd
import requests

from ..config import env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("LINKEDIN_ACCESS_TOKEN", "LINKEDIN_AD_ACCOUNT_ID")
BASE = "https://api.linkedin.com/rest"


def _rest_date(d: date) -> str:
    return f"(year:{d.year},month:{d.month},day:{d.day})"


class LinkedInSource(AdSource):
    platform = "linkedin"

    def __init__(self, session: requests.Session | None = None) -> None:
        self.account_id = env("LINKEDIN_AD_ACCOUNT_ID")
        self.http = session or requests.Session()
        self.http.headers.update(
            {
                "Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN')}",
                "LinkedIn-Version": env("LINKEDIN_API_VERSION") or "202411",
                "X-Restli-Protocol-Version": "2.0.0",
            }
        )

    def _campaign_names(self) -> dict[str, str]:
        """Map campaign id -> name. adAnalytics only returns URNs."""
        names: dict[str, str] = {}
        url = f"{BASE}/adAccounts/{self.account_id}/adCampaigns?q=search&pageSize=100"
        token = None
        while True:
            page_url = url + (f"&pageToken={quote(token)}" if token else "")
            resp = self.http.get(page_url, timeout=60)
            resp.raise_for_status()
            body = resp.json()
            for c in body.get("elements", []):
                names[str(c["id"])] = c.get("name", str(c["id"]))
            token = body.get("metadata", {}).get("nextPageToken")
            if not token:
                return names

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        account_urn = quote(f"urn:li:sponsoredAccount:{self.account_id}", safe="")
        fields = "dateRange,pivotValues,costInLocalCurrency,impressions,clicks,externalWebsiteConversions,oneClickLeads"
        # Rest.li syntax must not be URL-encoded, so the query string is built by hand.
        url = (
            f"{BASE}/adAnalytics?q=analytics&pivot=CAMPAIGN&timeGranularity=DAILY"
            f"&dateRange=(start:{_rest_date(start)},end:{_rest_date(end)})"
            f"&accounts=List({account_urn})&fields={fields}"
        )
        resp = self.http.get(url, timeout=120)
        resp.raise_for_status()
        names = self._campaign_names()
        rows = []
        for el in resp.json().get("elements", []):
            d = el["dateRange"]["start"]
            campaign_id = el["pivotValues"][0].rsplit(":", 1)[-1]
            rows.append(
                {
                    "date": date(d["year"], d["month"], d["day"]),
                    "platform": self.platform,
                    "campaign_id": campaign_id,
                    "campaign_name": names.get(campaign_id, campaign_id),
                    "spend": float(el.get("costInLocalCurrency", 0) or 0),
                    "impressions": el.get("impressions", 0),
                    "clicks": el.get("clicks", 0),
                    # Website conversions plus Lead Gen Form submissions.
                    "conversions": (el.get("externalWebsiteConversions", 0) or 0)
                    + (el.get("oneClickLeads", 0) or 0),
                }
            )
        return normalize_ads(pd.DataFrame(rows))
