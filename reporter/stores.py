"""Where the combined data lands: local CSV, Google Sheets, or BigQuery.

Each store receives the same three tables:
  daily      one row per campaign per day (ads + CRM side by side)
  scorecard  report week per campaign, with baseline and pacing next to actuals
  flags      what the rules engine flagged
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pandas as pd

from .config import Settings, env, has_env

log = logging.getLogger(__name__)


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    """Make a frame safe for JSON-based APIs (no NaN, dates as strings)."""
    out = df.copy()
    for col in out.columns:
        if out[col].dtype == object:
            out[col] = out[col].map(lambda v: v.isoformat() if isinstance(v, date) else v)
    return out.round(4).astype(object).where(out.notna(), "")


class CsvStore:
    name = "csv"

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir

    def write(self, week_start: date, tables: dict[str, pd.DataFrame]) -> str:
        folder = self.out_dir / week_start.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        for name, df in tables.items():
            df.to_csv(folder / f"{name}.csv", index=False)
        return str(folder)


class SheetsStore:
    """Google Sheets via a service account (share the sheet with its email)."""

    name = "sheets"
    REQUIRED_ENV = ("GOOGLE_SHEETS_SPREADSHEET_ID", "GOOGLE_APPLICATION_CREDENTIALS")

    def __init__(self):
        import gspread  # optional dependency

        self.gc = gspread.service_account(filename=env("GOOGLE_APPLICATION_CREDENTIALS"))
        self.sheet = self.gc.open_by_key(env("GOOGLE_SHEETS_SPREADSHEET_ID"))

    def _tab(self, title: str, rows: int, cols: int):
        import gspread

        try:
            ws = self.sheet.worksheet(title)
            ws.clear()
            return ws
        except gspread.WorksheetNotFound:
            return self.sheet.add_worksheet(title=title, rows=max(rows, 10), cols=max(cols, 5))

    def write(self, week_start: date, tables: dict[str, pd.DataFrame]) -> str:
        for name, df in tables.items():
            clean = _clean(df)
            values = [list(clean.columns)] + clean.values.tolist()
            ws = self._tab(name, len(values) + 1, len(clean.columns))
            ws.update(values, "A1")
        return self.sheet.url


class BigQueryStore:
    """BigQuery tables in BIGQUERY_DATASET (project.dataset). Re-runs replace that week."""

    name = "bigquery"
    REQUIRED_ENV = ("BIGQUERY_DATASET",)

    def __init__(self):
        from google.cloud import bigquery  # optional dependency

        self.bq = bigquery
        self.client = bigquery.Client()
        self.dataset = env("BIGQUERY_DATASET")

    def write(self, week_start: date, tables: dict[str, pd.DataFrame]) -> str:
        for name, df in tables.items():
            table = f"{self.dataset}.paid_media_{name}"
            df = df.copy()
            df["report_week_start"] = week_start
            # Delete any earlier load of this report week so re-runs don't double count.
            try:
                self.client.query(
                    f"DELETE FROM `{table}` WHERE report_week_start = @w",
                    job_config=self.bq.QueryJobConfig(
                        query_parameters=[self.bq.ScalarQueryParameter("w", "DATE", week_start)]
                    ),
                ).result()
            except Exception:  # table doesn't exist yet on first run
                pass
            job = self.client.load_table_from_dataframe(
                df, table, job_config=self.bq.LoadJobConfig(write_disposition="WRITE_APPEND")
            )
            job.result()
        return self.dataset


def build_store(settings: Settings, force_local: bool):
    kind = settings.store
    if not force_local:
        if kind == "sheets" and has_env(*SheetsStore.REQUIRED_ENV):
            return SheetsStore()
        if kind == "bigquery" and has_env(*BigQueryStore.REQUIRED_ENV):
            return BigQueryStore()
        if kind != "csv":
            log.warning("store %s: no credentials found, writing CSVs locally", kind)
    return CsvStore(settings.output_dir)
