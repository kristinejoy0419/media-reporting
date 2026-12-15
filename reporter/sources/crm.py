"""CRM connectors. Each turns opportunities/deals into daily pipeline by campaign.

Attribution is by UTM: utm_source decides the platform, a configurable "paid
identifier" UTM (utm_medium by default) separates paid from organic, and
utm_id / utm_campaign are matched to the ad platform's campaign ID / name.
Field names are set in settings.yaml under `crm_fields`, because every CRM
instance names them differently.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from ..config import env, has_env
from ..schema import CRM_COLUMNS, normalize_crm
from .base import CrmSource

# Logical record columns a connector can hand to aggregate_records. Everything
# except date and amount is optional.
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_id", "utm_content", "utm_term")


@dataclass
class Attribution:
    """How CRM records become paid pipeline by platform and campaign."""

    source_map: dict[str, str]
    paid_field: str = ""                 # logical UTM key that marks paid, e.g. utm_medium
    paid_values: set[str] = field(default_factory=set)
    timezone: str = "UTC"
    filters: dict[str, list[str]] = field(default_factory=dict)
    use_utm_id: bool = True

    @classmethod
    def from_settings(cls, settings) -> "Attribution":
        attr = settings.attribution
        paid = attr.get("paid_identifier", {}) or {}
        return cls(
            source_map={str(k).lower(): v for k, v in attr.get("utm_source_to_platform", {}).items()},
            paid_field=(paid.get("field") or "").strip(),
            paid_values={str(v).strip().lower() for v in paid.get("values", []) or []},
            timezone=settings.reporting["timezone"],
            filters=settings.filters,
            use_utm_id="utm_id" in (attr.get("match_on") or ["utm_id", "utm_campaign"]),
        )


def _norm(series: pd.Series) -> pd.Series:
    return series.fillna("").astype(str).str.strip().str.lower()


def to_local_date(values: pd.Series, tz: str) -> pd.Series:
    """Timestamps -> calendar date in the reporting time zone.

    Plain dates (a CSV's 2026-11-24) are taken as already local; timestamps
    with a time are converted from UTC/their offset into `tz`.
    """
    s = values.astype(str).str.strip()
    date_only = s.str.fullmatch(r"\d{4}-\d{2}-\d{2}")
    out = pd.Series([None] * len(s), index=s.index, dtype=object)
    if date_only.any():
        out[date_only] = pd.to_datetime(s[date_only]).dt.date
    rest = ~date_only & values.notna() & (s != "") & (s.str.lower() != "none")
    if rest.any():
        ts = pd.to_datetime(s[rest], utc=True, format="mixed")
        out[rest] = ts.dt.tz_convert(ZoneInfo(tz)).dt.date
    return out


def aggregate_records(
    records: pd.DataFrame, attribution: Attribution | dict[str, str], stats: dict | None = None
) -> pd.DataFrame:
    """records: date, amount, utm_* (+ optional attributed_date) -> daily rows in CRM_COLUMNS.

    Each record is one opportunity. Records are dropped when utm_source is not a
    paid platform, when the paid identifier says the link was organic, or when
    they fall outside the run's UTM filters. `stats`, if given, gets the counts.
    """
    attr = attribution if isinstance(attribution, Attribution) else Attribution(source_map=attribution)
    counts = {"records": int(len(records)), "not_ad_platform": 0, "organic_or_untagged": 0,
              "filtered_out": 0, "paid_records": 0, "paid_pipeline": 0.0}
    if records.empty:
        if stats is not None:
            stats.update(counts)
        return normalize_crm(pd.DataFrame(columns=CRM_COLUMNS))
    df = records.copy()
    for key in UTM_KEYS:
        if key not in df.columns:
            df[key] = None
    source_map = {k.lower(): v for k, v in attr.source_map.items()}
    df["platform"] = _norm(df["utm_source"]).map(source_map)
    counts["not_ad_platform"] = int(df["platform"].isna().sum())
    df = df.dropna(subset=["platform"])

    # Paid vs organic: the configured UTM must carry one of the paid values.
    if attr.paid_field:
        if attr.paid_field not in df.columns:
            raise ValueError(f"paid_identifier field {attr.paid_field!r} is not mapped in crm_fields")
        is_paid = _norm(df[attr.paid_field]).isin(attr.paid_values)
        counts["organic_or_untagged"] = int((~is_paid).sum())
        df = df[is_paid]

    # Run filters (the dashboard's "UTMs to pull").
    f = attr.filters or {}
    keep = pd.Series(True, index=df.index)
    if f.get("utm_source"):
        wanted = {source_map.get(v.lower(), v.lower()) for v in f["utm_source"]}
        keep &= df["platform"].isin(wanted)
    if f.get("utm_medium"):
        keep &= _norm(df["utm_medium"]).isin({v.lower() for v in f["utm_medium"]})
    if f.get("utm_campaign_contains"):
        camp = _norm(df["utm_campaign"])
        keep &= camp.apply(lambda c: any(t.lower() in c for t in f["utm_campaign_contains"]))
    counts["filtered_out"] = int((~keep).sum())
    df = df[keep].copy()

    df["campaign_name"] = df["utm_campaign"].fillna("").astype(str).str.strip()
    df["campaign_id"] = (
        df["utm_id"].fillna("").astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
        if attr.use_utm_id else ""
    )
    when = df["attributed_date"] if "attributed_date" in df.columns else df["date"]
    when = when.where(when.notna() & (when.astype(str).str.strip() != ""), df["date"])
    df["date"] = to_local_date(when, attr.timezone)
    df = df.dropna(subset=["date"])
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
    counts["paid_records"] = int(len(df))
    counts["paid_pipeline"] = float(df["amount"].sum())
    if stats is not None:
        stats.update(counts)
    if df.empty:
        return normalize_crm(pd.DataFrame(columns=CRM_COLUMNS))
    out = (
        df.groupby(["date", "platform", "campaign_id", "campaign_name"], as_index=False)
        .agg(opportunities=("amount", "size"), pipeline=("amount", "sum"))
    )
    return normalize_crm(out)


SF_ATTRIBUTION = ("primary_campaign", "campaign_influence", "opportunity_fields")


def salesforce_fields(cfg: dict[str, str]) -> dict[str, str]:
    """Turn the Salesforce `attribution` choice into the SOQL fields to read.

    primary_campaign   - sourced: each opportunity's Primary Campaign Source (Opportunity.CampaignId),
                         with the UTMs read off that Campaign record.
    campaign_influence - influenced: Customizable Campaign Influence records in the default model,
                         one row per campaign touch, amount = the revenue share credited to it.
    opportunity_fields - fallback for orgs that copy UTMs onto the Opportunity itself: the
                         utm_* fields below are Opportunity fields.
    Explicit created/amount/utm_* settings still win for the field names they set.
    """
    mode = (cfg.get("attribution") or "opportunity_fields").strip()
    if mode not in SF_ATTRIBUTION:
        raise ValueError(f"crm_fields.salesforce.attribution must be one of {', '.join(SF_ATTRIBUTION)}, not {mode!r}")
    if mode == "opportunity_fields":
        return dict(cfg)
    camp = {
        "utm_campaign": cfg.get("campaign_utm_campaign") or "Name",
        "utm_source": cfg.get("campaign_utm_source") or "",
        "utm_medium": cfg.get("campaign_utm_medium") or "",
    }
    if mode == "primary_campaign":
        out = {"object": "Opportunity", "created": "CreatedDate", "amount": "Amount",
               **{k: f"Campaign.{v}" for k, v in camp.items() if v}}
        where = "CampaignId != null"
    else:
        out = {"object": "CampaignInfluence", "created": "Opportunity.CreatedDate", "amount": "RevenueShare",
               **{k: f"Campaign.{v}" for k, v in camp.items() if v}}
        where = "Model.IsDefaultModel = true"
    extra = cfg.get("where") or ""
    out["where"] = f"{where} AND ({extra})" if extra else where
    for k in ("created", "amount"):
        if cfg.get(f"{mode}_{k}"):
            out[k] = cfg[f"{mode}_{k}"]
    return out


def _logical_fields(fields: dict[str, str]) -> dict[str, str]:
    """The configured CRM fields that are set: logical name -> CRM field."""
    keys = ("created", "amount", "attributed_date", *UTM_KEYS)
    return {k: fields[k] for k in keys if fields.get(k)}


def _record(values: dict[str, object]) -> dict[str, object]:
    """Rename `created` to the `date` column aggregate_records expects."""
    out = dict(values)
    out["date"] = out.pop("created", None)
    return out


class HubSpotSource(CrmSource):
    """HubSpot CRM v3 deals search API (private app token; these don't expire)."""

    name = "hubspot"
    REQUIRED_ENV = ("HUBSPOT_PRIVATE_APP_TOKEN",)

    def __init__(self, fields: dict[str, str], attribution: Attribution | dict[str, str],
                 session: requests.Session | None = None):
        self.fields = fields
        self.attribution = attribution
        self.stats: dict = {}
        self.http = session or requests.Session()
        self.http.headers["Authorization"] = f"Bearer {env('HUBSPOT_PRIVATE_APP_TOKEN')}"

    @classmethod
    def is_configured(cls) -> bool:
        return has_env(*cls.REQUIRED_ENV)

    def check(self) -> list[str]:
        resp = self.http.get("https://api.hubapi.com/crm/v3/objects/deals?limit=1", timeout=30)
        resp.raise_for_status()
        return []

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        f = _logical_fields(self.fields)
        to_ms = lambda d, t: int(datetime.combine(d, t, tzinfo=timezone.utc).timestamp() * 1000)  # noqa: E731
        body = {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": f["created"],
                            "operator": "BETWEEN",
                            # A day of slack each side; the time zone conversion trims it.
                            "value": to_ms(start, time.min) - 86_400_000,
                            "highValue": to_ms(end, time.max) + 86_400_000,
                        }
                    ]
                }
            ],
            "properties": list(f.values()),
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
                rows.append(_record({k: p.get(v) for k, v in f.items()}))
            after = data.get("paging", {}).get("next", {}).get("after")
            if not after:
                break
        out = aggregate_records(pd.DataFrame(rows), self.attribution, self.stats)
        return out[(out["date"] >= start) & (out["date"] <= end)].reset_index(drop=True)


def _field(record: dict, path: str):
    """Read a possibly dotted Salesforce field (e.g. Campaign.Name) from a SOQL record."""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _soql_name(path: str) -> str:
    """convertCurrency(Amount) is selected as-is but comes back keyed as Amount."""
    return path[len("convertCurrency("):-1] if path.startswith("convertCurrency(") else path


class SalesforceSource(CrmSource):
    """Salesforce REST API, SOQL query over Opportunity (or OpportunityContactRole).

    Auth: with SALESFORCE_CLIENT_ID, SALESFORCE_CLIENT_SECRET and
    SALESFORCE_REFRESH_TOKEN set, a fresh access token is fetched at the start
    of every run, so nothing expires between Mondays. A bare
    SALESFORCE_ACCESS_TOKEN still works for one-off runs (it lasts hours).
    """

    name = "salesforce"
    REQUIRED_ENV = ("SALESFORCE_INSTANCE_URL",)
    REFRESH_ENV = ("SALESFORCE_CLIENT_ID", "SALESFORCE_CLIENT_SECRET", "SALESFORCE_REFRESH_TOKEN")
    API_VERSION = "v61.0"

    def __init__(self, fields: dict[str, str], attribution: Attribution | dict[str, str],
                 session: requests.Session | None = None):
        self.fields = salesforce_fields(fields)
        self.attribution = attribution
        self.stats: dict = {}
        self.base = env("SALESFORCE_INSTANCE_URL").rstrip("/")
        self.http = session or requests.Session()
        self._authed = False

    @classmethod
    def is_configured(cls) -> bool:
        return has_env(*cls.REQUIRED_ENV) and (has_env(*cls.REFRESH_ENV) or has_env("SALESFORCE_ACCESS_TOKEN"))

    def _auth(self) -> None:
        if self._authed:
            return
        token = env("SALESFORCE_ACCESS_TOKEN")
        if has_env(*self.REFRESH_ENV):
            resp = self.http.post(
                f"{self.base}/services/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": env("SALESFORCE_CLIENT_ID"),
                    "client_secret": env("SALESFORCE_CLIENT_SECRET"),
                    "refresh_token": env("SALESFORCE_REFRESH_TOKEN"),
                },
                timeout=30,
            )
            resp.raise_for_status()
            body = resp.json()
            token = body["access_token"]
            self.base = body.get("instance_url", self.base).rstrip("/")
        self.http.headers["Authorization"] = f"Bearer {token}"
        self._authed = True

    def _query(self, soql: str) -> list[dict]:
        self._auth()
        url = f"{self.base}/services/data/{self.API_VERSION}/query"
        params: dict | None = {"q": soql}
        records = []
        while url:
            resp = self.http.get(url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            records.extend(data.get("records", []))
            nxt = data.get("nextRecordsUrl")
            url, params = (f"{self.base}{nxt}", None) if nxt else (None, None)
        return records

    def check(self) -> list[str]:
        self._query(f"SELECT Id FROM {self.fields.get('object', 'Opportunity')} LIMIT 1")
        return []

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        f = _logical_fields(self.fields)
        created = f["created"]
        where = (
            f"{created} >= {(start - pd.Timedelta(days=1)).isoformat()}T00:00:00Z "
            f"AND {created} <= {(end + pd.Timedelta(days=1)).isoformat()}T23:59:59Z"
        )
        if self.fields.get("where"):
            where += f" AND ({self.fields['where']})"
        soql = f"SELECT {', '.join(dict.fromkeys(f.values()))} FROM {self.fields.get('object', 'Opportunity')} WHERE {where}"
        rows = [_record({k: _field(rec, _soql_name(v)) for k, v in f.items()}) for rec in self._query(soql)]
        out = aggregate_records(pd.DataFrame(rows), self.attribution, self.stats)
        return out[(out["date"] >= start) & (out["date"] <= end)].reset_index(drop=True)


class CsvCrmSource(CrmSource):
    """Any CRM export: a CSV with date, utm_source, utm_medium, utm_campaign, amount (one row per opportunity)."""

    name = "csv"
    REQUIRED_ENV = ("CRM_CSV_PATH",)
    DEFAULT_FIELDS = {"created": "date", "amount": "amount", "utm_source": "utm_source", "utm_campaign": "utm_campaign"}
    OPTIONAL_DEFAULTS = {"utm_medium": "utm_medium", "utm_id": "utm_id", "attributed_date": "attributed_date"}

    def __init__(self, attribution: Attribution | dict[str, str], path: str | None = None,
                 fields: dict[str, str] | None = None):
        self.path = Path(path or env("CRM_CSV_PATH"))
        self.attribution = attribution
        self.stats: dict = {}
        self.fields = {**self.DEFAULT_FIELDS, **(fields or {})}

    @classmethod
    def is_configured(cls) -> bool:
        return has_env(*cls.REQUIRED_ENV)

    def check(self) -> list[str]:
        if not self.path.exists():
            raise FileNotFoundError(f"CRM export {self.path} not found")
        return []

    def fetch_daily(self, start: date, end: date) -> pd.DataFrame:
        raw = pd.read_csv(self.path)
        f = _logical_fields(self.fields)
        required = [f[k] for k in ("created", "amount", "utm_source", "utm_campaign")]
        missing = [col for col in required if col not in raw.columns]
        if missing:
            raise ValueError(f"{self.path} is missing columns {missing}; set crm_fields.csv in settings.yaml")
        # Optional columns are used when the export has them.
        for key, default in self.OPTIONAL_DEFAULTS.items():
            if key not in f and default in raw.columns:
                f[key] = default
        df = pd.DataFrame({k: raw[v] if v in raw.columns else None for k, v in f.items()})
        out = aggregate_records(_rename_created(df), self.attribution, self.stats)
        return out[(out["date"] >= start) & (out["date"] <= end)].reset_index(drop=True)


def _rename_created(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={"created": "date"})
