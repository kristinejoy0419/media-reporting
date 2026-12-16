"""Reddit Ads API connector (v3, https://ads-api.reddit.com/api/v3).

Auth: a Reddit Ads developer app's client ID and secret plus a refresh token
(authorization-code flow with duration=permanent). Each run swaps the refresh
token for a short-lived access token at https://www.reddit.com/api/v1/access_token.
Reddit asks for a descriptive User-Agent on every call.

Reports are synchronous: POST a spec to /ad_accounts/{id}/reports and page
through the rows. Money comes back in account-currency micros, and report
times must be whole-hour ISO timestamps.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
import requests

from ..config import env, has_env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_REFRESH_TOKEN", "REDDIT_AD_ACCOUNT_ID")
BASE = "https://ads-api.reddit.com/api/v3"
TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
DEFAULT_USER_AGENT = "paid-media-reporter/1.0"
# Lead conversions by default; set REDDIT_CONVERSION_FIELDS to count others too.
DEFAULT_CONVERSION_FIELDS = ("CONVERSION_LEAD_CLICKS", "CONVERSION_SIGN_UP_CLICKS")


def is_configured() -> bool:
    return has_env(*REQUIRED_ENV)


def _hour(d: date) -> str:
    return datetime.combine(d, time()).strftime("%Y-%m-%dT%H:00:00Z")


def _rows(body: dict) -> list[dict]:
    """Report rows sit in data.metrics (or data itself); keys are matched case-insensitively."""
    data = body.get("data", body)
    rows = data.get("metrics", []) if isinstance(data, dict) else data
    return [{str(k).lower(): v for k, v in r.items()} for r in rows or []]


class RedditSource(AdSource):
    platform = "reddit"
    conversion_basis = "click_date"     # Reddit credits conversions to the click

    def __init__(self, session: requests.Session | None = None, timezone: str = "UTC") -> None:
        self.account_id = env("REDDIT_AD_ACCOUNT_ID")
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": env("REDDIT_USER_AGENT") or DEFAULT_USER_AGENT,
                                  "Accept": "application/json"})
        self.timezone = timezone
        fields = env("REDDIT_CONVERSION_FIELDS")
        self.conversion_fields = [f.strip().upper() for f in fields.split(",")] if fields else list(DEFAULT_CONVERSION_FIELDS)
        self._authed = False

    def _auth(self) -> None:
        if self._authed:
            return
        resp = self.http.post(
            TOKEN_URL,
            auth=(env("REDDIT_CLIENT_ID"), env("REDDIT_CLIENT_SECRET")),
            data={"grant_type": "refresh_token", "refresh_token": env("REDDIT_REFRESH_TOKEN")},
            timeout=30,
        )
        resp.raise_for_status()
        self.http.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        self._authed = True

    def _request(self, method: str, url: str, json: dict | None = None) -> dict:
        self._auth()
        resp = self.http.request(method, url if url.startswith("http") else BASE + url, json=json, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def _paged(self, method: str, path: str, json: dict | None = None) -> list[dict]:
        """Follow pagination.next_url until it runs out."""
        out, url = [], path
        while url:
            body = self._request(method, url, json)
            out.append(body)
            url = (body.get("pagination") or {}).get("next_url")
        return out

    def check(self) -> list[str]:
        acct = self._request("GET", f"/ad_accounts/{self.account_id}").get("data", {})
        self.currency = acct.get("currency") or self.currency
        self.timezone = acct.get("time_zone_id") or self.timezone
        return []

    def _campaign_names(self) -> dict[str, str]:
        names: dict[str, str] = {}
        for page in self._paged("GET", f"/ad_accounts/{self.account_id}/campaigns"):
            for c in page.get("data", []):
                names[str(c["id"])] = c.get("name", str(c["id"]))
        return names

    def _report(self, start: date, end: date, fields: list[str], breakdowns: list[str]) -> list[dict]:
        spec = {"data": {"starts_at": _hour(start), "ends_at": _hour(end + timedelta(days=1)),
                         "time_zone_id": self.timezone, "fields": fields, "breakdowns": breakdowns}}
        rows: list[dict] = []
        for page in self._paged("POST", f"/ad_accounts/{self.account_id}/reports", spec):
            rows.extend(_rows(page))
        return rows

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        fields = ["SPEND", "IMPRESSIONS", "CLICKS", *self.conversion_fields]
        names = self._campaign_names()
        out = []
        for r in self._report(start, end, fields, ["DATE", "CAMPAIGN_ID"]):
            cid = str(r.get("campaign_id", ""))
            out.append({
                "date": str(r.get("date", ""))[:10],
                "platform": self.platform,
                "campaign_id": cid,
                "campaign_name": names.get(cid, cid),
                "spend": (r.get("spend") or 0) / 1_000_000,          # micros
                "impressions": r.get("impressions", 0) or 0,
                "clicks": r.get("clicks", 0) or 0,
                "conversions": sum(float(r.get(f.lower(), 0) or 0) for f in self.conversion_fields),
            })
        return normalize_ads(pd.DataFrame(out))

    def fetch_account_total(self, start: date, end: date) -> float | None:
        return sum((r.get("spend") or 0) for r in self._report(start, end, ["SPEND"], [])) / 1_000_000

    def fetch_ad_urls(self) -> list[dict]:
        """Every ad that isn't archived, with its click URL. Reddit has no separate URL-parameters field."""
        names = self._campaign_names()
        groups: dict[str, str] = {}
        for page in self._paged("GET", f"/ad_accounts/{self.account_id}/ad_groups"):
            for g in page.get("data", []):
                groups[str(g["id"])] = g.get("name", "")
        rows = []
        for page in self._paged("GET", f"/ad_accounts/{self.account_id}/ads"):
            for ad in page.get("data", []):
                status = ad.get("effective_status") or ad.get("configured_status") or ""
                if status.upper() in ("ARCHIVED", "DELETED"):
                    continue
                cid = str(ad.get("campaign_id", ""))
                rows.append({"platform": self.platform, "campaign_id": cid, "campaign_name": names.get(cid, cid),
                             "group_name": groups.get(str(ad.get("ad_group_id", "")), ""),
                             "ad_id": str(ad.get("id", "")), "ad_name": ad.get("name", ""), "status": status,
                             "url": ad.get("click_url") or "", "suffix": "", "suffix_level": ""})
        return rows
