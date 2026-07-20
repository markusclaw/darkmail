#!/usr/bin/env python3
"""DarkMail MCP server — lets an AI agent (e.g. Markus) manage the inbox.

It's a thin wrapper over DarkMail's local REST API (http://127.0.0.1:8025).
Run DarkMail first, then point your MCP client at this script.

Config (env):
  DARKMAIL_URL      default http://127.0.0.1:8025
  DARKMAIL_API_KEY  the key shown in DarkMail → Settings → Agent access
                    (or read automatically from the app data dir if present)

Install deps:  pip install "mcp[cli]" httpx
Run:           DARKMAIL_API_KEY=dm_xxx python3 darkmail_mcp.py
"""

import os
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ.get("DARKMAIL_URL", "http://127.0.0.1:8025").rstrip("/")


def _api_key():
    k = os.environ.get("DARKMAIL_API_KEY")
    if k:
        return k
    # fall back to the key file the app writes
    kf = Path.home() / "Library" / "Application Support" / "DarkMail" / "api_key.txt"
    if kf.exists():
        return kf.read_text().strip()
    return ""


def _headers():
    return {"X-API-Key": _api_key()}


mcp = FastMCP("darkmail")


def _get(path, **params):
    r = httpx.get(BASE + path, params=params, headers=_headers(), timeout=300)
    r.raise_for_status()
    return r.json()


def _post(path, json=None):
    r = httpx.post(BASE + path, json=json or {}, headers=_headers(), timeout=300)
    r.raise_for_status()
    return r.json()


@mcp.tool()
def check_inbox() -> dict:
    """Overview of the mailbox: totals, how many need attention, and today's count."""
    return _get("/api/v1/summary")


@mcp.tool()
def get_today() -> dict:
    """List the emails that arrived today."""
    return _get("/api/v1/emails", since="today", limit=50)


@mcp.tool()
def list_emails(since: str = "", sender: str = "", bucket: str = "",
                search: str = "", limit: int = 30) -> dict:
    """List/search emails. since=YYYY-MM-DD or 'today'; bucket=needs_you|pending|auto_trashed;
    sender=name/address substring; search=free text."""
    params = {"limit": limit}
    if since: params["since"] = since
    if sender: params["sender"] = sender
    if bucket: params["bucket"] = bucket
    if search: params["search"] = search
    return _get("/api/v1/emails", **params)


@mcp.tool()
def read_email(email_id: int) -> dict:
    """Read the full body, sender, and attachments of one email by id."""
    return _get(f"/api/v1/emails/{email_id}")


@mcp.tool()
def sync_now() -> dict:
    """Fetch new mail from the server right now and triage it."""
    return _post("/api/v1/sync")


@mcp.tool()
def send_email(to: str, subject: str, body: str, account_id: str = "") -> dict:
    """Send a new email from the user's account."""
    return _post("/api/v1/send",
                 {"to": to, "subject": subject, "body": body, "account_id": account_id})


@mcp.tool()
def reply_to(email_id: int, body: str = "", instruction: str = "") -> dict:
    """Reply to an email. Provide `body` to send verbatim, or `instruction`
    to have DarkMail's AI draft the reply and send it."""
    return _post(f"/api/v1/emails/{email_id}/reply",
                 {"body": body, "instruction": instruction})


@mcp.tool()
def trash_email(email_id: int) -> dict:
    """Move an email to auto-trashed."""
    return _post(f"/api/v1/emails/{email_id}/trash")


@mcp.tool()
def restore_email(email_id: int) -> dict:
    """Restore an auto-trashed email to the inbox."""
    return _post(f"/api/v1/emails/{email_id}/restore")


@mcp.tool()
def triage_now(limit: int = 50) -> dict:
    """Run AI triage over untriaged emails (scores + summaries + buckets)."""
    return _post("/api/v1/triage", {"limit": limit})


if __name__ == "__main__":
    mcp.run()
