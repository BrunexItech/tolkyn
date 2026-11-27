"""Tenant bulk email — compose one message and send it to many contacts
(Leads, CRM customers, or a pasted list) from the workspace's own sending
identity, with {{merge}} fields, the account's daily cap, and paced sends.

Per-recipient audit rows go to `email_sends`; aggregate counts to
`email_campaigns` (the history view).
"""
from __future__ import annotations

import asyncio
import csv
import io
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.base import AsyncSessionLocal
from app.models.customer import Customer
from app.models.email_account import EmailAccount
from app.models.email_campaign import EmailCampaign
from app.models.email_send import EmailSend, EmailSendStatus
from app.models.lead import Lead
from app.models.user import User
from app.services.email_account_service import EmailAccountService
from app.services.email_bounce_service import bounced_set
from app.services.email_sender import render_branded_html, send_email

_GAP_SECONDS = 1.0
_MERGE_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}", re.IGNORECASE)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# CSV import -- same tolerant approach as the Bulk SMS contact importer
# (messaging_service.parse_contacts_csv): works with or without a header
# row, whatever delimiter, extra columns, by scanning for the pattern
# (a valid email address) rather than requiring a specific header name.
_EMAIL_HEADER_HINTS = ("email", "mail")
_NAME_HEADERS = {
    "name", "full name", "fullname", "contact name", "contact person", "customer name",
    "client name", "first name", "firstname", "recipient", "recipient name", "business",
    "business name", "company", "company name",
}
_NAME_HEADER_HINTS = ("name", "business", "company", "client", "customer", "person")
_CSV_MAX_ROWS = 2000  # matches send()'s own per-campaign recipient cap


def parse_email_csv(raw: bytes) -> Dict[str, Any]:
    """Pull {name, email} out of an uploaded CSV."""
    text = raw.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return {"recipients": [], "imported": 0, "skipped": 0, "columns": []}

    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        return {"recipients": [], "imported": 0, "skipped": 0, "columns": []}

    header = [c.strip() for c in rows[0]]
    has_header = not any(_EMAIL_RE.match(c.strip().lower()) for c in header) and any(header)
    data_rows = rows[1:] if has_header else rows

    email_idx: Optional[int] = None
    name_idx: Optional[int] = None
    if has_header:
        low = [h.lower() for h in header]
        for i, h in enumerate(low):
            if email_idx is None and any(k in h for k in _EMAIL_HEADER_HINTS):
                email_idx = i
            if name_idx is None and (h in _NAME_HEADERS or any(k in h for k in _NAME_HEADER_HINTS)):
                name_idx = i
    if email_idx is None:  # scan columns, pick the one with the most valid emails
        hits: Dict[int, int] = {}
        for r in data_rows[:60]:
            for i, c in enumerate(r):
                if _EMAIL_RE.match(c.strip().lower()):
                    hits[i] = hits.get(i, 0) + 1
        if hits:
            email_idx = max(hits, key=hits.get)

    if name_idx is None and email_idx is not None:
        text_hits: Dict[int, int] = {}
        for r in data_rows[:60]:
            for i, c in enumerate(r):
                if i == email_idx:
                    continue
                s = c.strip()
                if s and not _EMAIL_RE.match(s.lower()):
                    text_hits[i] = text_hits.get(i, 0) + 1
        if text_hits:
            name_idx = max(text_hits, key=text_hits.get)

    recipients: List[Dict[str, Any]] = []
    seen: set = set()
    imported = skipped = 0
    for r in data_rows:
        email = None
        if email_idx is not None and email_idx < len(r):
            candidate = r[email_idx].strip().lower()
            if _EMAIL_RE.match(candidate):
                email = candidate
        if not email:
            email = next((c.strip().lower() for c in r if _EMAIL_RE.match(c.strip().lower())), None)
        if not email or email in seen:
            skipped += 1
            continue
        seen.add(email)
        name = ""
        if name_idx is not None and name_idx < len(r) and r[name_idx].strip():
            name = r[name_idx].strip()[:160]
        recipients.append({"email": email, "name": name})
        imported += 1
        if imported >= _CSV_MAX_ROWS:
            break

    return {
        "recipients": recipients,
        "imported": imported,
        "skipped": skipped,
        "columns": header if has_header else [],
    }


def _merge(text: str, ctx: Dict[str, str]) -> str:
    def sub(m: re.Match) -> str:
        key = m.group(1).lower()
        return str(ctx.get(key, m.group(0)))

    return _MERGE_RE.sub(sub, text or "")


class EmailCampaignService:
    def __init__(self, db: AsyncSession, user_id: str):
        self.db = db
        self.user_id = user_id
        self.workspace_id = user_id
        self.accounts = EmailAccountService(db, user_id)

    # ----------------------------------------------------------- recipients
    async def resolve_recipients(
        self,
        source: str,
        *,
        ids: Optional[List[str]] = None,
        manual: Optional[List[Dict[str, str]]] = None,
    ) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        if source == "manual":
            for row in manual or []:
                email = (row.get("email") or "").strip().lower()
                if _EMAIL_RE.match(email):
                    out.append({"email": email, "name": (row.get("name") or "").strip(), "company": ""})
        elif source == "leads":
            q = select(Lead).where(Lead.workspace_id == self.workspace_id, Lead.email.isnot(None))
            if ids:
                q = q.where(Lead.id.in_(ids))
            for l in (await self.db.execute(q)).scalars():
                if l.email and _EMAIL_RE.match(l.email.strip().lower()):
                    out.append({"email": l.email.strip().lower(), "name": l.name or "", "company": l.company or ""})
        elif source == "customers":
            q = select(Customer).where(Customer.workspace_id == self.workspace_id, Customer.email.isnot(None))
            if ids:
                q = q.where(Customer.id.in_(ids))
            for c in (await self.db.execute(q)).scalars():
                if c.email and _EMAIL_RE.match(c.email.strip().lower()):
                    out.append({"email": c.email.strip().lower(), "name": c.name or "", "company": c.company or ""})
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "source must be manual, leads or customers")

        # de-dupe by email, keep first
        seen: set = set()
        unique = []
        for r in out:
            if r["email"] not in seen:
                seen.add(r["email"])
                unique.append(r)
        return unique

    # ---------------------------------------------------------------- send
    async def send(
        self,
        *,
        subject: str,
        body: str,
        email_account_id: Optional[str],
        source: str,
        ids: Optional[List[str]] = None,
        manual: Optional[List[Dict[str, str]]] = None,
        reply_to: Optional[str] = None,
        image_url: Optional[str] = None,
        background_tasks: Optional[BackgroundTasks] = None,
    ) -> Dict[str, Any]:
        acc = (
            await self.accounts.get_model(email_account_id)
            if email_account_id
            else await self.accounts.default_account()
        )
        if not acc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Add a sending email account in Settings first.",
            )
        cfg = self.accounts.smtp_config(acc)
        if not cfg.host or not cfg.password:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "That sending account is not fully configured.")

        # Every reply from a customer — Reply or Reply All — goes to this
        # address. An explicit per-campaign value wins; otherwise the sending
        # account's own reply-to; otherwise unset (mail clients fall back to
        # the From address).
        reply_to = (reply_to or "").strip() or None
        if reply_to and not _EMAIL_RE.match(reply_to.lower()):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "The 'replies go to' address is not a valid email.",
            )
        effective_reply_to = reply_to or acc.reply_to or None
        cfg.reply_to = effective_reply_to

        recipients = await self.resolve_recipients(source, ids=ids, manual=manual)
        if not recipients:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "No valid recipient email addresses.")
        if len(recipients) > 2000:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Max 2,000 recipients per send.")

        # A relative path (from our own /uploads endpoint) needs the backend's
        # public host prefixed -- a mail client has no notion of "relative"
        # (same reasoning as logo_url below).
        image_url = (image_url or "").strip() or None
        if image_url and image_url.startswith("/"):
            image_url = f"{settings.BACKEND_PUBLIC_URL.rstrip('/')}{image_url}"

        campaign = EmailCampaign(
            workspace_id=self.workspace_id,
            subject=subject[:500],
            body=body,
            image_url=image_url,
            email_account_id=acc.id,
            source=source,
            reply_to=effective_reply_to,
            total=len(recipients),
            status="sending",
            created_by=self.user_id,
        )
        self.db.add(campaign)
        await self.db.commit()
        await self.db.refresh(campaign)

        # Workspace brand identity -- the same logo/colors already used for
        # AI-generated video/image branding, reused here so a business's
        # emails look consistent with the rest of what it sends out.
        user = (await self.db.execute(select(User).where(User.id == self.workspace_id))).scalar_one_or_none()
        logo_url = None
        if user and user.brand_logo_url:
            logo_url = user.brand_logo_url
            if logo_url.startswith("/"):
                logo_url = f"{settings.BACKEND_PUBLIC_URL.rstrip('/')}{logo_url}"
        brand_colors = user.brand_colors if user else None
        contact_phone = user.phone if user else None
        contact_website = user.website if user else None

        # The actual SMTP loop (a fresh connection + up to 2000 x 1s gaps)
        # can easily run several minutes -- WAY past Cloudflare's/nginx's
        # proxy timeout (~100s) if it runs inside this request. The backend
        # would keep sending regardless (the client just loses visibility),
        # but the browser sees a bare 504 with no idea anything succeeded.
        # Fixed by handing the loop to a true background task with its OWN
        # db session (this request's session is gone once the response
        # goes out) and returning the campaign row immediately -- the
        # frontend already polls GET /campaigns for live sent/failed counts.
        if background_tasks is not None:
            background_tasks.add_task(
                _run_campaign_send,
                campaign.id, self.workspace_id, acc.id, subject, body, cfg,
                recipients, logo_url, brand_colors, contact_phone, contact_website, image_url,
            )
        else:
            # No BackgroundTasks handed in (e.g. a script/test calling this
            # directly) -- fall back to running it inline, same as before.
            # Uses its own session (bg_db), same as the real background
            # path, so re-fetch campaign via self.db afterward to reflect
            # the final sent/failed/status it wrote.
            async with AsyncSessionLocal() as bg_db:
                await _send_recipients(
                    bg_db, campaign.id, self.workspace_id, acc.id, subject, body, cfg,
                    recipients, logo_url, brand_colors, contact_phone, contact_website, image_url,
                )
            await self.db.refresh(campaign)

        return _campaign_dict(campaign)

    async def campaign_sends(self, campaign_id: str) -> List[Dict[str, Any]]:
        # scoped to this workspace so one tenant can never read another's send log
        owns = await self.db.execute(
            select(EmailCampaign.id).where(
                EmailCampaign.id == campaign_id, EmailCampaign.workspace_id == self.workspace_id
            )
        )
        if not owns.scalar_one_or_none():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
        rows = (
            await self.db.execute(
                select(EmailSend)
                .where(EmailSend.email_campaign_id == campaign_id)
                .order_by(EmailSend.created_at.asc())
            )
        ).scalars()
        return [
            {
                "to_email": r.to_email,
                "status": r.status.value,
                "error": r.error,
                "sent_at": r.sent_at,
            }
            for r in rows
        ]

    async def history(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = (
            await self.db.execute(
                select(EmailCampaign)
                .where(EmailCampaign.workspace_id == self.workspace_id)
                .order_by(EmailCampaign.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        if not rows:
            return []

        # The stored sent/failed/skipped columns on EmailCampaign are only
        # written once, at the very end of the send loop (see
        # _send_recipients). If that loop is ever interrupted partway
        # through -- a crash, or the old pre-background-task request
        # timeout -- those columns get stuck at 0 forever even though the
        # real per-recipient EmailSend rows (what campaign_sends() shows)
        # already reflect what actually happened. Recomputing live from
        # those rows means the badge here can never drift from the truth,
        # regardless of any interruption past or future.
        campaign_ids = [c.id for c in rows]
        count_rows = await self.db.execute(
            select(EmailSend.email_campaign_id, EmailSend.status, func.count())
            .where(EmailSend.email_campaign_id.in_(campaign_ids))
            .group_by(EmailSend.email_campaign_id, EmailSend.status)
        )
        live: Dict[str, Dict[str, int]] = {}
        for cid, send_status, cnt in count_rows.all():
            key = send_status.value if hasattr(send_status, "value") else str(send_status)
            live.setdefault(cid, {})[key] = cnt

        out = []
        for c in rows:
            d = _campaign_dict(c)
            counts = live.get(c.id)
            if counts:  # a campaign with no EmailSend rows yet keeps its stored (0) totals
                sent = counts.get("sent", 0)
                failed = counts.get("failed", 0)
                skipped = counts.get("skipped", 0)
                d["sent"], d["failed"], d["skipped"] = sent, failed, skipped
                if sent + failed + skipped >= c.total:
                    d["status"] = "completed" if failed < c.total else "failed"
            out.append(d)
        return out

    async def preview(self, campaign_id: str) -> Dict[str, Any]:
        """What this campaign actually said -- subject/body/photo as saved
        at send time -- so a workspace can confirm what went out, not just
        delivery counts (campaign_sends() above)."""
        campaign = (
            await self.db.execute(
                select(EmailCampaign).where(
                    EmailCampaign.id == campaign_id, EmailCampaign.workspace_id == self.workspace_id
                )
            )
        ).scalar_one_or_none()
        if not campaign:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
        return {"subject": campaign.subject, "body": campaign.body, "image_url": campaign.image_url}

    async def delete_campaign(self, campaign_id: str) -> None:
        campaign = (
            await self.db.execute(
                select(EmailCampaign).where(
                    EmailCampaign.id == campaign_id, EmailCampaign.workspace_id == self.workspace_id
                )
            )
        ).scalar_one_or_none()
        if not campaign:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
        # per-recipient audit rows reference this campaign; drop them together
        # rather than leaving orphaned EmailSend rows behind
        sends = await self.db.execute(select(EmailSend).where(EmailSend.email_campaign_id == campaign_id))
        for s in sends.scalars():
            await self.db.delete(s)
        await self.db.delete(campaign)
        await self.db.commit()


def _campaign_dict(c: EmailCampaign) -> Dict[str, Any]:
    return {
        "id": c.id,
        "subject": c.subject,
        "source": c.source,
        "reply_to": c.reply_to,
        "total": c.total,
        "sent": c.sent,
        "failed": c.failed,
        "skipped": c.skipped,
        "status": c.status,
        "created_at": c.created_at,
    }


async def _run_campaign_send(
    campaign_id: str,
    workspace_id: str,
    account_id: str,
    subject: str,
    body: str,
    cfg,
    recipients: List[Dict[str, Any]],
    logo_url: Optional[str],
    brand_colors,
    contact_phone: Optional[str],
    contact_website: Optional[str],
    image_url: Optional[str] = None,
) -> None:
    """Entry point for FastAPI's BackgroundTasks -- opens its own DB session
    since the triggering request's session is already closed by the time
    this runs (background tasks fire after the response has been sent)."""
    async with AsyncSessionLocal() as db:
        await _send_recipients(
            db, campaign_id, workspace_id, account_id, subject, body, cfg,
            recipients, logo_url, brand_colors, contact_phone, contact_website, image_url,
        )


async def _send_recipients(
    db: AsyncSession,
    campaign_id: str,
    workspace_id: str,
    account_id: str,
    subject: str,
    body: str,
    cfg,
    recipients: List[Dict[str, Any]],
    logo_url: Optional[str],
    brand_colors,
    contact_phone: Optional[str],
    contact_website: Optional[str],
    image_url: Optional[str] = None,
) -> None:
    """The actual per-recipient SMTP loop -- deliberately free-standing
    (not a method) and takes a plain `db` session, so it can run inside a
    background task with a session of its own rather than one tied to a
    request that may already be gone. See send() in EmailCampaignService."""
    accounts = EmailAccountService(db, workspace_id)
    acc = await accounts.get_model(account_id)
    campaign = (
        await db.execute(select(EmailCampaign).where(EmailCampaign.id == campaign_id))
    ).scalar_one_or_none()
    if not campaign:
        return

    # Addresses that have bounced before (from a real "Mail Delivery
    # Subsystem" reply we parsed -- see email_bounce_service.py) are skipped
    # here rather than re-attempted, same "checked fresh on every send"
    # reasoning already used for SMS opt-outs (messaging_service.send).
    bounced = await bounced_set(db, workspace_id, [r["email"] for r in recipients])

    sent = failed = skipped = 0
    for r in recipients:
        ctx = {
            "name": r["name"] or "there",
            "first_name": (r["name"] or "there").split(" ")[0],
            "company": r["company"] or "",
            "email": r["email"],
        }
        if r["email"] in bounced:
            skipped += 1
            db.add(EmailSend(
                workspace_id=workspace_id, email_account_id=acc.id, email_campaign_id=campaign.id,
                to_email=r["email"], from_email=acc.from_email, subject=subject,
                status=EmailSendStatus.SKIPPED, error="Address previously bounced",
            ))
            continue
        if not await accounts.can_send(acc):
            skipped += 1
            db.add(EmailSend(
                workspace_id=workspace_id, email_account_id=acc.id, email_campaign_id=campaign.id,
                to_email=r["email"], from_email=acc.from_email, subject=subject,
                status=EmailSendStatus.SKIPPED, error="Daily sending limit reached",
            ))
            continue

        merged_subject = _merge(subject, ctx)
        merged_body = _merge(body, ctx)
        merged_signature = _merge(acc.signature, ctx) if acc.signature else None
        plain_body = f"{merged_body}\n\n{merged_signature}" if merged_signature else merged_body
        branded_html = render_branded_html(
            merged_body,
            logo_url=logo_url,
            brand_colors=brand_colors,
            signature=merged_signature,
            contact_phone=contact_phone,
            contact_website=contact_website,
            image_url=image_url,
        )

        outcome = await send_email(cfg, r["email"], merged_subject, plain_body, html=branded_html)
        await accounts.record_send(acc, outcome.ok, outcome.error)
        db.add(EmailSend(
            workspace_id=workspace_id, email_account_id=acc.id, email_campaign_id=campaign.id,
            to_email=r["email"], from_email=acc.from_email, subject=merged_subject,
            body_preview=merged_body[:400],
            status=EmailSendStatus.SENT if outcome.ok else EmailSendStatus.FAILED,
            error=outcome.error, provider_message_id=outcome.message_id,
            sent_at=datetime.now(timezone.utc) if outcome.ok else None,
        ))
        if outcome.ok:
            sent += 1
        else:
            failed += 1
        await db.commit()
        await asyncio.sleep(_GAP_SECONDS)

    campaign.sent, campaign.failed, campaign.skipped = sent, failed, skipped
    campaign.status = "completed" if failed < campaign.total else "failed"
    await db.commit()
