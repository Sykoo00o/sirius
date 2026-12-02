"""Opt-in marketing email: consent records, unsubscribe tokens, Resend audience sync, campaigns.

Kept apart from `mailer.py` on purpose. Transactional mail (receipt, renewal notice, decline,
cancellation) goes to every customer from `billing@` and never reads anything in this module;
marketing mail goes only to people who ticked the box, from the `news.` subdomain, and always
carries a one-click unsubscribe. Mixing the two is how a newsletter complaint rate ends up
sinking the deliverability of the email that carries the cancel link.

What leaves the machine: only the email address (and its unsubscribed flag) goes to Resend. The
quiz answers are sexual and bladder-health data that the privacy page promises are not used for
advertising, so no campaign selects on, segments by or quotes them.

Nothing here sends a campaign. `due_campaign_emails` builds the messages and `scripts/
preview_campaigns.py` writes them to an outbox for review; a send path is a separate, approved
step.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import formataddr
from pathlib import Path
from typing import Any, Callable

from config import FunnelSettings
from mailer import Email

log = logging.getLogger("funnel.marketing")

#: The exact checkbox wording. Stored with every opt-in, so the record says what the person
#: agreed to, not what the template says today.
CONSENT_TEXT = "Send me tips and offers from kegeldoc by email. Unsubscribe any time."
CONSENT_SOURCE = "email_step"

RESEND_BASE = "https://api.resend.com"

_SCHEMA = """
create table if not exists marketing_consent (
  email            text primary key,
  visitor_key      text not null default '',
  opted_in         integer not null default 0,
  consent_text     text not null default '',
  consent_at       text not null default '',
  source           text not null default '',
  ip               text not null default '',
  user_agent       text not null default '',
  unsubscribed_at  text not null default '',
  unsub_source     text not null default '',
  updated_at       text not null,
  synced_at        text not null default '',
  sync_state       text not null default 'pending',
  sync_detail      text not null default ''
);

create table if not exists marketing_consent_events (
  id           integer primary key autoincrement,
  email        text not null,
  event        text not null,
  occurred_at  text not null,
  source       text not null default '',
  consent_text text not null default '',
  visitor_key  text not null default '',
  ip           text not null default '',
  user_agent   text not null default ''
);

create table if not exists marketing_sends (
  id         integer primary key autoincrement,
  email      text not null,
  campaign   text not null,
  step       text not null,
  sent_at    text not null,
  unique (email, campaign, step)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalise(email: str) -> str:
    return (email or "").strip().lower()


def _parse(iso: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Consent store
# ---------------------------------------------------------------------------

class ConsentStore:
    """Current consent per address plus an append-only audit trail of every change.

    Lives in the responses SQLite file. The current-state row is what the sync reads; the events
    table is the proof of consent if anyone ever asks when and how an address opted in.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode = wal")
        return conn

    def _event(self, conn: sqlite3.Connection, email: str, event: str, *, at: str,
               source: str = "", consent_text: str = "", visitor_key: str = "",
               ip: str = "", user_agent: str = "") -> None:
        conn.execute(
            """insert into marketing_consent_events
               (email, event, occurred_at, source, consent_text, visitor_key, ip, user_agent)
               values (?, ?, ?, ?, ?, ?, ?, ?)""",
            (email, event, at, source, consent_text, visitor_key, ip[:64], user_agent[:300]))

    def record_opt_in(self, *, email: str, visitor_key: str, consent_text: str = CONSENT_TEXT,
                      source: str = CONSENT_SOURCE, ip: str = "", user_agent: str = "") -> None:
        """The person ticked the box. A fresh tick re-opts in after an unsubscribe, with a new
        timestamp: it is their own new action, which is the only thing that may undo one."""
        address = normalise(email)
        if not address:
            raise ValueError("an opt-in needs an email address")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """insert into marketing_consent
                     (email, visitor_key, opted_in, consent_text, consent_at, source, ip,
                      user_agent, unsubscribed_at, unsub_source, updated_at, sync_state)
                   values (?, ?, 1, ?, ?, ?, ?, ?, '', '', ?, 'pending')
                   on conflict(email) do update set
                     visitor_key = excluded.visitor_key, opted_in = 1,
                     consent_text = excluded.consent_text, consent_at = excluded.consent_at,
                     source = excluded.source, ip = excluded.ip,
                     user_agent = excluded.user_agent, unsubscribed_at = '',
                     unsub_source = '', updated_at = excluded.updated_at,
                     sync_state = 'pending'""",
                (address, visitor_key, consent_text, now, source, ip[:64], user_agent[:300], now))
            self._event(conn, address, "opt_in", at=now, source=source,
                        consent_text=consent_text, visitor_key=visitor_key, ip=ip,
                        user_agent=user_agent)

    def unsubscribe(self, email: str, *, source: str) -> bool:
        """Stop marketing to this address. Recorded even for an address we never had, so a
        later opt-in from someone else's form cannot silently undo a request we received.
        Returns True when this changed something."""
        address = normalise(email)
        if not address:
            return False
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("select opted_in, unsubscribed_at from marketing_consent "
                               "where email = ?", (address,)).fetchone()
            if row is not None and row["unsubscribed_at"]:
                return False
            conn.execute(
                """insert into marketing_consent
                     (email, opted_in, unsubscribed_at, unsub_source, updated_at, sync_state)
                   values (?, 0, ?, ?, ?, 'pending')
                   on conflict(email) do update set
                     opted_in = 0, unsubscribed_at = excluded.unsubscribed_at,
                     unsub_source = excluded.unsub_source, updated_at = excluded.updated_at,
                     sync_state = 'pending'""",
                (address, now, source, now))
            self._event(conn, address, "unsubscribe", at=now, source=source)
        return True

    def get(self, email: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("select * from marketing_consent where email = ?",
                               (normalise(email),)).fetchone()
        return dict(row) if row else None

    def events(self, email: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("select * from marketing_consent_events where email = ? "
                                "order by id", (normalise(email),)).fetchall()
        return [dict(row) for row in rows]

    def is_subscribed(self, email: str) -> bool:
        row = self.get(email)
        return bool(row and row["opted_in"] and not row["unsubscribed_at"])

    def pending_sync(self) -> list[dict[str, Any]]:
        """Rows whose provider state may differ from ours: anything changed since its last
        successful sync, opt-ins and unsubscribes alike."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("select * from marketing_consent where sync_state != 'synced' "
                                "order by updated_at").fetchall()
        return [dict(row) for row in rows]

    def mark_synced(self, email: str, *, ok: bool, detail: str, seen_updated_at: str) -> None:
        """Record a sync outcome, unless the row changed while the call was in flight: an
        unsubscribe that landed mid-sync must stay pending so the next run pushes it."""
        with self._lock, self._connect() as conn:
            conn.execute(
                """update marketing_consent set synced_at = ?, sync_state = ?, sync_detail = ?
                   where email = ? and updated_at = ?""",
                (utc_now() if ok else "", "synced" if ok else "error", detail[:300],
                 normalise(email), seen_updated_at))

    def counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """select
                     sum(case when opted_in = 1 and unsubscribed_at = '' then 1 else 0 end) as subscribed,
                     sum(case when unsubscribed_at != '' then 1 else 0 end) as unsubscribed,
                     sum(case when sync_state != 'synced' then 1 else 0 end) as pending_sync
                   from marketing_consent""").fetchone()
        return {key: int(row[key] or 0) for key in ("subscribed", "unsubscribed", "pending_sync")}

    # ---- campaign dedupe -------------------------------------------------------------

    def already_sent(self, email: str, campaign: str, step: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("select 1 from marketing_sends where email = ? and campaign = ? "
                               "and step = ?", (normalise(email), campaign, step)).fetchone()
        return row is not None

    def record_send(self, email: str, campaign: str, step: str) -> bool:
        """Claim a send before attempting it. False means another run already did."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "insert or ignore into marketing_sends (email, campaign, step, sent_at) "
                "values (?, ?, ?, ?)", (normalise(email), campaign, step, utc_now()))
            return cursor.rowcount == 1


# ---------------------------------------------------------------------------
# Unsubscribe tokens
# ---------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def unsubscribe_token(email: str, secret: str) -> str:
    """`<base64 email>.<hmac>`: no login and no lookup table, and it never expires, because an
    unsubscribe link that stops working after a month is a spam complaint waiting to happen."""
    if not secret:
        raise RuntimeError("KD_UNSUB_SECRET is not set, so no unsubscribe link can be built")
    address = normalise(email).encode()
    mac = hmac.new(secret.encode(), b"unsub:" + address, hashlib.sha256).digest()[:16]
    return f"{_b64(address)}.{_b64(mac)}"


def email_from_token(token: str, secret: str) -> str | None:
    """The address a token names, or None if it is malformed or not signed by `secret`."""
    if not secret or "." not in token:
        return None
    head, _, tail = token.partition(".")
    try:
        address = _unb64(head).decode()
        given = _unb64(tail)
    except (ValueError, UnicodeDecodeError):
        return None
    expected = hmac.new(secret.encode(), b"unsub:" + address.encode(),
                        hashlib.sha256).digest()[:16]
    return address if hmac.compare_digest(given, expected) else None


def unsubscribe_url(settings: FunnelSettings, email: str) -> str:
    return f"{settings.public_url}/u/{unsubscribe_token(email, settings.unsub_secret)}"


# ---------------------------------------------------------------------------
# Resend audience sync
# ---------------------------------------------------------------------------

class ProviderError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


Transport = Callable[[str, str, dict[str, Any] | None], dict[str, Any]]


class ResendAudience:
    """The two calls the sync needs, over stdlib urllib (same no-new-dependency rule as the
    mailer). `transport` is injectable so tests never open a socket."""

    def __init__(self, api_key: str, audience_id: str,
                 transport: Transport | None = None) -> None:
        self.api_key = api_key
        self.audience_id = audience_id
        self.transport = transport or self._http

    def _http(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            RESEND_BASE + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json", "User-Agent": "kegeldoc-funnel/1"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise ProviderError(exc.code, exc.read().decode(errors="replace")[:300]) from exc
        return json.loads(raw or b"{}")

    def _contact_path(self, email: str = "") -> str:
        base = f"/audiences/{urllib.parse.quote(self.audience_id)}/contacts"
        return f"{base}/{urllib.parse.quote(email)}" if email else base

    def subscribe(self, email: str) -> None:
        try:
            self.transport("POST", self._contact_path(),
                           {"email": email, "unsubscribed": False})
        except ProviderError as exc:
            # Already in the audience (perhaps unsubscribed there): flip it back on instead.
            if exc.status not in (409, 422):
                raise
            self.transport("PATCH", self._contact_path(email), {"unsubscribed": False})

    def unsubscribe(self, email: str) -> None:
        try:
            self.transport("PATCH", self._contact_path(email), {"unsubscribed": True})
        except ProviderError as exc:
            if exc.status != 404:  # never pushed: nothing to switch off there
                raise


@dataclass
class SyncReport:
    dry_run: bool
    reason: str = ""
    subscribed: list[str] = field(default_factory=list)
    unsubscribed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"dry_run": self.dry_run, "reason": self.reason,
                "subscribed": len(self.subscribed), "unsubscribed": len(self.unsubscribed),
                "errors": self.errors}


def sync_readiness(settings: FunnelSettings) -> str:
    """Empty when a live sync may run, otherwise why it is a dry run."""
    if not settings.marketing_enabled:
        return "KD_MARKETING_ENABLED is off"
    if not settings.resend_api_key:
        return "KD_RESEND_API_KEY is empty"
    if not settings.resend_audience_id:
        return "KD_RESEND_AUDIENCE_ID is empty"
    return ""


def sync_audience(settings: FunnelSettings, consent: ConsentStore,
                  client: ResendAudience | None = None) -> SyncReport:
    """Push every changed row: opt-ins as subscribed contacts, unsubscribes as unsubscribed.

    Dry run unless marketing is enabled and the key and audience are set; a dry run makes no
    HTTP call and leaves every row pending, so the first live run still pushes all of them.
    """
    reason = sync_readiness(settings)
    report = SyncReport(dry_run=bool(reason), reason=reason)
    if client is None and not reason:
        client = ResendAudience(settings.resend_api_key, settings.resend_audience_id)
    for row in consent.pending_sync():
        email = row["email"]
        wants = bool(row["opted_in"]) and not row["unsubscribed_at"]
        (report.subscribed if wants else report.unsubscribed).append(email)
        if report.dry_run:
            continue
        try:
            if wants:
                client.subscribe(email)
            else:
                client.unsubscribe(email)
        except Exception as exc:  # one bad address must not stop the rest
            log.warning("audience sync failed for %s: %s", email, exc)
            report.errors.append(f"{email}: {exc}")
            consent.mark_synced(email, ok=False, detail=str(exc),
                                seen_updated_at=row["updated_at"])
            continue
        consent.mark_synced(email, ok=True, detail="subscribed" if wants else "unsubscribed",
                            seen_updated_at=row["updated_at"])
    return report


# ---------------------------------------------------------------------------
# Campaigns (drafts: built here, never sent from here)
# ---------------------------------------------------------------------------

#: campaign -> ((step, delay after the anchor, latest it may still go), ...). The upper bound
#: stops a backlog from mailing someone a "you left something" note three weeks later.
SCHEDULE: dict[str, tuple[tuple[str, timedelta, timedelta], ...]] = {
    "abandoned_checkout": (("1h", timedelta(hours=1), timedelta(hours=12)),
                           ("24h", timedelta(hours=24), timedelta(hours=72))),
    "winback": (("14d", timedelta(days=14), timedelta(days=21)),
                ("30d", timedelta(days=30), timedelta(days=40))),
}


def marketing_sender(settings: FunnelSettings) -> str:
    if not settings.marketing_from:
        raise RuntimeError("KD_MARKETING_FROM is not set")
    if settings.email_from and normalise(settings.marketing_from) == normalise(settings.email_from):
        raise RuntimeError("KD_MARKETING_FROM must differ from FUNNEL_EMAIL_FROM: receipts "
                           "keep their own sending identity")
    return formataddr((settings.brand_name, settings.marketing_from))


def _marketing_email(settings: FunnelSettings, *, to: str, subject: str, body: str,
                     campaign: str, step: str) -> Email:
    """Every marketing message goes through here, so none can ship without the one-click
    unsubscribe (RFC 8058) or the visible link."""
    link = unsubscribe_url(settings, to)
    footer = "\n".join([
        "",
        "--",
        f"{settings.brand_name}: general pelvic floor exercise guidance, not medical advice.",
        "You are getting this because you asked for tips and offers when you made your plan.",
        f"Unsubscribe in one click: {link}",
    ])
    return Email(
        to=to, subject=subject, text=body + "\n" + footer,
        cc_reply_to=settings.marketing_reply_to or settings.support_email,
        headers={
            "X-Funnel-Email": f"mkt-{campaign}-{step}",
            "List-Unsubscribe": f"<{link}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        })


# REVIEW: all campaign copy below is a draft for the owner's review before any send.
def abandoned_checkout_email(settings: FunnelSettings, *, email: str, step: str,
                             price_line: str) -> Email:
    resume = f"{settings.public_url}/preview"
    terms = price_line.rstrip(". ") + "."
    if step == "1h":
        subject = "Your kegel plan is saved"
        body = "\n\n".join([
            "Hi there,",
            "You finished the questions and your plan is ready, but you did not start it. "
            "It is saved, so you can pick up where you left off:",
            resume,
            f"The terms are the same as on the page: {terms}",
            "If something on the checkout page was unclear, just reply. A person reads these.",
        ])
    else:
        subject = "Still thinking it over?"
        body = "\n\n".join([
            "Hi there,",
            "A quick note in case the timing was not right yesterday. Your plan is still "
            "saved, and it takes a few minutes a day.",
            resume,
            f"{terms} Cancel in one click from your account page, any time.",
            "This is the last reminder we will send about it.",
        ])
    return _marketing_email(settings, to=email, subject=subject, body=body,
                            campaign="abandoned_checkout", step=step)


def winback_email(settings: FunnelSettings, *, email: str, step: str) -> Email:
    restart = f"{settings.public_url}/"
    if step == "14d":
        subject = "How is your routine going?"
        body = "\n\n".join([
            "Hi there,",
            "It has been a couple of weeks since your kegeldoc plan ended. Many people find "
            "the habit is the hard part, not the exercises.",
            "If you would like a fresh plan built around where you are now, it takes about "
            "two minutes:",
            restart,
            "No pressure either way. You can unsubscribe below.",
        ])
    else:
        subject = "A fresh plan, whenever you want it"
        body = "\n\n".join([
            "Hi there,",
            "One last note from us. If you want to pick your routine back up, you can answer "
            "the questions again and get a plan that starts from today:",
            restart,
            "We will not email about this again.",
        ])
    return _marketing_email(settings, to=email, subject=subject, body=body,
                            campaign="winback", step=step)


def _due_step(campaign: str, anchor: datetime, now: datetime) -> list[str]:
    return [step for step, delay, latest in SCHEDULE[campaign]
            if anchor + delay <= now <= anchor + latest]


def abandoned_checkout_candidates(responses_db: Path, billing_db: Path,
                                  now: datetime) -> list[tuple[str, datetime]]:
    """(email, first checkout view) for visitors who reached checkout and never paid.

    The email comes from the visitor's own `/email` step. Answers are read only for that key.
    """
    with sqlite3.connect(responses_db) as conn:
        conn.row_factory = sqlite3.Row
        viewed = conn.execute(
            """select visitor_key, min(occurred_at) as first_view from funnel_responses
               where status = 'checkout_viewed' group by visitor_key""").fetchall()
        paid = {row[0] for row in conn.execute(
            "select distinct visitor_key from funnel_responses where status = 'paid'")}
        found: list[tuple[str, str, datetime]] = []
        for row in viewed:
            if row["visitor_key"] in paid:
                continue
            anchor = _parse(row["first_view"])
            if anchor is None or anchor > now:
                continue
            latest = conn.execute(
                """select answers_json from funnel_responses where visitor_key = ?
                   and status = 'started' and answers_json like '%"_email"%'
                   order by id desc limit 1""", (row["visitor_key"],)).fetchone()
            if latest is None:
                continue
            try:
                email = (json.loads(latest[0]).get("_email") or [""])[0]
            except (ValueError, AttributeError, IndexError):
                continue
            if email:
                found.append((row["visitor_key"], normalise(email), anchor))
    bought_keys, bought_emails = set(), set()
    if billing_db.exists():
        with sqlite3.connect(billing_db) as conn:
            try:
                for key, email in conn.execute(
                        "select visitor_key, email from funnel_subscriptions"):
                    bought_keys.add(key)
                    bought_emails.add(normalise(email))
            except sqlite3.OperationalError:
                pass
    return [(email, anchor) for key, email, anchor in found
            if key not in bought_keys and email not in bought_emails]


def winback_candidates(billing_db: Path) -> list[tuple[str, datetime]]:
    """(email, access end) for cancelled subscriptions. Anyone with a live subscription under
    the same address is left out, so a returning customer never gets a "come back" email."""
    if not billing_db.exists():
        return []
    with sqlite3.connect(billing_db) as conn:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("select email, status, current_period_end, cancelled_at "
                                "from funnel_subscriptions").fetchall()
        except sqlite3.OperationalError:
            return []
    active = {normalise(r["email"]) for r in rows if r["status"] != "canceled"}
    out: dict[str, datetime] = {}
    for row in rows:
        email = normalise(row["email"])
        if row["status"] != "canceled" or not email or email in active:
            continue
        anchor = _parse(row["current_period_end"]) or _parse(row["cancelled_at"])
        if anchor is not None and (email not in out or anchor > out[email]):
            out[email] = anchor
    return list(out.items())


def due_campaign_emails(settings: FunnelSettings, consent: ConsentStore, *, price_line: str,
                        now: datetime | None = None) -> list[tuple[str, str, Email]]:
    """(campaign, step, Email) for every message due now, to subscribed addresses only, minus
    anything already recorded as sent. Builds; does not send and does not record."""
    now = now or datetime.now(timezone.utc)
    out: list[tuple[str, str, Email]] = []
    for email, anchor in abandoned_checkout_candidates(
            settings.database_abspath, settings.billing_database_abspath, now):
        for step in _due_step("abandoned_checkout", anchor, now):
            if consent.is_subscribed(email) and not consent.already_sent(
                    email, "abandoned_checkout", step):
                out.append(("abandoned_checkout", step, abandoned_checkout_email(
                    settings, email=email, step=step, price_line=price_line)))
    for email, anchor in winback_candidates(settings.billing_database_abspath):
        for step in _due_step("winback", anchor, now):
            if consent.is_subscribed(email) and not consent.already_sent(email, "winback", step):
                out.append(("winback", step, winback_email(settings, email=email, step=step)))
    return out
