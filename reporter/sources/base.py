"""Interfaces every connector implements."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

import pandas as pd


class AdSource(ABC):
    """An ad platform. Returns daily campaign rows matching schema.AD_COLUMNS."""

    platform: str
    mode: str = "live"

    @abstractmethod
    def fetch_daily(self, start: date, end: date) -> pd.DataFrame: ...


class CrmSource(ABC):
    """A CRM. Returns daily pipeline rows matching schema.CRM_COLUMNS."""

    name: str
    mode: str = "live"

    @abstractmethod
    def fetch_daily(self, start: date, end: date) -> pd.DataFrame: ...
