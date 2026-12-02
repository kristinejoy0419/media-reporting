"""Meta Marketing API connector (Graph API /act_{id}/insights)."""
from __future__ import annotations

import json
from datetime import date

import pandas as pd
import requests

from ..config import env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID")


class MetaSource(AdSource):
    platform = "meta"

    def __init__(self, conversion_action_types: list[str], session: requests.Session | None = None) -> None:
        self.version = env("META_API_VERSION") or "v21.0"
        self.account_id = env("META_AD_ACCOUNT_ID").removeprefix("act_")
        self.token = env("META_ACCESS_TOKEN")
        self.conversion_types = set(conversion_action_types)
        self.http = session or requests.Session()

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        url = f"https://graph.facebook.com/{self.version}/act_{self.account_id}/insights"
        params = {
            "access_token": self.token,
            "level": "campaign",
            "fields": "campaign_id,campaign_name,spend,impressions,clicks,actions",
            "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
            "time_increment": 1,
            "limit": 500,
        }
        rows = []
        while url:
            resp = self.http.get(url, params=params, timeout=120)
            resp.raise_for_status()
            body = resp.json()
            for el in body.get("data", []):
                conversions = sum(
                    float(a.get("value", 0))
                    for a in el.get("actions", []) or []
                    if a.get("action_type") in self.conversion_types
                )
                rows.append(
                    {
                        "date": el["date_start"],
                        "platform": self.platform,
                        "campaign_id": el["campaign_id"],
                        "campaign_name": el["campaign_name"],
                        "spend": el.get("spend", 0),
                        "impressions": el.get("impressions", 0),
                        "clicks": el.get("clicks", 0),
                        "conversions": conversions,
                    }
                )
            # The "next" URL already carries every query parameter.
            url = body.get("paging", {}).get("next")
            params = None
        return normalize_ads(pd.DataFrame(rows))
