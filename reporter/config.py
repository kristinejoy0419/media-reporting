"""Loads settings.yaml, budgets.yaml and environment variables into one object."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


@dataclass
class Settings:
    raw: dict[str, Any]
    budgets: dict[str, dict[str, float]]
    output_dir: Path = field(default_factory=lambda: ROOT / "output")

    # Convenience accessors -------------------------------------------------
    @property
    def sources(self) -> dict[str, bool]:
        return self.raw.get("sources", {})

    @property
    def crm(self) -> str:
        return self.raw.get("crm", "mock")

    @property
    def store(self) -> str:
        return self.raw.get("store", "csv")

    @property
    def delivery(self) -> str:
        return self.raw.get("delivery", "file")

    @property
    def baseline_weeks(self) -> int:
        return int(self.raw.get("baseline_weeks", 6))

    @property
    def rules(self) -> dict[str, float]:
        return self.raw.get("rules", {})

    @property
    def llm(self) -> dict[str, Any]:
        return self.raw.get("llm", {})

    @property
    def report(self) -> dict[str, Any]:
        return self.raw.get("report", {})

    @property
    def attribution(self) -> dict[str, Any]:
        return self.raw.get("attribution", {})

    @property
    def require_live(self) -> bool:
        """Scheduled runs set this so a missing credential fails the run instead of using sample data."""
        return bool(self.raw.get("require_live", False))

    @property
    def reporting(self) -> dict[str, Any]:
        """Reporting time zone, currency and exchange rates."""
        return {"timezone": "UTC", "currency": "USD", "fx_rates": {}, **self.raw.get("reporting", {})}

    @property
    def project(self) -> str:
        """The project this run reports on ('' = every campaign)."""
        return str(self.raw.get("project") or "")

    @property
    def filters(self) -> dict[str, list[str]]:
        """Which UTMs to pull (the dashboard's "UTMs to pull" panel). Empty list = everything."""
        f = self.raw.get("filters", {}) or {}
        return {k: [str(v) for v in (f.get(k) or [])] for k in ("utm_source", "utm_medium", "utm_campaign_contains")}

    @property
    def pipeline(self) -> dict[str, Any]:
        return {"window_weeks": 4, "baseline_windows": 3, "drop_pct": 0.40, "min_opportunities": 4,
                **self.raw.get("pipeline", {})}

    @property
    def checks(self) -> dict[str, Any]:
        return {"block_on_fail": True, "spend_tolerance_pct": 0.02, "max_unmatched_pipeline_pct": 0.20,
                **self.raw.get("checks", {})}

    def owner_for(self, platform: str, campaign: str) -> str:
        owners = self.raw.get("owners", {}) or {}
        return owners.get(f"{platform}:{campaign}") or owners.get(platform) or owners.get("default") or ""

    def budget_for(self, platform: str, campaign: str) -> float | None:
        value = self.budgets.get(platform, {}).get(campaign)
        return float(value) if value is not None else None


def env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def has_env(*names: str) -> bool:
    return all(env(n) for n in names)


def load_env_file(path: Path) -> None:
    """Load NAME=value lines from .env, filling any variable that is unset or blank.

    In GitHub Actions the workflow writes the REPORTING_ENV secret to .env, and
    unset individual secrets arrive as empty strings, so a plain
    load_dotenv(override=False) would leave them blank. A non-empty individual
    secret still wins over the file.
    """
    if not path.exists():
        return
    for key, value in dotenv_values(path).items():
        if value and not env(key):
            os.environ[key] = value


def load_settings(
    settings_path: Path | None = None, budgets_path: Path | None = None
) -> Settings:
    load_env_file(ROOT / ".env")
    settings_path = settings_path or CONFIG_DIR / "settings.yaml"
    budgets_path = budgets_path or CONFIG_DIR / "budgets.yaml"
    raw = yaml.safe_load(settings_path.read_text()) or {}
    budgets = yaml.safe_load(budgets_path.read_text()) if budgets_path.exists() else {}
    return Settings(raw=raw, budgets=budgets or {})


def project_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "project"


def apply_project(settings: "Settings", name: str) -> dict:
    """Scope a run to one project: its utm_campaign codes become the campaign filter,
    the report is titled with it, and local files go to output/projects/<slug>/ so each
    project keeps its own history. Projects are listed under `projects:` in settings.yaml,
    using the same utm_campaign codes as the project in the dashboard's Planning tab."""
    projects = settings.raw.get("projects") or []
    match = next((p for p in projects if str(p.get("name", "")).strip().lower() == name.strip().lower()), None)
    if match is None:
        names = ", ".join(str(p.get("name")) for p in projects) or "none set"
        raise KeyError(f"No project named '{name}' in settings.yaml projects ({names})")
    codes = [str(c) for c in (match.get("utm_campaign") or [])]
    if not codes:
        raise KeyError(f"Project '{match['name']}' has no utm_campaign codes in settings.yaml")
    settings.raw["project"] = str(match["name"])
    settings.raw.setdefault("filters", {})["utm_campaign_contains"] = codes
    settings.output_dir = settings.output_dir / "projects" / project_slug(str(match["name"]))
    return match
