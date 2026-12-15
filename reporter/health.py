"""Run health: one place that says whether anything went wrong in a run.

Every problem becomes an Incident with what happened, whether the pipeline
fixed it itself (a retry worked, the template draft stood in), and what a
person should do if it didn't. A run ends in one of four states:

  healthy          nothing went wrong
  self-fixed       something went wrong and the pipeline recovered on its own
  needs attention  a draft was made, but someone should look at an open incident
  failed           no draft; the run stopped

The state and incidents are written to output/run_health.json on every run
(even a failed one), appended to output/incidents.csv, saved to the store's
`incidents` table, shown in the draft and in Slack, and the scheduled workflow
opens a GitHub issue when a run needs attention or fails.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TypeVar

import pandas as pd

log = logging.getLogger(__name__)
T = TypeVar("T")

SELF_FIXED = "self-fixed"
NEEDS_ATTENTION = "needs attention"


@dataclass
class Incident:
    step: str            # preflight | extract | checks | summary | store | delivery | run
    source: str          # google_ads, linkedin, crm:salesforce, claude, ...
    what: str            # what happened
    status: str          # self-fixed | needs attention
    auto_fix: str = ""   # what the pipeline did about it
    how_to_fix: str = "" # what a person should do, if anything
    at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


@dataclass
class RunHealth:
    period: str = ""
    incidents: list[Incident] = field(default_factory=list)
    failed: bool = False

    @property
    def state(self) -> str:
        if self.failed:
            return "failed"
        if any(i.status == NEEDS_ATTENTION for i in self.incidents):
            return NEEDS_ATTENTION
        if self.incidents:
            return SELF_FIXED
        return "healthy"

    @property
    def open_incidents(self) -> list[Incident]:
        return [i for i in self.incidents if i.status == NEEDS_ATTENTION]

    def add(self, step: str, source: str, what: str, status: str = NEEDS_ATTENTION,
            auto_fix: str = "", how_to_fix: str = "") -> Incident:
        inc = Incident(step, source, what, status, auto_fix, how_to_fix or (how_to_fix_for(what) if status == NEEDS_ATTENTION else ""))
        self.incidents.append(inc)
        return inc

    def summary_line(self) -> str:
        if self.state == "healthy":
            return "healthy: nothing went wrong"
        fixed = sum(1 for i in self.incidents if i.status == SELF_FIXED)
        open_ = len(self.open_incidents)
        parts = []
        if fixed:
            parts.append(f"{fixed} problem(s) fixed automatically")
        if open_:
            parts.append(f"{open_} need attention")
        return f"{self.state}: " + ", ".join(parts) if parts else self.state

    def frame(self) -> pd.DataFrame:
        cols = list(Incident.__dataclass_fields__)
        df = pd.DataFrame([asdict(i) for i in self.incidents], columns=cols)
        df.insert(0, "period", self.period)
        df.insert(1, "run_state", self.state)
        return df

    def markdown(self) -> str:
        lines = [f"**Run health**: {self.summary_line()}"]
        for i in self.incidents:
            mark = "✅ recovered in the run" if i.status == SELF_FIXED else "❗ needs attention"
            line = f"  - {mark} · {i.source} ({i.step}): {i.what}"
            if i.auto_fix:
                line += f" Pipeline: {i.auto_fix}."
            if i.how_to_fix:
                line += f" To fix: {i.how_to_fix}"
            lines.append(line)
        return "\n".join(lines)

    def write(self, out_dir: Path, title: str = "") -> Path:
        """run_health.json (latest run, read by the workflow) and incidents.csv (every run)."""
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / "run_health.json"
        path.write_text(json.dumps({
            "title": title, "period": self.period, "state": self.state, "summary": self.summary_line(),
            "incidents": [asdict(i) for i in self.incidents],
        }, indent=2))
        if self.incidents:
            log_path = out_dir / "incidents.csv"
            self.frame().to_csv(log_path, mode="a", header=not log_path.exists(), index=False)
        return path


# Known problems and what a person should do about them.
FIXES = [
    ("no credentials found", "Add the missing credential as a repository secret (see .env.example for the names)."),
    ("401", "The token was rejected: it expired or was revoked. Reconnect the account and update its secret."),
    ("403", "The account doesn't have access: check the token's scopes and that it can see this ad account."),
    ("429", "The platform rate-limited the pull and retries didn't clear it. Re-run the workflow in an hour."),
    ("expired", "Create a new token and update its secret."),
    ("expires in", "Renew the token before it expires and update its secret."),
    ("fx_rates", "Add the missing exchange rate under reporting.fx_rates in config/settings.yaml."),
    ("account total", "Compare the platform UI with the campaign rows; a removed or hidden campaign is the usual cause."),
    ("duplicate", "A connector returned the same campaign-day twice; check the API response or paging."),
    ("no rows", "Check the ad account ID and that campaigns were running; the platform may also be delayed."),
    ("paid identifier", "Check attribution.paid_identifier matches how your team tags paid links."),
    ("matched no ad campaign", "Fix the UTMs on those links, or pass the platform campaign ID in utm_id."),
    ("time zone", "Set the ad account to the reporting time zone if the platform allows it."),
    ("summary", "Nothing to do for this week (the template draft was used); if it repeats, check the Claude API key."),
]


def how_to_fix_for(message: str) -> str:
    low = message.lower()
    for needle, fix in FIXES:
        if needle in low:
            return fix
    return "Open the workflow logs for this run; the error above names the failing step."


def with_retries(fn: Callable[[], T], health: RunHealth, step: str, source: str,
                 attempts: int = 3, base_delay: float = 2.0, sleep: Callable[[float], None] = time.sleep) -> T:
    """Run fn, retrying with backoff. Records a self-fixed incident if a retry worked.

    Re-raises the last error if every attempt fails; the caller records that one.
    """
    errors: list[str] = []
    for attempt in range(1, attempts + 1):
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - every error is worth one retry
            errors.append(f"{type(exc).__name__}: {exc}")
            log.warning("%s %s attempt %d/%d failed: %s", source, step, attempt, attempts, exc)
            if attempt == attempts or not _retryable(exc):
                raise
            sleep(base_delay * 2 ** (attempt - 1))
            continue
        if errors:
            health.add(step, source, f"failed {len(errors)} time(s) first ({errors[-1]})", SELF_FIXED,
                       auto_fix=f"retried and succeeded on attempt {attempt}")
        return result
    raise RuntimeError("unreachable")


def _retryable(exc: Exception) -> bool:
    """Config and data problems won't fix themselves on a retry; network and server errors might."""
    from .sources import MissingCredentials
    from .validate import DataCheckFailed

    if isinstance(exc, (MissingCredentials, DataCheckFailed, ValueError, KeyError, FileNotFoundError)):
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None and 400 <= status < 500 and status not in (408, 429):
        return False
    return True
