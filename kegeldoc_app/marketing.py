"""Opt-in marketing email on Loops: consent records, unsubscribe, contact sync, campaign events.

The split, Sirius-wide: Resend carries transactional mail, Loops carries marketing. Transactional
mail (receipt, renewal notice, decline, cancellation) goes to every customer from `billing@` over
Resend SMTP and never reads anything in this module; marketing goes only to people who ticked the
box, is sent by Loops from its own sending subdomain, and carries Loops' unsubscribe link. Mixing the two is how a newsletter complaint rate ends up
sinking the deliverability of the email that carries the cancel link.

What leaves the machine: only the email address, its subscribed flag and a `source` tag go to
Loops, plus campaign events whose properties are links and the price line. The
quiz answers are sexual and bladder-health data that the privacy page promises are not used for
advertising, so no campaign selects on, segments by or quotes them.

This module decides *who* is due a campaign and *when*; the email copy lives in Loops, in a loop
triggered by the event name (drafts in `docs/EMAIL_CAMPAIGN_DRAFTS.md`). Nothing mails unless the
loop is published in Loops and `KD_CAMPAIGNS_ENABLED` is on.
"""

from __future__ import annotations

import base64
import time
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
from pathlib import Path
from typing import Any, Callable

from config import FunnelSettings

log = logging.getLogger("funnel.marketing")

#: The exact checkbox wording. Stored with every opt-in, so the record says what the person
#: agreed to, not what the template says today.
CONSENT_TEXT = "Send me tips and offers from kegeldoc by email. Unsubscribe any time."
CONSENT_SOURCE = "email_step"
#: Shown instead of the box where a notice is enough (see `needs_checkbox`). Submitting the
#: email with this on screen is recorded as consent on the "notice" basis, with this text.
NOTICE_TEXT = ("By submitting your email address, you may also receive email offers from "
               "kegeldoc about our services. You may unsubscribe at any time.")

#: Where marketing consent must be an active tick: EU and EEA (GDPR/ePrivacy), UK (UK GDPR/
#: PECR), Switzerland and Canada (CASL). Everywhere else gets the notice. An unknown country
#: (no Cloudflare header, "XX", Tor "T1") gets the box: the safe side of a guess.
CHECKBOX_COUNTRIES = frozenset({
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT",
    "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",   # EU 27
    "IS", "LI", "NO",                                                         # EEA
    "GB", "CH", "CA",
})


def needs_checkbox(country: str) -> bool:
    code = (country or "").strip().upper()
    return len(code) != 2 or not code.isalpha() or code in {"XX", "T1"} \
        or code in CHECKBOX_COUNTRIES

LOOPS_BASE = "https://app.loops.so/api"
CONTACT_SOURCE = "kegeldoc_email_step"
#: Loops webhook timestamps older or newer than this are refused (replay guard, per Loops docs).
WEBHOOK_TOLERANCE_SECONDS = 300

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

create table if not exists marketing_webhooks (
  webhook_id   text primary key,
  event_name   text not null,
  received_at  text not null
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
            # Columns added after the first deploy; SQLite has no "add column if not exists".
            for table in ("marketing_consent", "marketing_consent_events"):
                have = {row[1] for row in conn.execute(f"pragma table_info({table})")}
                for column in ("basis", "country"):
                    if column not in have:
                        conn.execute(f"alter table {table} add column {column} "
                                     "text not null default ''")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode = wal")
        return conn

    def _event(self, conn: sqlite3.Connection, email: str, event: str, *, at: str,
               source: str = "", consent_text: str = "", visitor_key: str = "",
               ip: str = "", user_agent: str = "", basis: str = "",
               country: str = "") -> None:
        conn.execute(
            """insert into marketing_consent_events
               (email, event, occurred_at, source, consent_text, visitor_key, ip, user_agent,
                basis, country)
               values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (email, event, at, source, consent_text, visitor_key, ip[:64], user_agent[:300],
             basis, country[:8]))

    def record_opt_in(self, *, email: str, visitor_key: str, consent_text: str = CONSENT_TEXT,
                      source: str = CONSENT_SOURCE, ip: str = "", user_agent: str = "",
                      provider_knows: bool = False, basis: str = "checkbox",
                      country: str = "") -> bool:
        """Record consent. Returns True when this changed something.

        `basis="checkbox"` (or a Loops resubscribe) is an active step, so it re-opts in after
        an unsubscribe with a new timestamp. `basis="notice"` is not: it only ever creates a
        row for an address we have never seen, so it cannot undo an unsubscribe or overwrite a
        stronger, ticked record.
        """
        address = normalise(email)
        if not address:
            raise ValueError("an opt-in needs an email address")
        now = utc_now()
        values = (address, visitor_key, consent_text, now, source, ip[:64], user_agent[:300],
                  now, basis, country[:8])
        with self._lock, self._connect() as conn:
            if basis == "notice":
                cursor = conn.execute(
                    """insert or ignore into marketing_consent
                         (email, visitor_key, opted_in, consent_text, consent_at, source, ip,
                          user_agent, unsubscribed_at, unsub_source, updated_at, sync_state,
                          basis, country)
                       values (?, ?, 1, ?, ?, ?, ?, ?, '', '', ?, 'pending', ?, ?)""", values)
                if cursor.rowcount != 1:
                    return False
            else:
                conn.execute(
                    """insert into marketing_consent
                         (email, visitor_key, opted_in, consent_text, consent_at, source, ip,
                          user_agent, unsubscribed_at, unsub_source, updated_at, sync_state,
                          basis, country)
                       values (?, ?, 1, ?, ?, ?, ?, ?, '', '', ?, 'pending', ?, ?)
                       on conflict(email) do update set
                         visitor_key = excluded.visitor_key, opted_in = 1,
                         consent_text = excluded.consent_text, consent_at = excluded.consent_at,
                         source = excluded.source, ip = excluded.ip,
                         user_agent = excluded.user_agent, unsubscribed_at = '',
                         unsub_source = '', updated_at = excluded.updated_at,
                         sync_state = excluded.sync_state, basis = excluded.basis,
                         country = excluded.country""", values)
            if provider_knows:
                conn.execute("update marketing_consent set sync_state = 'synced', synced_at = ? "
                             "where email = ?", (now, address))
            self._event(conn, address, "opt_in", at=now, source=source,
                        consent_text=consent_text, visitor_key=visitor_key, ip=ip,
                        user_agent=user_agent, basis=basis, country=country)
        return True

    def unsubscribe(self, email: str, *, source: str, provider_knows: bool = False) -> bool:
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
                   values (?, 0, ?, ?, ?, ?)
                   on conflict(email) do update set
                     opted_in = 0, unsubscribed_at = excluded.unsubscribed_at,
                     unsub_source = excluded.unsub_source, updated_at = excluded.updated_at,
                     sync_state = excluded.sync_state""",
                (address, now, source, now, "synced" if provider_knows else "pending"))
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

    def is_synced_subscriber(self, email: str) -> bool:
        """Subscribed here *and* already pushed to Loops as subscribed. Campaign events go
        only to these, so an event never has to create the contact on Loops' side."""
        row = self.get(email)
        return bool(row and row["opted_in"] and not row["unsubscribed_at"]
                    and row["sync_state"] == "synced")

    def claim_webhook(self, webhook_id: str, event_name: str) -> bool:
        """True the first time a Loops webhook id is seen. Loops retries for about a day."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "insert or ignore into marketing_webhooks (webhook_id, event_name, received_at) "
                "values (?, ?, ?)", (webhook_id, event_name, utc_now()))
            return cursor.rowcount == 1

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

    def release_send(self, email: str, campaign: str, step: str) -> None:
        """Undo a claim whose event never reached Loops, so the next run retries it."""
        with self._lock, self._connect() as conn:
            conn.execute("delete from marketing_sends where email = ? and campaign = ? and "
                         "step = ?", (normalise(email), campaign, step))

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
# Loops client
# ---------------------------------------------------------------------------

class ProviderError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


Transport = Callable[[str, str, dict[str, Any] | None, dict[str, str]], dict[str, Any]]


class LoopsClient:
    """The two Loops calls this app makes, over stdlib urllib (same no-new-dependency rule as
    the mailer). `transport` is injectable so tests never open a socket."""

    def __init__(self, api_key: str, *, list_id: str = "",
                 transport: Transport | None = None) -> None:
        self.api_key = api_key
        self.list_id = list_id
        self.transport = transport or self._http

    def _http(self, method: str, path: str, body: dict[str, Any] | None,
              extra_headers: dict[str, str]) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json", "User-Agent": "kegeldoc-funnel/1",
                   **extra_headers}
        request = urllib.request.Request(LOOPS_BASE + path, data=data, method=method,
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise ProviderError(exc.code, exc.read().decode(errors="replace")[:300]) from exc
        return json.loads(raw or b"{}")

    def set_subscribed(self, email: str, subscribed: bool) -> None:
        """PUT /v1/contacts/update upserts. Body carries the address, the flag and, on an
        opt-in, the source and list: never a name, never a quiz answer."""
        body: dict[str, Any] = {"email": email, "subscribed": subscribed}
        if subscribed:
            body["source"] = CONTACT_SOURCE
            if self.list_id:
                body["mailingLists"] = {self.list_id: True}
        self.transport("PUT", "/v1/contacts/update", body, {})

    def send_event(self, email: str, event_name: str, properties: dict[str, Any],
                   idempotency_key: str) -> None:
        """POST /v1/events/send. A 409 means this exact event already went (idempotency key
        reused inside Loops' 24 h window), which is success for our purposes."""
        try:
            self.transport("POST", "/v1/events/send",
                           {"email": email, "eventName": event_name,
                            "eventProperties": properties},
                           {"Idempotency-Key": idempotency_key[:100]})
        except ProviderError as exc:
            if exc.status != 409:
                raise


# ---------------------------------------------------------------------------
# Contact sync
# ---------------------------------------------------------------------------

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
    if not settings.loops_api_key:
        return "KD_LOOPS_API_KEY is empty"
    return ""


def _client(settings: FunnelSettings) -> LoopsClient:
    return LoopsClient(settings.loops_api_key, list_id=settings.loops_list_id)


def sync_contacts(settings: FunnelSettings, consent: ConsentStore,
                  client: LoopsClient | None = None) -> SyncReport:
    """Push every changed row: opt-ins as subscribed contacts, unsubscribes as unsubscribed.

    Dry run unless marketing is enabled and the key is set; a dry run makes no HTTP call and
    leaves every row pending, so the first live run still pushes all of them. Loops allows 10
    requests a second, so the loop spaces calls out.
    """
    reason = sync_readiness(settings)
    report = SyncReport(dry_run=bool(reason), reason=reason)
    if client is None and not reason:
        client = _client(settings)
    for row in consent.pending_sync():
        email = row["email"]
        wants = bool(row["opted_in"]) and not row["unsubscribed_at"]
        (report.subscribed if wants else report.unsubscribed).append(email)
        if report.dry_run:
            continue
        try:
            client.set_subscribed(email, wants)
        except Exception as exc:  # one bad address must not stop the rest
            log.warning("loops sync failed for %s: %s", email, exc)
            report.errors.append(f"{email}: {exc}")
            consent.mark_synced(email, ok=False, detail=str(exc),
                                seen_updated_at=row["updated_at"])
            continue
        consent.mark_synced(email, ok=True, detail="subscribed" if wants else "unsubscribed",
                            seen_updated_at=row["updated_at"])
        if client.transport == client._http:
            time.sleep(0.12)
    return report


# ---------------------------------------------------------------------------
# Loops webhooks: unsubscribes, bounces and complaints flow back here
# ---------------------------------------------------------------------------

#: Loops event -> what it means for our consent row. A spam report is treated as an
#: unsubscribe: someone who calls us spam must never be mailed again by a later sync.
WEBHOOK_UNSUBSCRIBE = ("contact.unsubscribed", "email.unsubscribed", "email.hardBounced",
                       "email.spamReported")
WEBHOOK_RESUBSCRIBE = ("email.resubscribed",)
RESUBSCRIBE_TEXT = "Resubscribed from the Loops preference center."


class WebhookError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def verify_loops_webhook(secret: str, headers: dict[str, str], body: bytes,
                         now: float | None = None) -> None:
    """Standard-Webhooks signature, as Loops documents it: HMAC-SHA256 over
    `{id}.{timestamp}.{raw body}` keyed with the base64-decoded secret (minus `whsec_`),
    header `v1,<base64>` (several, space-separated, during a secret rotation)."""
    if not secret:
        raise WebhookError(503, "KD_LOOPS_WEBHOOK_SECRET is not set")
    webhook_id = headers.get("webhook-id", "")
    stamp = headers.get("webhook-timestamp", "")
    signatures = headers.get("webhook-signature", "")
    if not (webhook_id and stamp and signatures):
        raise WebhookError(401, "missing webhook headers")
    try:
        sent_at = int(stamp)
    except ValueError:
        raise WebhookError(401, "bad webhook timestamp") from None
    if abs((now if now is not None else time.time()) - sent_at) > WEBHOOK_TOLERANCE_SECONDS:
        raise WebhookError(401, "webhook timestamp outside tolerance")
    key = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(key)
    except ValueError:
        raise WebhookError(503, "KD_LOOPS_WEBHOOK_SECRET is not valid base64") from None
    expected = base64.b64encode(hmac.new(
        key_bytes, f"{webhook_id}.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
    for entry in signatures.split():
        version, _, value = entry.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return
    raise WebhookError(401, "bad webhook signature")


def handle_loops_webhook(consent: ConsentStore, webhook_id: str,
                         payload: dict[str, Any]) -> str:
    """Apply one verified webhook. Returns what happened, for the response and the log."""
    event = str(payload.get("eventName") or "")
    email = normalise(str((payload.get("contactIdentity") or {}).get("email") or ""))
    if not consent.claim_webhook(webhook_id, event):
        return "duplicate"
    if not email:
        return f"ignored {event}: no contact email"
    if event in WEBHOOK_UNSUBSCRIBE:
        changed = consent.unsubscribe(email, source=f"loops:{event}", provider_knows=True)
        return f"unsubscribed ({event})" if changed else f"already unsubscribed ({event})"
    if event in WEBHOOK_RESUBSCRIBE:
        consent.record_opt_in(email=email, visitor_key="", consent_text=RESUBSCRIBE_TEXT,
                              source="loops:email.resubscribed", provider_knows=True,
                              basis="resubscribe")
        return "resubscribed"
    return f"ignored {event}"


# ---------------------------------------------------------------------------
# Campaign events (Loops sends the email; we decide who and when)
# ---------------------------------------------------------------------------

#: campaign -> ((step, delay after the anchor, latest it may still go), ...). The upper bound
#: stops a backlog from mailing someone a "you left something" note three weeks later.
SCHEDULE: dict[str, tuple[tuple[str, timedelta, timedelta], ...]] = {
    # The first step keeps its "1h" key: the Loops loop listens for `kd_abandoned_checkout_1h`.
    # It now fires 30 minutes after the first checkout view (sweep runs every 5 minutes).
    "abandoned_checkout": (("1h", timedelta(minutes=30), timedelta(hours=12)),
                           ("24h", timedelta(hours=24), timedelta(hours=72))),
    "winback": (("14d", timedelta(days=14), timedelta(days=21)),
                ("30d", timedelta(days=30), timedelta(days=40))),
}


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


def event_name(campaign: str, step: str) -> str:
    """The Loops event a loop is triggered by, e.g. `kd_abandoned_checkout_1h`."""
    return f"kd_{campaign}_{step}"


@dataclass(frozen=True)
class CampaignEvent:
    campaign: str
    step: str
    email: str
    properties: dict[str, Any]

    @property
    def name(self) -> str:
        return event_name(self.campaign, self.step)


def due_campaign_events(settings: FunnelSettings, consent: ConsentStore, *, price_line: str,
                        now: datetime | None = None) -> list[CampaignEvent]:
    """Every campaign event due now, to subscribers already synced to Loops, minus anything
    already recorded as sent. Properties carry links and the price line, never quiz answers."""
    now = now or datetime.now(timezone.utc)
    out: list[CampaignEvent] = []
    for email, anchor in abandoned_checkout_candidates(
            settings.database_abspath, settings.billing_database_abspath, now):
        for step in _due_step("abandoned_checkout", anchor, now):
            if consent.is_synced_subscriber(email) and not consent.already_sent(
                    email, "abandoned_checkout", step):
                out.append(CampaignEvent("abandoned_checkout", step, email, {
                    "resumeUrl": f"{settings.public_url}/preview",
                    "priceLine": price_line.rstrip(". ") + "."}))
    for email, anchor in winback_candidates(settings.billing_database_abspath):
        for step in _due_step("winback", anchor, now):
            if consent.is_synced_subscriber(email) and not consent.already_sent(
                    email, "winback", step):
                out.append(CampaignEvent("winback", step, email, {
                    "restartUrl": f"{settings.public_url}/"}))
    return out


@dataclass
class CampaignReport:
    dry_run: bool
    reason: str = ""
    fired: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"dry_run": self.dry_run, "reason": self.reason, "fired": self.fired,
                "errors": self.errors}


def campaign_readiness(settings: FunnelSettings) -> str:
    if not settings.campaigns_enabled:
        return "KD_CAMPAIGNS_ENABLED is off"
    return sync_readiness(settings)


def fire_campaign_events(settings: FunnelSettings, consent: ConsentStore, *, price_line: str,
                         client: LoopsClient | None = None,
                         now: datetime | None = None) -> CampaignReport:
    """Send the due events to Loops. Each send is claimed before the call (so two runs cannot
    both fire it) and released if the call fails (so the next run retries)."""
    reason = campaign_readiness(settings)
    report = CampaignReport(dry_run=bool(reason), reason=reason)
    due = due_campaign_events(settings, consent, price_line=price_line, now=now)
    if report.dry_run:
        report.fired = [f"{event.name} -> {event.email}" for event in due]
        return report
    client = client or _client(settings)
    for event in due:
        if not consent.record_send(event.email, event.campaign, event.step):
            continue
        try:
            client.send_event(event.email, event.name, event.properties,
                              idempotency_key=f"{event.name}:{event.email}")
        except Exception as exc:
            consent.release_send(event.email, event.campaign, event.step)
            log.warning("campaign event %s for %s failed: %s", event.name, event.email, exc)
            report.errors.append(f"{event.name} -> {event.email}: {exc}")
            continue
        report.fired.append(f"{event.name} -> {event.email}")
    return report
