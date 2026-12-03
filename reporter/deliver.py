"""Saves the draft for human review. Nothing is ever sent automatically."""
from __future__ import annotations

import base64
import logging
from email.message import EmailMessage
from pathlib import Path

import markdown as md

from .config import Settings, env

log = logging.getLogger(__name__)

HTML_SHELL = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
 body {{ font-family: -apple-system, Segoe UI, Roboto, sans-serif; max-width: 760px; margin: 24px auto; padding: 0 16px; color: #1f2328; line-height: 1.5; }}
 h1 {{ font-size: 22px; }} h2 {{ font-size: 17px; margin-top: 24px; border-bottom: 1px solid #e5e7eb; padding-bottom: 4px; }}
 table {{ border-collapse: collapse; font-size: 13px; }} td, th {{ border: 1px solid #e5e7eb; padding: 4px 8px; text-align: right; }}
 th:first-child, td:first-child {{ text-align: left; }}
</style></head><body>
{body}
</body></html>"""


def render(title: str, summary_md: str, scorecard_md: str, status_md: str = "") -> tuple[str, str]:
    """The draft: data status first (so the reviewer knows what it's based on), then the note and scorecard."""
    status = f"{status_md}\n\n" if status_md else ""
    full_md = f"# {title}\n\n{status}{summary_md}\n\n## Campaign scorecard\n\n{scorecard_md}\n"
    html = HTML_SHELL.format(title=title, body=md.markdown(full_md, extensions=["tables"]))
    return full_md, html


def save_files(folder: Path, full_md: str, html: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / "report_draft.md", folder / "report_draft.html"]
    paths[0].write_text(full_md)
    paths[1].write_text(html)
    return paths


def create_gmail_draft(subject: str, html: str, plain: str, recipients: list[str]) -> str:
    """Create a Gmail draft with the Gmail API (OAuth user token, gmail.compose scope)."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(
        env("GMAIL_TOKEN_FILE") or "token.json", ["https://www.googleapis.com/auth/gmail.compose"]
    )
    msg = EmailMessage()
    msg["Subject"] = subject
    if recipients:
        msg["To"] = ", ".join(recipients)
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    service = build("gmail", "v1", credentials=creds)
    draft = service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
    return draft["id"]


def deliver(settings: Settings, folder: Path, title: str, full_md: str, html: str, force_local: bool) -> dict:
    files = save_files(folder, full_md, html)
    result = {"files": [str(p) for p in files], "gmail_draft_id": None}
    token = Path(env("GMAIL_TOKEN_FILE") or "token.json")
    if settings.delivery == "gmail" and not force_local:
        if token.exists():
            result["gmail_draft_id"] = create_gmail_draft(
                title, html, full_md, settings.report.get("recipients", [])
            )
        else:
            log.warning("delivery gmail: %s not found, draft saved to files only", token)
    return result
