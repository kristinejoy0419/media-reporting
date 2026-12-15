"""Interfaces every connector implements."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

import pandas as pd


class AdSource(ABC):
    """An ad platform. Returns daily campaign rows matching schema.AD_COLUMNS.

    After `fetch_daily`, a live source also knows its account's `currency` and
    `timezone`, and whether conversions are dated by click or by conversion
    (`conversion_basis`), so the pipeline can align and caveat them.
    """

    platform: str
    mode: str = "live"
    currency: str | None = None
    timezone: str | None = None
    conversion_basis: str = "conversion_date"   # conversion_date | click_date

    def check(self) -> list[str]:
        """Cheap pre-flight call: confirm the token works and warn before it expires.

        Returns warnings. Raises if the source can't be used at all.
        """
        return []

    @abstractmethod
    def fetch_daily(self, start: date, end: date) -> pd.DataFrame: ...

    def fetch_account_total(self, start: date, end: date) -> float | None:
        """Account-level spend for the range, straight from the platform.

        Used to reconcile against the sum of campaign rows. None = not available.
        """
        return None

    def fetch_ad_urls(self) -> list[dict]:
        """Every live or paused ad with its landing page URL, for the UTM audit.

        Rows have the keys in utm_audit.AD_COLUMNS: platform, campaign_id,
        campaign_name, group_name, ad_id, ad_name, status, url, and the
        tracking `suffix` the platform adds to it (with `suffix_level`, where
        it was set).
        """
        raise NotImplementedError(f"{self.platform} can't list ad URLs yet")

    def tracking_checks(self) -> list[dict]:
        """Account-level tracking setup, e.g. Google auto-tagging or when the Meta Pixel last fired.

        Rows: {"platform", "check", "ok", "detail"}. Empty when the platform has nothing to check.
        """
        return []


class CrmSource(ABC):
    """A CRM. Returns daily pipeline rows matching schema.CRM_COLUMNS."""

    name: str
    mode: str = "live"

    def check(self) -> list[str]:
        return []

    @abstractmethod
    def fetch_daily(self, start: date, end: date) -> pd.DataFrame: ...
