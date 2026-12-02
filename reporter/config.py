"""Loads settings.yaml, budgets.yaml and environment variables into one object."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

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

    def budget_for(self, platform: str, campaign: str) -> float | None:
        value = self.budgets.get(platform, {}).get(campaign)
        return float(value) if value is not None else None


def env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def has_env(*names: str) -> bool:
    return all(env(n) for n in names)


def load_settings(
    settings_path: Path | None = None, budgets_path: Path | None = None
) -> Settings:
    load_dotenv(ROOT / ".env")
    settings_path = settings_path or CONFIG_DIR / "settings.yaml"
    budgets_path = budgets_path or CONFIG_DIR / "budgets.yaml"
    raw = yaml.safe_load(settings_path.read_text()) or {}
    budgets = yaml.safe_load(budgets_path.read_text()) if budgets_path.exists() else {}
    return Settings(raw=raw, budgets=budgets or {})
