"""Keeps one GitHub issue open while the weekly report needs a person.

Run by the scheduled workflow after every report (`python -m reporter health-issue`):
  * needs attention / failed: open the "Weekly report needs attention" issue,
    or comment on it if it's already open, with each open incident and how to fix it
  * healthy / self-fixed: if that issue is open, comment that the latest run
    was clean and close it

So the Issues tab always answers "is anything broken right now, and what?".
Uses GITHUB_TOKEN and GITHUB_REPOSITORY, which Actions provides.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import requests

LABEL = "report-health"
TITLE = "Weekly report needs attention"
API = "https://api.github.com"


def body_for(health: dict, run_url: str) -> str:
    if not health:
        return (f"The report crashed before it could record its health (for example, installing "
                f"dependencies failed).\n\nLogs: {run_url}")
    lines = [f"**{health.get('title') or 'Report'}**: {health['summary']}", f"Period: {health.get('period', '')}", ""]
    open_ = [i for i in health.get("incidents", []) if i["status"] == "needs attention"]
    fixed = [i for i in health.get("incidents", []) if i["status"] == "self-fixed"]
    if open_:
        lines += ["### Needs a person", "| Step | Source | What happened | How to fix |", "|---|---|---|---|"]
        lines += [f"| {i['step']} | {i['source']} | {i['what']} | {i['how_to_fix']} |" for i in open_]
    if fixed:
        lines += ["", "### Recovered in the run (no action needed)", *[f"- {i['source']} ({i['step']}): {i['what']}. {i['auto_fix']}." for i in fixed]]
    lines += ["", f"Logs and draft: {run_url}",
              "", "This issue closes on its own after the next clean run."]
    return "\n".join(lines)


def sync(health_path: Path, run_url: str, session: requests.Session | None = None) -> str:
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    http = session or requests.Session()
    http.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    health = json.loads(health_path.read_text()) if health_path.exists() else {}
    state = health.get("state", "failed")

    resp = http.get(f"{API}/repos/{repo}/issues", params={"labels": LABEL, "state": "open"}, timeout=30)
    resp.raise_for_status()
    existing = resp.json()[0] if resp.json() else None

    if state in ("needs attention", "failed"):
        body = body_for(health, run_url)
        if existing:
            http.post(f"{API}/repos/{repo}/issues/{existing['number']}/comments", json={"body": body}, timeout=30).raise_for_status()
            return f"commented on #{existing['number']}"
        r = http.post(f"{API}/repos/{repo}/issues", json={"title": TITLE, "body": body, "labels": [LABEL]}, timeout=30)
        r.raise_for_status()
        return f"opened #{r.json()['number']}"
    if existing:
        note = f"Latest run was {health.get('summary', state)}. Closing. Logs: {run_url}"
        http.post(f"{API}/repos/{repo}/issues/{existing['number']}/comments", json={"body": note}, timeout=30).raise_for_status()
        http.patch(f"{API}/repos/{repo}/issues/{existing['number']}", json={"state": "closed"}, timeout=30).raise_for_status()
        return f"closed #{existing['number']}"
    return "nothing to do"
