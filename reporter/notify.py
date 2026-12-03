"""Slack alerts: "draft ready" when a run works, and what broke when it doesn't.

Uses an incoming webhook (SLACK_WEBHOOK_URL). Without one, alerts are logged only.
"""
from __future__ import annotations

import logging

import requests

from .config import Settings, env

log = logging.getLogger(__name__)


def send(settings: Settings, text: str, kind: str = "success") -> bool:
    cfg = settings.raw.get("notify", {}) or {}
    if not cfg.get(f"on_{kind}", True):
        return False
    url = env("SLACK_WEBHOOK_URL")
    if not url:
        log.info("No SLACK_WEBHOOK_URL; alert not sent: %s", text)
        return False
    try:
        resp = requests.post(url, json={"text": text}, timeout=15)
        resp.raise_for_status()
        return True
    except requests.RequestException:
        log.exception("Slack alert failed")
        return False


def _health_lines(health) -> list[str]:
    if health is None or health.state == "healthy":
        return []
    lines = [f"Run health: {health.summary_line()}"]
    for i in health.open_incidents[:5]:
        lines.append(f"• {i.source}: {i.what} → {i.how_to_fix}")
    return lines


def draft_ready_text(title: str, headline: str, n_flags: int, delivery: dict, notes: list[str], health=None) -> str:
    where = (
        "A Gmail draft is waiting for review."
        if delivery.get("gmail_draft_id")
        else "Draft saved: " + ", ".join(delivery.get("files", [])[:1])
    )
    lines = [f":bar_chart: *{title}* is ready for review. {n_flags} flag(s).", headline.strip(), where]
    if notes:
        lines.append("Data notes: " + "; ".join(notes[:5]))
    lines += _health_lines(health)
    return "\n".join(line for line in lines if line)


def failure_text(title: str, error: str, health=None) -> str:
    lines = [f":rotating_light: *{title}* did not run: {error}", "No draft was created."]
    lines += _health_lines(health)
    lines.append("Fix the issue and re-run the workflow.")
    return "\n".join(lines)
