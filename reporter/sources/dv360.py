"""Display & Video 360 connector.

DV360 is separate from Google Ads and has two APIs:
  * Display & Video 360 API (displayvideo.googleapis.com): campaigns, line
    items and creatives. A creative's click-through URL is in its exit events.
  * Bid Manager API v2 (doubleclickbidmanager.googleapis.com): reporting.
    A report is a query that is created, run, polled until it's done, and
    downloaded as a CSV from a signed Cloud Storage link.

Auth: a Google service account JSON (GOOGLE_APPLICATION_CREDENTIALS, the same
file the Sheets/BigQuery store can use) that has been added as a user on the
DV360 partner or advertiser. DV360_ADVERTISER_ID picks the advertiser.

Spend is "Revenue (Adv Currency)", what the advertiser is billed including
DV360 fees; set DV360_SPEND_METRIC=METRIC_MEDIA_COST_ADVERTISER for media cost only.
"""
from __future__ import annotations

import csv
import io
import time as _time
from datetime import date

import pandas as pd
import requests

from ..config import env, has_env
from ..schema import normalize_ads
from .base import AdSource

REQUIRED_ENV = ("DV360_ADVERTISER_ID", "GOOGLE_APPLICATION_CREDENTIALS")
DEFAULT_VERSION = "v4"   # v5 went GA in December 2026; set DV360_API_VERSION=v5 to move
DV_BASE = "https://displayvideo.googleapis.com/{version}"
BM_BASE = "https://doubleclickbidmanager.googleapis.com/v2"
SCOPES = ["https://www.googleapis.com/auth/display-video",
          "https://www.googleapis.com/auth/doubleclickbidmanager"]
POLL_SECONDS = 15
POLL_LIMIT = 80          # about 20 minutes

# Report CSV headers -> our columns. Bid Manager names columns in English.
COLUMNS = {
    "Date": "date",
    "Campaign ID": "campaign_id",
    "Campaign": "campaign_name",
    "Advertiser Currency": "currency",
    "Impressions": "impressions",
    "Clicks": "clicks",
    "Total Conversions": "conversions",
    "Revenue (Adv Currency)": "spend",
    "Media Cost (Advertiser Currency)": "spend",
}


def is_configured() -> bool:
    return has_env(*REQUIRED_ENV)


def _bm_date(d: date) -> dict:
    return {"year": d.year, "month": d.month, "day": d.day}


def parse_report_csv(text: str) -> pd.DataFrame:
    """Bid Manager CSVs end with a totals row and filter notes; keep only rows with a date."""
    reader = csv.reader(io.StringIO(text))
    header = next(reader, [])
    keep = {i: COLUMNS[h.strip()] for i, h in enumerate(header) if h.strip() in COLUMNS}
    rows = []
    for raw in reader:
        if not raw or not raw[0].strip():
            break
        row = {col: raw[i].strip() for i, col in keep.items() if i < len(raw)}
        try:
            row["date"] = pd.to_datetime(row.get("date", "").replace("/", "-")).date()
        except (ValueError, TypeError):
            continue
        rows.append(row)
    return pd.DataFrame(rows)


class DV360Source(AdSource):
    platform = "dv360"

    def __init__(self, session: requests.Session | None = None) -> None:
        self.advertiser_id = env("DV360_ADVERTISER_ID")
        self.version = env("DV360_API_VERSION") or DEFAULT_VERSION
        self.spend_metric = env("DV360_SPEND_METRIC") or "METRIC_REVENUE_ADVERTISER"
        if session is None:
            from google.auth.transport.requests import AuthorizedSession  # optional dependency
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                env("GOOGLE_APPLICATION_CREDENTIALS"), scopes=SCOPES)
            session = AuthorizedSession(creds)
        self.http = session

    @property
    def _dv(self) -> str:
        return DV_BASE.format(version=self.version) + f"/advertisers/{self.advertiser_id}"

    def _get(self, url: str, params: dict | None = None) -> dict:
        resp = self.http.get(url, params=params, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def _list(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        items, token = [], None
        while True:
            body = self._get(f"{self._dv}/{path}", {**(params or {}), "pageSize": 200,
                                                     **({"pageToken": token} if token else {})})
            items.extend(body.get(key, []))
            token = body.get("nextPageToken")
            if not token:
                return items

    def check(self) -> list[str]:
        adv = self._get(self._dv)
        self.currency = (adv.get("generalConfig") or {}).get("currencyCode")
        self.timezone = (adv.get("generalConfig") or {}).get("timeZone") or self.timezone
        return []

    # --- reporting (Bid Manager v2) ---------------------------------------------
    def _run_report(self, start: date, end: date, metrics: list[str]) -> str:
        query = {
            "metadata": {"title": f"paid-media-reporter {start}..{end}", "format": "CSV",
                         "dataRange": {"range": "CUSTOM_DATES", "customStartDate": _bm_date(start),
                                       "customEndDate": _bm_date(end)}},
            "params": {"type": "STANDARD",
                       "groupBys": ["FILTER_DATE", "FILTER_MEDIA_PLAN", "FILTER_MEDIA_PLAN_NAME",
                                    "FILTER_ADVERTISER_CURRENCY"],
                       "filters": [{"type": "FILTER_ADVERTISER", "value": str(self.advertiser_id)}],
                       "metrics": metrics},
            "schedule": {"frequency": "ONE_TIME"},
        }
        created = self.http.post(f"{BM_BASE}/queries", json=query, timeout=60)
        created.raise_for_status()
        query_id = created.json()["queryId"]
        try:
            ran = self.http.post(f"{BM_BASE}/queries/{query_id}:run", params={"synchronous": "false"}, json={}, timeout=60)
            ran.raise_for_status()
            report_id = ran.json()["key"]["reportId"]
            for _ in range(POLL_LIMIT):
                meta = self._get(f"{BM_BASE}/queries/{query_id}/reports/{report_id}").get("metadata", {})
                state = (meta.get("status") or {}).get("state")
                if state == "DONE":
                    # A signed Cloud Storage URL: a plain GET, no auth header needed.
                    csv_resp = requests.get(meta["googleCloudStoragePath"], timeout=300)
                    csv_resp.raise_for_status()
                    return csv_resp.text
                if state == "FAILED":
                    raise RuntimeError(f"DV360 report {report_id} failed")
                _time.sleep(POLL_SECONDS)
            raise TimeoutError("DV360 report didn't finish in time")
        finally:
            self.http.delete(f"{BM_BASE}/queries/{query_id}", timeout=60)

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        metrics = ["METRIC_IMPRESSIONS", "METRIC_CLICKS", "METRIC_TOTAL_CONVERSIONS", self.spend_metric]
        df = parse_report_csv(self._run_report(start, end, metrics))
        if df.empty:
            return normalize_ads(df)
        if "currency" in df and df["currency"].notna().any():
            self.currency = df["currency"].dropna().iloc[0]
        df["platform"] = self.platform
        return normalize_ads(df.drop(columns=[c for c in ("currency",) if c in df]))

    def fetch_account_total(self, start: date, end: date) -> float | None:
        return None   # the report is already advertiser-wide; nothing separate to reconcile against

    # --- landing page URLs ------------------------------------------------------
    def fetch_ad_urls(self) -> list[dict]:
        """Each creative's exit-event URLs, tied to the campaigns whose line items run it."""
        live = {"filter": 'entityStatus="ENTITY_STATUS_ACTIVE" OR entityStatus="ENTITY_STATUS_PAUSED"'}
        campaigns = {c["campaignId"]: c.get("displayName", c["campaignId"]) for c in self._list("campaigns", "campaigns", live)}
        creatives = {c["creativeId"]: c for c in self._list("creatives", "creatives", live)}
        rows = []
        for li in self._list("lineItems", "lineItems", live):
            cid = li.get("campaignId", "")
            for crid in li.get("creativeIds", []) or []:
                cr = creatives.get(crid)
                if not cr:
                    continue
                urls = [e.get("url") for e in cr.get("exitEvents", []) or [] if e.get("url")] or [""]
                for url in dict.fromkeys(urls):
                    rows.append({"platform": self.platform, "campaign_id": cid,
                                 "campaign_name": campaigns.get(cid, cid), "group_name": li.get("displayName", ""),
                                 "ad_id": crid, "ad_name": cr.get("displayName", crid),
                                 "status": li.get("entityStatus", "").replace("ENTITY_STATUS_", ""),
                                 "url": url, "suffix": "", "suffix_level": ""})
        return rows
