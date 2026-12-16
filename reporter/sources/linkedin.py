"""LinkedIn Marketing API connector (versioned REST: /rest/adAnalytics).

Auth: LinkedIn access tokens last 60 days. With LINKEDIN_CLIENT_ID,
LINKEDIN_CLIENT_SECRET and LINKEDIN_REFRESH_TOKEN set (refresh tokens last a
year), a fresh access token is fetched at the start of every run, and the run
warns 30 days before the refresh token itself runs out.

Versions: LinkedIn retires each monthly API version about a year after
release, so LINKEDIN_API_VERSION needs bumping roughly once a year.

Conversions: adAnalytics credits conversions to the click/view date, so the
most recent days keep filling in; `conversion_basis` tells the rules engine to
treat this platform's CPA/CVR flags as provisional until the data matures.
"""
from __future__ import annotations

from datetime import date
from urllib.parse import quote

import pandas as pd
import requests

from ..config import env, has_env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("LINKEDIN_AD_ACCOUNT_ID",)
REFRESH_ENV = ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_REFRESH_TOKEN")
DEFAULT_VERSION = "202611"
BASE = "https://api.linkedin.com/rest"
OAUTH = "https://www.linkedin.com/oauth/v2"
EXPIRY_WARNING_DAYS = 30


def is_configured() -> bool:
    return has_env(*REQUIRED_ENV) and (has_env(*REFRESH_ENV) or has_env("LINKEDIN_ACCESS_TOKEN"))


def _rest_date(d: date) -> str:
    return f"(year:{d.year},month:{d.month},day:{d.day})"


class LinkedInSource(AdSource):
    platform = "linkedin"
    timezone = "UTC"                # adAnalytics days are UTC days
    conversion_basis = "click_date"

    def __init__(self, session: requests.Session | None = None) -> None:
        self.account_id = env("LINKEDIN_AD_ACCOUNT_ID")
        self.http = session or requests.Session()
        self.http.headers.update(
            {
                "LinkedIn-Version": env("LINKEDIN_API_VERSION") or DEFAULT_VERSION,
                "X-Restli-Protocol-Version": "2.0.0",
            }
        )
        self.warnings: list[str] = []
        self._authed = False

    def _auth(self) -> None:
        if self._authed:
            return
        token = env("LINKEDIN_ACCESS_TOKEN")
        if has_env(*REFRESH_ENV):
            resp = self.http.post(
                f"{OAUTH}/accessToken",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": env("LINKEDIN_REFRESH_TOKEN"),
                    "client_id": env("LINKEDIN_CLIENT_ID"),
                    "client_secret": env("LINKEDIN_CLIENT_SECRET"),
                },
                timeout=30,
            )
            resp.raise_for_status()
            body = resp.json()
            token = body["access_token"]
            days = (body.get("refresh_token_expires_in") or 0) / 86400
            if days and days < EXPIRY_WARNING_DAYS:
                self.warnings.append(
                    f"LinkedIn refresh token expires in {days:.0f} days; re-authorize the app to get a new one"
                )
        self.http.headers["Authorization"] = f"Bearer {token}"
        self._authed = True

    def _get(self, url: str) -> dict:
        self._auth()
        resp = self.http.get(url, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def check(self) -> list[str]:
        acct = self._get(f"{BASE}/adAccounts/{self.account_id}")
        self.currency = acct.get("currency")
        return list(self.warnings)

    def _campaign_names(self) -> dict[str, str]:
        """Map campaign id -> name. adAnalytics only returns URNs."""
        names: dict[str, str] = {}
        url = f"{BASE}/adAccounts/{self.account_id}/adCampaigns?q=search&pageSize=100"
        token = None
        while True:
            body = self._get(url + (f"&pageToken={quote(token)}" if token else ""))
            for c in body.get("elements", []):
                names[str(c["id"])] = c.get("name", str(c["id"]))
            token = body.get("metadata", {}).get("nextPageToken")
            if not token:
                return names

    def _analytics_url(self, start: date, end: date, pivot: str, granularity: str, fields: str) -> str:
        account_urn = quote(f"urn:li:sponsoredAccount:{self.account_id}", safe="")
        # Rest.li syntax must not be URL-encoded, so the query string is built by hand.
        return (
            f"{BASE}/adAnalytics?q=analytics&pivot={pivot}&timeGranularity={granularity}"
            f"&dateRange=(start:{_rest_date(start)},end:{_rest_date(end)})"
            f"&accounts=List({account_urn})&fields={fields}"
        )

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        fields = "dateRange,pivotValues,costInLocalCurrency,impressions,clicks,externalWebsiteConversions,oneClickLeads"
        body = self._get(self._analytics_url(start, end, "CAMPAIGN", "DAILY", fields))
        names = self._campaign_names()
        rows = []
        for el in body.get("elements", []):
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

    def fetch_account_total(self, start: date, end: date) -> float | None:
        body = self._get(self._analytics_url(start, end, "ACCOUNT", "ALL", "costInLocalCurrency"))
        return sum(float(el.get("costInLocalCurrency", 0) or 0) for el in body.get("elements", []))

    # --- landing page URLs for the UTM audit -----------------------------------
    # Text and Spotlight ads carry their landing page on the creative. Sponsored
    # Content points at a post, whose link is the article source, the post's
    # contentLandingPage (single image, video, document, lead gen), or one per
    # carousel card.
    def fetch_ad_urls(self) -> list[dict]:
        names = self._campaign_names()
        posts: dict[str, list[str]] = {}
        rows = []
        url = (f"{BASE}/adAccounts/{self.account_id}/creatives?q=criteria"
               f"&intendedStatuses=List(ACTIVE,PAUSED)&pageSize=100")
        token = None
        while True:
            body = self._get(url + (f"&pageToken={quote(token)}" if token else ""))
            for c in body.get("elements", []):
                content = c.get("content") or {}
                links = [v.get("landingPage") for v in content.values() if isinstance(v, dict) and v.get("landingPage")]
                ref = content.get("reference")
                if not links and ref:
                    if ref not in posts:
                        posts[ref] = post_links(self._get(f"{BASE}/posts/{quote(ref, safe='')}"))
                    links = posts[ref]
                campaign_id = str(c.get("campaign", "")).rsplit(":", 1)[-1]
                creative_id = str(c.get("id", "")).rsplit(":", 1)[-1]
                for link in links or [""]:
                    rows.append({"platform": self.platform, "campaign_id": campaign_id,
                                 "campaign_name": names.get(campaign_id, campaign_id), "group_name": "",
                                 "ad_id": creative_id, "ad_name": c.get("name") or f"Creative {creative_id}",
                                 "status": c.get("intendedStatus", ""), "url": link, "suffix": "", "suffix_level": ""})
            token = body.get("metadata", {}).get("nextPageToken")
            if not token:
                return rows


def post_links(post: dict) -> list[str]:
    """Destination URLs on a LinkedIn post used as Sponsored Content."""
    content = post.get("content") or {}
    candidates = [
        (content.get("article") or {}).get("source"),
        post.get("contentLandingPage"),
        *[card.get("landingPage") for card in (content.get("carousel") or {}).get("cards", []) or []],
    ]
    out: list[str] = []
    for c in candidates:
        if c and c not in out:
            out.append(c)
    return out
