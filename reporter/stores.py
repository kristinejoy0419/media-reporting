"""Where the combined data lands: local CSV, Google Sheets, or BigQuery.

Each store receives the same tables:
  daily       one row per campaign per day (ads + CRM side by side)
  periods     the report period and comparison periods, per campaign
  scorecard   report period per campaign, with baseline and pacing next to actuals
  flags       what the rules engine flagged
  report_log  one row per run: period, sources, run health, flags and the summary text
  incidents   every problem in every run: what broke, whether the run recovered on its own (retry, rewrite), how to fix it

History is kept: every store tags rows with `report_period_start` and replaces
only that period on a re-run, so earlier reports stay queryable (what did the
report say three weeks ago, and what was it based on?).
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


APPEND_ONLY = {"report_log", "incidents"}   # tables that keep every run, not one copy per period


def _tag(df: pd.DataFrame, period_start: date) -> pd.DataFrame:
    out = df.copy()
    out["report_period_start"] = period_start
    return out


class CsvStore:
    """Local files: one folder per report period, plus a running report_log.csv."""

    name = "csv"

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir

    def write(self, week_start: date, tables: dict[str, pd.DataFrame]) -> str:
        folder = self.out_dir / week_start.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        for name, df in tables.items():
            if name in APPEND_ONLY:
                path = self.out_dir / f"{name}.csv"
                _tag(df, week_start).to_csv(path, mode="a", header=not path.exists(), index=False)
            else:
                df.to_csv(folder / f"{name}.csv", index=False)
        return str(folder)


class SheetsStore:
    """Google Sheets via a service account (share the sheet with its email).

    One tab per table. Rows from earlier periods are kept; a re-run of the same
    period replaces only that period's rows.
    """

    name = "sheets"
    REQUIRED_ENV = ("GOOGLE_SHEETS_SPREADSHEET_ID", "GOOGLE_APPLICATION_CREDENTIALS")

    def __init__(self):
        import gspread  # optional dependency

        self.gc = gspread.service_account(filename=env("GOOGLE_APPLICATION_CREDENTIALS"))
        self.sheet = self.gc.open_by_key(env("GOOGLE_SHEETS_SPREADSHEET_ID"))

    def _tab(self, title: str, rows: int, cols: int):
        import gspread

        try:
            return self.sheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return self.sheet.add_worksheet(title=title, rows=max(rows, 10), cols=max(cols, 5))

    def write(self, week_start: date, tables: dict[str, pd.DataFrame]) -> str:
        for name, df in tables.items():
            new = _clean(_tag(df, week_start))
            ws = self._tab(name, len(new) + 1, len(new.columns))
            existing = pd.DataFrame(ws.get_all_records())
            if not existing.empty and name not in APPEND_ONLY and "report_period_start" in existing.columns:
                # A re-run replaces only its own period and project ('' = the all-campaigns report)
                same = existing["report_period_start"].astype(str) == week_start.isoformat()
                proj = str(new["project"].iloc[0]) if "project" in new.columns and len(new) else ""
                theirs = existing["project"].astype(str) if "project" in existing.columns else pd.Series("", index=existing.index)
                existing = existing[~(same & (theirs.fillna("") == proj))]
            combined = pd.concat([existing, new], ignore_index=True) if not existing.empty else new
            combined = combined.astype(object).where(combined.notna(), "")
            values = [list(combined.columns)] + combined.values.tolist()
            ws.clear()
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
            df = _tag(df, week_start)
            if name in APPEND_ONLY:
                self.client.load_table_from_dataframe(
                    df, table, job_config=self.bq.LoadJobConfig(write_disposition="WRITE_APPEND")
                ).result()
                continue
            # Delete any earlier load of this report period so re-runs don't double count.
            try:
                proj = str(df["project"].iloc[0]) if "project" in df.columns and len(df) else ""
                where = "report_period_start = @w" + (" AND project = @p" if proj else "")
                params = [self.bq.ScalarQueryParameter("w", "DATE", week_start)]
                if proj:
                    params.append(self.bq.ScalarQueryParameter("p", "STRING", proj))
                self.client.query(
                    f"DELETE FROM `{table}` WHERE {where}",
                    job_config=self.bq.QueryJobConfig(query_parameters=params),
                ).result()
            except Exception:  # table doesn't exist yet on first run
                pass
            job = self.client.load_table_from_dataframe(
                df, table, job_config=self.bq.LoadJobConfig(
                    write_disposition="WRITE_APPEND",
                    schema_update_options=[self.bq.SchemaUpdateOption.ALLOW_FIELD_ADDITION]),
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
            if settings.require_live:
                raise RuntimeError(f"store {kind}: no credentials found and this run requires live data")
            log.warning("store %s: no credentials found, writing CSVs locally", kind)
    return CsvStore(settings.output_dir)
