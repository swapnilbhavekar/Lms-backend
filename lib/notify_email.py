"""Transactional LMS emails (Get Your LMS) through the existing Emergent managed email sender (emailer.send_email).

- Recipients are looked up server-side by user id within the caller's organization (never an address from the browser);
  suspended accounts and users without an email are skipped.
- Sending runs in the background after the LMS operation has been saved: an email failure is logged (event key + reason
  only, never credentials) and never undoes the operation.
- Every event has a deterministic idempotency key, so a retried/repeated request can't produce a second email.
"""
import asyncio
import logging
from html import escape

from fastapi import HTTPException, Request

from emailer import send_email
from lib.db import db

logger = logging.getLogger(__name__)
BRAND = "Get Your LMS"
_pending: set[asyncio.Task] = set()  # keep references so background sends aren't garbage-collected


def app_url(request: Request | None, path: str) -> str | None:
    """Link into the app on the same https origin the request came from (no link when the origin is unknown)."""
    origin = (request.headers.get("origin") or "") if request else ""
    return f"{origin.rstrip('/')}{path}" if origin.startswith("https://") else None


def _html(name: str, heading: str, intro: str, details: list[tuple[str, str]], cta_label: str, url: str | None) -> str:
    rows = "".join(
        f'<tr><td style="padding:6px 0;color:#64748b;font-size:13px;width:38%;vertical-align:top">{escape(k)}</td>'
        f'<td style="padding:6px 0;color:#0f172a;font-size:14px;font-weight:600">{escape(v)}</td></tr>'
        for k, v in details if v)
    button = (f'<p style="margin:24px 0 8px"><a href="{escape(url)}" style="display:inline-block;background:#0f172a;color:#ffffff;'
              f'padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:bold;font-size:14px">{escape(cta_label)}</a></p>') if url \
        else f'<p style="margin:24px 0 8px;color:#334155;font-size:14px">Sign in to {BRAND} to see the details.</p>'
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9;padding:24px 12px">'
        '<tr><td align="center"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;background:#ffffff;border-radius:12px;border:1px solid #e2e8f0;font-family:Arial,Helvetica,sans-serif">'
        f'<tr><td style="padding:20px 24px;border-bottom:1px solid #e2e8f0;font-size:16px;font-weight:bold;color:#0f172a">{BRAND}</td></tr>'
        f'<tr><td style="padding:24px">'
        f'<h1 style="margin:0 0 12px;font-size:20px;line-height:1.3;color:#0f172a">{escape(heading)}</h1>'
        f'<p style="margin:0 0 6px;color:#334155;font-size:14px;line-height:1.6">Hi {escape(name or "there")},</p>'
        f'<p style="margin:0 0 16px;color:#334155;font-size:14px;line-height:1.6">{escape(intro)}</p>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>{button}'
        f'</td></tr><tr><td style="padding:16px 24px;border-top:1px solid #e2e8f0;color:#94a3b8;font-size:12px;line-height:1.5">'
        f'You received this email because of activity on your {BRAND} account.</td></tr></table></td></tr></table>')


async def _send(to: str, subject: str, html: str, key: str):
    try:
        await send_email(to=[to], subject=subject, html=html, idempotency_key=key)
    except HTTPException as exc:
        logger.warning("LMS email not sent [%s]: %s", key, exc.detail)
    except Exception as exc:  # network etc. — log the type only
        logger.warning("LMS email not sent [%s]: %s", key, type(exc).__name__)


async def notify_user(org: dict, user_id: str, *, key: str, subject: str, heading: str, intro: str,
                      details: list[tuple[str, str]], cta_label: str, url: str | None) -> None:
    """Queue one email to `user_id` (org-scoped server lookup). Returns immediately; never raises."""
    try:
        user = await db.users.find_one({**org, "id": user_id, "status": {"$ne": "Suspended"}}, {"_id": 0, "email": 1, "name": 1})
        if not user or not user.get("email"):
            return
        task = asyncio.create_task(_send(user["email"], subject, _html(user.get("name", ""), heading, intro, details, cta_label, url), key))
        _pending.add(task)
        task.add_done_callback(_pending.discard)
    except Exception as exc:
        logger.warning("LMS email not queued [%s]: %s", key, type(exc).__name__)
