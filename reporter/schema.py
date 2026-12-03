"""Column contracts shared by every connector, so sources are interchangeable."""
from __future__ import annotations

import pandas as pd

# Every ad source returns one row per campaign per day with these columns.
AD_COLUMNS = [
    "date",
    "platform",
    "campaign_id",
    "campaign_name",
    "spend",
    "impressions",
    "clicks",
    "conversions",
]

# Every CRM source returns one row per day per (platform, campaign) with these columns.
# campaign_id is the platform campaign ID from utm_id when the CRM has it, else "".
CRM_COLUMNS = ["date", "platform", "campaign_id", "campaign_name", "opportunities", "pipeline"]

METRICS = ["spend", "impressions", "clicks", "conversions"]
CRM_METRICS = ["opportunities", "pipeline"]


def empty_ads() -> pd.DataFrame:
    return pd.DataFrame(columns=AD_COLUMNS)


def empty_crm() -> pd.DataFrame:
    return pd.DataFrame(columns=CRM_COLUMNS)


def normalize_ads(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce types and column order so downstream code can trust the frame."""
    if df.empty:
        return empty_ads()
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["campaign_id"] = df["campaign_id"].astype(str)
    for col in METRICS:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    return df[AD_COLUMNS]


def normalize_crm(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return empty_crm()
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    if "campaign_id" not in df.columns:
        df["campaign_id"] = ""
    df["campaign_id"] = df["campaign_id"].fillna("").astype(str)
    for col in CRM_METRICS:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    return df[CRM_COLUMNS]
