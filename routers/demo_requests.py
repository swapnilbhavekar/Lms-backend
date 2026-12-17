"""Book a Demo requests from the public marketing site → stored in `demo_requests` and emailed to the sales team.

Public, unauthenticated route. Recipients come only from server config (DEMO_REQUEST_RECIPIENTS), the subject and body
from a fixed server-side template with every value HTML-escaped — callers can't choose recipients or markup (no open
relay). Light per-IP rate limit. Email via Emergent managed email (Resend), see send_email() below.
"""
import ipaddress
import logging
import os
import re
import time
from collections import defaultdict, deque
from html import escape
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from lib.auth import new_id, now_iso
from lib.db import db

load_dotenv()
logger = logging.getLogger(__name__)
router = APIRouter(tags=["demo-requests"])

# Emergent managed email proxy — a constant on purpose (survives deployment).
EMAIL_BASE_URL = "https://integrations.emergentagent.com"
EMAIL_KEY = os.environ.get("EMERGENT_EMAIL_KEY", "")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "")
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO")
RECIPIENTS = [e.strip() for e in os.environ.get("DEMO_REQUEST_RECIPIENTS", "").split(",") if e.strip()]

# ---------------------------------------------------------------- guardrail gate (from the managed-email playbook)
_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "is.gd", "cutt.ly", "goo.gl", "rebrand.ly")
_CRED_ASK = ("reply with your password", "reply with the code", "send your password", "cvv",
             "send us your password", "enter your password below", "confirm your card number",
             "your full card number", "seed phrase", "recovery phrase", "verify your card",
             "social security number", "confirm your bank details")
_HOSTISH = re.compile(r"\b(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.I)


def _host_ok(host: str) -> bool:
    if not host or "xn--" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not any(host == s or host.endswith("." + s) for s in _SHORTENERS)


def _same_site(shown: str, real: str) -> bool:
    return shown == real or real.endswith("." + shown) or shown.endswith("." + real)


class _EmailScan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.urls, self.anchors = set(), [], []
        self._href, self._text = None, []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag.lower())
        self.urls += [v for k, v in attrs if k.lower() in ("href", "src") and v]
        if tag.lower() == "a":
            self._href = dict((k.lower(), v) for k, v in attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._text)))
            self._href, self._text = None, []


def _assert_safe_email(subject: str, html: str) -> None:
    scan = _EmailScan()
    scan.feed(html)
    if scan.tags & {"form", "input", "textarea", "select"}:
        raise ValueError("No forms or input fields in email (G2)")
    body = f"{subject}\n{html}".lower()
    for p in _CRED_ASK:
        if p in body:
            raise ValueError(f"Email asks the recipient for credentials: {p!r} (G2)")
    for url in scan.urls:
        low = url.strip().lower()
        if low.startswith(("mailto:", "tel:", "cid:", "#")):
            continue
        if not low.startswith("https://"):
            raise ValueError(f"Email links/assets must be absolute https: {url!r} (G3)")
        host = urlparse(low).hostname or ""
        if not _host_ok(host) or urlparse(low).username is not None:
            raise ValueError(f"Shortened, numeric-host or credential-bearing URL: {url!r} (G3)")
    for href, text in scan.anchors:
        real = urlparse(href.strip().lower()).hostname or ""
        if not real:
            continue
        for m in _HOSTISH.finditer(text):
            if not _same_site(m.group(1).lower(), real):
                raise ValueError(f"Anchor text {m.group(1)!r} ≠ real link host {real!r} (G3)")


async def send_email(*, to: list[str], subject: str, html: str) -> str | None:
    _assert_safe_email(subject, html)
    payload = {"to": to, "subject": subject, "html": html, "from_name": EMAIL_FROM_NAME}
    if EMAIL_REPLY_TO:
        payload["contact_email"] = EMAIL_REPLY_TO
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(f"{EMAIL_BASE_URL}/api/v1/email/send", headers={"X-Email-Key": EMAIL_KEY}, json=payload)
        resp.raise_for_status()
        return resp.json().get("id")
    except httpx.HTTPStatusError as e:
        try:
            code = e.response.json().get("code", "")
        except ValueError:
            code = ""
        if code in ("insufficient_credits", "integration_disabled", "daily_limit_reached"):
            logger.warning(f"Email paused: {code} ({e.response.status_code}): {e.response.json().get('message', '')}")
            raise HTTPException(status_code=503, detail="Email is temporarily unavailable")
        logger.error(f"Email send failed: {e.response.status_code} {e.response.text}")
        raise HTTPException(status_code=502, detail="Failed to send email")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Email send error: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to send email")


# ---------------------------------------------------------------- route
class DemoRequestIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=200, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
    phone: str = Field(min_length=7, max_length=20, pattern=r"^\+?[0-9 ()-]{7,20}$")
    organization: str = Field(min_length=2, max_length=200)
    orgType: Literal["Corporate", "Pharma", "Training Institute"]
    size: Literal["1–50", "51–200", "201–500", "501–1,000", "1,000+"]
    message: str = Field(default="", max_length=2000)
    source: str = Field(default="", max_length=60)

    @field_validator("name", "email", "phone", "organization", "message")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class DemoRequestOut(BaseModel):
    ok: bool
    id: str


_hits: dict[str, deque] = defaultdict(deque)
RATE_LIMIT, RATE_WINDOW = 5, 3600  # per IP per hour


def _rate_limit(ip: str) -> None:
    now, q = time.time(), _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many requests. Please try again later.")
    q.append(now)


def _template(r: DemoRequestIn, at: str) -> tuple[str, str]:
    rows = [("Name", r.name), ("Work email", r.email), ("Phone", r.phone), ("Organization", r.organization),
            ("Organization type", r.orgType), ("Employees / students", r.size), ("Message", r.message or "—"), ("Submitted", at)]
    cells = "".join(f'<tr><td style="padding:6px 12px 6px 0;color:#64748b;vertical-align:top;white-space:nowrap">{escape(k)}</td>'
                    f'<td style="padding:6px 0;color:#0f172a;white-space:pre-wrap">{escape(v)}</td></tr>' for k, v in rows)
    subject = f"New demo request: {r.organization} ({r.orgType})"
    html = (f'<table role="presentation" width="100%"><tr><td style="padding:24px;font-family:Arial,sans-serif;font-size:14px">'
            f'<p style="font-size:16px;font-weight:bold;color:#0f172a">New Book a Demo request</p>'
            f'<table role="presentation" cellpadding="0" cellspacing="0">{cells}</table>'
            f'<p style="font-size:12px;color:#888;margin-top:20px">Sent by {escape(EMAIL_FROM_NAME)} from the Book a Demo form.</p>'
            f'</td></tr></table>')
    return subject, html


@router.post("/demo-requests", response_model=DemoRequestOut, status_code=201)
async def create_demo_request(body: DemoRequestIn, request: Request):
    _rate_limit(request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip())
    if not (EMAIL_KEY and EMAIL_FROM_NAME and RECIPIENTS):
        logger.error("Demo request email not configured (EMERGENT_EMAIL_KEY / EMAIL_FROM_NAME / DEMO_REQUEST_RECIPIENTS)")
        raise HTTPException(status_code=503, detail="The demo request service isn't configured yet.")
    rid, at = new_id("demo"), now_iso()
    await db.demo_requests.insert_one({"id": rid, **body.model_dump(), "created_at": at, "emailStatus": "pending"})
    subject, html = _template(body, at)
    try:
        email_id = await send_email(to=RECIPIENTS, subject=subject, html=html)
    except HTTPException:
        await db.demo_requests.update_one({"id": rid}, {"$set": {"emailStatus": "failed"}})
        raise
    await db.demo_requests.update_one({"id": rid}, {"$set": {"emailStatus": "sent", "emailId": email_id, "recipients": RECIPIENTS}})
    return {"ok": True, "id": rid}
