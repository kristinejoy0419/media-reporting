"""Meta Marketing API connector (Graph API /act_{id}/insights).

Use a system user token (Business Settings > System users) with ads_read: it
can be set to never expire. A personal long-lived token lasts about 60 days;
`check()` warns two weeks before any token expires.
"""
from __future__ import annotations

import json
import time
from datetime import date

import pandas as pd
import requests

from ..config import env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID")
DEFAULT_VERSION = "v27.0"
EXPIRY_WARNING_DAYS = 14


class MetaSource(AdSource):
    platform = "meta"

    def __init__(
        self,
        conversion_action_types: list[str],
        session: requests.Session | None = None,
        conversions_by: str = "conversion_date",
    ) -> None:
        self.version = env("META_API_VERSION") or DEFAULT_VERSION
        self.account_id = env("META_AD_ACCOUNT_ID").removeprefix("act_")
        self.token = env("META_ACCESS_TOKEN")
        self.conversion_types = set(conversion_action_types)
        self.http = session or requests.Session()
        # action_report_time=conversion dates each conversion by when it happened,
        # so last week's numbers don't keep growing after the fact.
        self.conversion_basis = conversions_by
        self.report_time = "conversion" if conversions_by == "conversion_date" else "impression"

    @property
    def _base(self) -> str:
        return f"https://graph.facebook.com/{self.version}"

    def _get(self, url: str, params: dict | None) -> dict:
        resp = self.http.get(url, params=params, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def check(self) -> list[str]:
        warnings = []
        acct = self._get(f"{self._base}/act_{self.account_id}",
                         {"access_token": self.token, "fields": "currency,timezone_name"})
        self.currency, self.timezone = acct.get("currency"), acct.get("timezone_name")
        info = self._get(f"{self._base}/debug_token", {"input_token": self.token, "access_token": self.token})
        expires = (info.get("data") or {}).get("expires_at") or 0
        if expires:  # 0 means the token never expires
            days = (expires - time.time()) / 86400
            if days <= 0:
                raise RuntimeError("Meta access token has expired; create a new system user token")
            if days < EXPIRY_WARNING_DAYS:
                warnings.append(f"Meta access token expires in {days:.0f} days")
        return warnings

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        url = f"{self._base}/act_{self.account_id}/insights"
        params: dict | None = {
            "access_token": self.token,
            "level": "campaign",
            "fields": "campaign_id,campaign_name,spend,impressions,clicks,actions",
            "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
            "time_increment": 1,
            "action_report_time": self.report_time,
            "limit": 500,
        }
        rows = []
        while url:
            body = self._get(url, params)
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

    def fetch_account_total(self, start: date, end: date) -> float | None:
        body = self._get(
            f"{self._base}/act_{self.account_id}/insights",
            {
                "access_token": self.token,
                "level": "account",
                "fields": "spend",
                "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
            },
        )
        return sum(float(el.get("spend", 0) or 0) for el in body.get("data", []))

    # --- landing page URLs for the UTM audit -----------------------------------
    # The link lives on the ad's creative (where depends on the format), and the
    # creative's "URL parameters" (url_tags) are added to it at click time.
    AD_URL_FIELDS = ("id,name,effective_status,campaign{id,name},adset{name},"
                     "creative{url_tags,link_url,object_story_spec,asset_feed_spec}")

    def fetch_ad_urls(self) -> list[dict]:
        url = f"{self._base}/act_{self.account_id}/ads"
        params: dict | None = {
            "access_token": self.token,
            "fields": self.AD_URL_FIELDS,
            "effective_status": json.dumps(["ACTIVE", "PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED",
                                            "PENDING_REVIEW", "WITH_ISSUES"]),
            "limit": 200,
        }
        rows = []
        while url:
            body = self._get(url, params)
            for ad in body.get("data", []):
                creative = ad.get("creative") or {}
                campaign = ad.get("campaign") or {}
                for link in creative_links(creative) or [""]:
                    rows.append({"platform": self.platform, "campaign_id": str(campaign.get("id", "")),
                                 "campaign_name": campaign.get("name", ""), "group_name": (ad.get("adset") or {}).get("name", ""),
                                 "ad_id": str(ad.get("id", "")), "ad_name": ad.get("name", ""),
                                 "status": ad.get("effective_status", ""), "url": link,
                                 "suffix": creative.get("url_tags", "") or "",
                                 "suffix_level": "ad URL parameters" if creative.get("url_tags") else ""})
            url = body.get("paging", {}).get("next")
            params = None
        return rows

    def tracking_checks(self) -> list[dict]:
        """When the Meta Pixel last fired (META_PIXEL_ID). Quiet for a day usually means a broken tag."""
        pixel = env("META_PIXEL_ID")
        if not pixel:
            return []
        body = self._get(f"{self._base}/{pixel}", {"access_token": self.token, "fields": "name,last_fired_time"})
        fired = body.get("last_fired_time")
        if not fired:
            return [{"platform": self.platform, "check": "Meta Pixel", "ok": False, "detail": "The pixel has never fired"}]
        hours = (time.time() - pd.Timestamp(fired).timestamp()) / 3600
        ok = hours <= 24
        return [{"platform": self.platform, "check": "Meta Pixel", "ok": ok,
                 "detail": f"Last fired {hours:.0f} hours ago" + ("" if ok else ": check the tag on the site")}]


def creative_links(creative: dict) -> list[str]:
    """Every destination URL on a Meta ad creative, whatever its format."""
    links: list[str] = []
    spec = creative.get("object_story_spec") or {}
    link_data = spec.get("link_data") or {}
    video = spec.get("video_data") or {}
    candidates = [
        link_data.get("link"),
        ((link_data.get("call_to_action") or {}).get("value") or {}).get("link"),
        ((video.get("call_to_action") or {}).get("value") or {}).get("link"),
        *[c.get("link") for c in link_data.get("child_attachments", []) or []],
        *[u.get("website_url") for u in (creative.get("asset_feed_spec") or {}).get("link_urls", []) or []],
        creative.get("link_url"),
    ]
    for c in candidates:
        if c and c not in links:
            links.append(c)
    return links
