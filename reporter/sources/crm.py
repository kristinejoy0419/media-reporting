"""CRM connectors. Each turns opportunities/deals into daily pipeline by campaign.

Attribution is by UTM: utm_source decides the platform and utm_campaign is
matched to the ad platform's campaign name. Field names are set in
settings.yaml under `crm_fields`, because every CRM instance names them differently.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from pathlib import Path

import pandas as pd
import requests

from ..config import env
from ..schema import CRM_COLUMNS, normalize_crm
from .base import CrmSource


def aggregate_records(records: pd.DataFrame, source_map: dict[str, str]) -> pd.DataFrame:
    """records: date, utm_source, utm_campaign, amount -> daily rows in CRM_COLUMNS.

    Each record is one opportunity. Records whose utm_source is not a paid
    platform (organic, events, etc.) are dropped.
    """
    if records.empty:
        return normalize_crm(pd.DataFrame(columns=CRM_COLUMNS))
    df = records.copy()
    df["platform"] = df["utm_source"].fillna("").str.strip().str.lower().map(source_map)
    df = df.dropna(subset=["platform"])
    df["campaign_name"] = df["utm_campaign"].fillna("").str.strip()
    df["date"] = pd.to_datetime(df["date"], utc=True).dt.date
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
    out = (
        df.groupby(["date", "platform", "campaign_name"], as_index=False)
        .agg(opportunities=("amount", "size"), pipeline=("amount", "sum"))
    )
    return normalize_crm(out)


class HubSpotSource(CrmSource):
    """HubSpot CRM v3 deals search API (private app token)."""

    name = "hubspot"
    REQUIRED_ENV = ("HUBSPOT_PRIVATE_APP_TOKEN",)

    def __init__(self, fields: dict[str, str], source_map: dict[str, str], session: requests.Session | None = None):
        self.fields = fields
        self.source_map = source_map
        self.http = session or requests.Session()
        self.http.headers["Authorization"] = f"Bearer {env('HUBSPOT_PRIVATE_APP_TOKEN')}"

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        f = self.fields
        to_ms = lambda d, t: int(datetime.combine(d, t, tzinfo=timezone.utc).timestamp() * 1000)  # noqa: E731
        body = {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": f["created"],
                            "operator": "BETWEEN",
                            "value": to_ms(start, time.min),
                            "highValue": to_ms(end, time.max),
                        }
                    ]
                }
            ],
            "properties": [f["created"], f["amount"], f["utm_source"], f["utm_campaign"]],
            "limit": 100,
        }
        rows, after = [], None
        while True:
            if after:
                body["after"] = after
            resp = self.http.post("https://api.hubapi.com/crm/v3/objects/deals/search", json=body, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            for deal in data.get("results", []):
                p = deal.get("properties", {})
                rows.append(
                    {
                        "date": p.get(f["created"]),
                        "utm_source": p.get(f["utm_source"]),
                        "utm_campaign": p.get(f["utm_campaign"]),
                        "amount": p.get(f["amount"]),
                    }
                )
            after = data.get("paging", {}).get("next", {}).get("after")
            if not after:
                break
        return aggregate_records(pd.DataFrame(rows), self.source_map)


def _field(record: dict, path: str):
    """Read a possibly dotted Salesforce field (e.g. Campaign.Name) from a SOQL record."""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class SalesforceSource(CrmSource):
    """Salesforce REST API, SOQL query over Opportunity (OAuth access token)."""

    name = "salesforce"
    REQUIRED_ENV = ("SALESFORCE_INSTANCE_URL", "SALESFORCE_ACCESS_TOKEN")
    API_VERSION = "v61.0"

    def __init__(self, fields: dict[str, str], source_map: dict[str, str], session: requests.Session | None = None):
        self.fields = fields
        self.source_map = source_map
        self.base = env("SALESFORCE_INSTANCE_URL").rstrip("/")
        self.http = session or requests.Session()
        self.http.headers["Authorization"] = f"Bearer {env('SALESFORCE_ACCESS_TOKEN')}"

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        f = self.fields
        soql = (
            f"SELECT {f['created']}, {f['amount']}, {f['utm_source']}, {f['utm_campaign']} "
            f"FROM {f.get('object', 'Opportunity')} "
            f"WHERE {f['created']} >= {start.isoformat()}T00:00:00Z "
            f"AND {f['created']} <= {end.isoformat()}T23:59:59Z"
        )
        url = f"{self.base}/services/data/{self.API_VERSION}/query"
        params: dict | None = {"q": soql}
        rows = []
        while url:
            resp = self.http.get(url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            for rec in data.get("records", []):
                rows.append(
                    {
                        "date": _field(rec, f["created"]),
                        "utm_source": _field(rec, f["utm_source"]),
                        "utm_campaign": _field(rec, f["utm_campaign"]),
                        "amount": _field(rec, f["amount"]),
                    }
                )
            nxt = data.get("nextRecordsUrl")
            url, params = (f"{self.base}{nxt}", None) if nxt else (None, None)
        return aggregate_records(pd.DataFrame(rows), self.source_map)


class CsvCrmSource(CrmSource):
    """Any CRM export: a CSV with date, utm_source, utm_campaign, amount (one row per opportunity)."""

    name = "csv"
    REQUIRED_ENV = ("CRM_CSV_PATH",)

    DEFAULT_FIELDS = {"created": "date", "amount": "amount", "utm_source": "utm_source", "utm_campaign": "utm_campaign"}

    def __init__(self, source_map: dict[str, str], path: str | None = None, fields: dict[str, str] | None = None):
        self.path = Path(path or env("CRM_CSV_PATH"))
        self.source_map = source_map
        self.fields = {**self.DEFAULT_FIELDS, **(fields or {})}

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        f = self.fields
        raw = pd.read_csv(self.path)
        missing = [col for col in f.values() if col not in raw.columns]
        if missing:
            raise ValueError(f"{self.path} is missing columns {missing}; set crm_fields.csv in settings.yaml")
        df = pd.DataFrame(
            {
                "date": raw[f["created"]],
                "utm_source": raw[f["utm_source"]],
                "utm_campaign": raw[f["utm_campaign"]],
                "amount": raw[f["amount"]],
            }
        )
        out = aggregate_records(df, self.source_map)
        return out[(out["date"] >= start) & (out["date"] <= end)].reset_index(drop=True)
