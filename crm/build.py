"""Build the CRM read model for one brand: contacts and stage history in `crm.sqlite3`.

    python -m crm.build --brand kegeldoc
    python -m crm.build --brand routinelab --responses PATH --billing PATH --out PATH

Reads a funnel app's two SQLite files and never writes to them. The open is `mode=rw` with no
write ever issued, for the reason `scripts/export_lane_c_metrics.open_read_only` gives (a plain
`ro` open refuses a database with a hot journal); the funnel keeps serving while this runs.

Sources, per brand:

  * responses file: `funnel_responses` (first/last seen, referrer, kegeldoc's `/email` step as
    `_email` in `answers_json`) and `marketing_consent` (opt-in, unsubscribe, visitor link).
  * billing file: `trial_events` (event names, `lp_view` UTM in `detail_json.utm`, money) and
    `funnel_subscriptions` (status, Stripe ids, email, plan, dates).

Identity: one contact per (brand, normalised email). Every visitor key that any source ties to
that email joins the contact. Visitors with no email are left out unless `--include-anonymous`
is given: every cookie-less bot hit is a fresh visitor key, so they would be most of the table and
none of the people. Their stage is `visitor` / `checkout_started` when included.

Each build replaces the brand's `contacts` rows in one transaction and appends a
`contact_stage_history` row only for a contact whose stage differs from the last build (or that is
new). So re-running on unchanged data writes no history, and `recorded_at` is the build time of
the first build that saw the stage, not the moment the customer moved: the timer interval is the
resolution.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # `python crm/build.py` as well as `python -m crm.build`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crm.stages import ContactFacts, flags, lifecycle_stage  # noqa: E402

PACKAGE_DIR = Path(__file__).resolve().parent

#: Production locations (each unit's systemd StateDirectory). Overridable per run.
BRANDS = {
    "routinelab": (Path("/var/lib/funnel-app/responses.sqlite3"),
                   Path("/var/lib/funnel-app/billing.sqlite3")),
    "kegeldoc": (Path("/var/lib/kegeldoc-app/responses.sqlite3"),
                 Path("/var/lib/kegeldoc-app/billing.sqlite3")),
}

#: Output file: `CRM_DB_PATH` if set, else the installed timer's file when it exists (so a
#: reader on the VPS needs no extra setting), else under the package (`data/` is git-ignored).
DEFAULT_OUT = PACKAGE_DIR / "data" / "crm.sqlite3"
INSTALLED_DB = Path("/var/lib/sirius-crm/crm.sqlite3")


def crm_db_path() -> Path:
    configured = os.environ.get("CRM_DB_PATH", "").strip()
    if configured:
        return Path(configured)
    return INSTALLED_DB if INSTALLED_DB.is_file() else DEFAULT_OUT


def source_paths(brand: str) -> tuple[Path, Path]:
    """(responses, billing) for a brand: `CRM_<BRAND>_RESPONSES_DB` / `CRM_<BRAND>_BILLING_DB`
    when set, else the production StateDirectory paths in `BRANDS`."""
    responses, billing = BRANDS[brand]
    prefix = f"CRM_{brand.upper()}_"
    return (Path(os.environ.get(prefix + "RESPONSES_DB", "").strip() or responses),
            Path(os.environ.get(prefix + "BILLING_DB", "").strip() or billing))

UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
EMAIL_KEY = "_email"
_MONEY_IN = ("trial_paid", "rebill_succeeded")

_SCHEMA = """
create table if not exists contacts (
  contact_id          text primary key,
  brand               text not null,
  email               text not null default '',
  visitor_keys_json   text not null default '[]',
  stripe_customer_id  text not null default '',
  subscription_id     text not null default '',
  subscription_status text not null default '',
  first_seen_at       text not null default '',
  last_seen_at        text not null default '',
  utm_source          text not null default '',
  utm_medium          text not null default '',
  utm_campaign        text not null default '',
  utm_content         text not null default '',
  utm_term            text not null default '',
  referrer            text not null default '',
  last_touch_json     text not null default '{}',
  lifecycle_stage     text not null,
  stage_changed_at    text not null,
  flags_json          text not null default '[]',
  marketing_opt_in    integer not null default 0,
  unsubscribed_at     text not null default '',
  plan                text not null default '',
  trial_end           text not null default '',
  current_period_end  text not null default '',
  paid_total_minor    integer not null default 0,
  refunded_minor      integer not null default 0,
  currency            text not null default '',
  card_funding        text not null default '',
  built_at            text not null
);
create index if not exists contacts_brand_stage_idx on contacts (brand, lifecycle_stage);
create index if not exists contacts_email_idx on contacts (email);

create table if not exists contact_stage_history (
  id              integer primary key autoincrement,
  contact_id      text not null,
  brand           text not null,
  stage           text not null,
  previous_stage  text not null default '',
  recorded_at     text not null
);
create index if not exists contact_stage_history_idx
  on contact_stage_history (brand, recorded_at);
create index if not exists contact_stage_history_contact_idx
  on contact_stage_history (contact_id, recorded_at);
"""

_COLUMNS = (
    "contact_id", "brand", "email", "visitor_keys_json", "stripe_customer_id",
    "subscription_id", "subscription_status", "first_seen_at", "last_seen_at", *UTM_KEYS,
    "referrer", "last_touch_json", "lifecycle_stage", "stage_changed_at", "flags_json",
    "marketing_opt_in", "unsubscribed_at", "plan", "trial_end", "current_period_end",
    "paid_total_minor", "refunded_minor", "currency", "card_funding", "built_at",
)


class BuildError(RuntimeError):
    """A source is missing or unreadable. The message is safe to print."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalise(email: Any) -> str:
    return str(email or "").strip().lower()


def contact_id(brand: str, key: str) -> str:
    return hashlib.sha256(f"{brand}\x00{key}".encode()).hexdigest()[:20]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def open_source(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise BuildError(f"no database at {path}: has the funnel app run there?")
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=rw", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("select 1 from sqlite_master where type = 'table' and name = ?",
                        (table,)).fetchone() is not None


def _rows(conn: sqlite3.Connection, table: str, sql: str) -> list[sqlite3.Row]:
    """All rows of an optional table, or none: a fresh funnel may not have created it yet."""
    return conn.execute(sql).fetchall() if _has_table(conn, table) else []


def _json(text: Any) -> Any:
    try:
        return json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}


def _answers_email(answers_json: str) -> str:
    """kegeldoc stores the `/email` step as `_email: [value]` (form-list shape)."""
    answers = _json(answers_json)
    value = answers.get(EMAIL_KEY) if isinstance(answers, dict) else None
    if isinstance(value, list):
        value = value[0] if value else ""
    return normalise(value)


@dataclass
class Visitor:
    key: str
    first_seen: str = ""
    last_seen: str = ""
    referrer: str = ""
    answers_email: str = ""
    events: set[str] = field(default_factory=set)
    first_touch: tuple[str, dict[str, str]] | None = None  # (at, utm) of earliest lp_view
    last_touch: tuple[str, dict[str, str]] | None = None   # latest lp_view that carried UTM
    paid_minor: int = 0
    refunded_minor: int = 0
    currency: str = ""
    card_funding: str = ""
    checkout_trial_paid: bool = False
    backfill_trial_paid_minor: int = 0

    def seen(self, at: str) -> None:
        if at and (not self.first_seen or at < self.first_seen):
            self.first_seen = at
        if at and at > self.last_seen:
            self.last_seen = at


@dataclass
class Sources:
    visitors: dict[str, Visitor]
    subscriptions: list[dict[str, Any]]
    consent: list[dict[str, Any]]


def read_sources(responses_db: Path, billing_db: Path) -> Sources:
    visitors: dict[str, Visitor] = {}

    def visitor(key: str) -> Visitor:
        return visitors.setdefault(key, Visitor(key))

    responses = open_source(responses_db)
    try:
        for row in _rows(responses, "funnel_responses",
                         "select visitor_key, occurred_at, status, answers_json, referrer "
                         "from funnel_responses order by occurred_at, id"):
            if not row["visitor_key"]:
                continue
            v = visitor(row["visitor_key"])
            v.seen(row["occurred_at"])
            v.events.add(row["status"])
            if row["referrer"] and not v.referrer:
                v.referrer = row["referrer"]
            email = _answers_email(row["answers_json"])
            if email:
                v.answers_email = email  # latest wins: ordered by time
        consent = [dict(r) for r in _rows(
            responses, "marketing_consent",
            "select email, visitor_key, opted_in, unsubscribed_at, consent_at "
            "from marketing_consent")]
    finally:
        responses.close()

    billing = open_source(billing_db)
    try:
        for row in _rows(billing, "trial_events",
                         "select occurred_at, visitor_key, event, amount_minor, refunded_minor, "
                         "currency, card_funding, detail_json from trial_events "
                         "order by occurred_at, id"):
            if not row["visitor_key"]:
                continue
            v = visitor(row["visitor_key"])
            at, event = row["occurred_at"], row["event"]
            v.seen(at)
            v.events.add(event)
            detail = _json(row["detail_json"])
            detail = detail if isinstance(detail, dict) else {}
            if event == "lp_view":
                utm = detail.get("utm") if isinstance(detail.get("utm"), dict) else {}
                utm = {k: str(utm[k]) for k in UTM_KEYS if utm.get(k)}
                if v.first_touch is None:
                    v.first_touch = (at, utm)
                if utm:
                    v.last_touch = (at, utm)
            if event == "trial_paid" and detail.get("via") == "backfill":
                # Recorded on refund when the checkout capture row is missing; counted only if
                # it really is missing, so one trial is never two payments.
                v.backfill_trial_paid_minor += int(row["amount_minor"] or 0)
            elif event in _MONEY_IN:
                v.paid_minor += int(row["amount_minor"] or 0)
                v.checkout_trial_paid = v.checkout_trial_paid or event == "trial_paid"
            elif event == "refund_issued":
                v.refunded_minor += int(row["refunded_minor"] or 0)
            if row["currency"]:
                v.currency = row["currency"]
            if row["card_funding"] and row["card_funding"] != "unknown":
                v.card_funding = row["card_funding"]
        subscriptions = [dict(r) for r in _rows(
            billing, "funnel_subscriptions", "select * from funnel_subscriptions")]
    finally:
        billing.close()

    for v in visitors.values():
        if not v.checkout_trial_paid:
            v.paid_minor += v.backfill_trial_paid_minor
    for sub in subscriptions:
        visitor(sub["visitor_key"]).seen(sub.get("created_at", ""))
    return Sources(visitors=visitors, subscriptions=subscriptions, consent=consent)


# ---------------------------------------------------------------------------
# Grouping visitors into contacts
# ---------------------------------------------------------------------------

def _pick_subscription(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A live subscription beats an ended one; among equals, the newest."""
    if not rows:
        return None
    return max(rows, key=lambda r: (r.get("status") != "canceled", r.get("created_at", ""),
                                    r.get("updated_at", "")))


def contacts_for(brand: str, src: Sources, *, include_anonymous: bool,
                 built_at: str) -> list[dict[str, Any]]:
    """One row per contact, in the `contacts` column shape minus the stage-history fields."""
    # visitor key -> email. A subscription's email outranks the quiz email (it is the address the
    # receipt went to), which outranks a consent row's link.
    email_of: dict[str, str] = {}
    for c in src.consent:
        if c.get("visitor_key") and normalise(c["email"]):
            email_of[c["visitor_key"]] = normalise(c["email"])
    for v in src.visitors.values():
        if v.answers_email:
            email_of[v.key] = v.answers_email
    subs_by_visitor: dict[str, list[dict[str, Any]]] = {}
    for s in src.subscriptions:
        subs_by_visitor.setdefault(s["visitor_key"], []).append(s)
        if normalise(s.get("email")):
            email_of[s["visitor_key"]] = normalise(s["email"])

    groups: dict[str, list[str]] = {}
    for key in src.visitors:
        email = email_of.get(key, "")
        if email or include_anonymous:
            groups.setdefault(email or f"visitor:{key}", []).append(key)
    consent_by_email = {normalise(c["email"]): c for c in src.consent if normalise(c["email"])}
    for email in consent_by_email:
        groups.setdefault(email, [])  # opted in with no visitor row we can see

    out = []
    for group_key, keys in sorted(groups.items()):
        email = "" if group_key.startswith("visitor:") else group_key
        vs = [src.visitors[k] for k in sorted(keys)]
        sub = _pick_subscription([s for k in keys for s in subs_by_visitor.get(k, [])])
        consent = consent_by_email.get(email)
        events = set().union(*(v.events for v in vs)) if vs else set()
        facts = ContactFacts.of(has_email=bool(email),
                                subscription_status=(sub or {}).get("status", ""),
                                events=events)
        touches = [v.first_touch for v in vs if v.first_touch]
        first_touch = min(touches, key=lambda t: t[0])[1] if touches else {}
        lasts = [v.last_touch for v in vs if v.last_touch]
        last_touch = max(lasts, key=lambda t: t[0])[1] if lasts else {}
        firsts = [v.first_seen for v in vs if v.first_seen]
        seen_lasts = [v.last_seen for v in vs if v.last_seen]
        if consent and consent.get("consent_at"):
            firsts.append(consent["consent_at"])
        funding = {v.card_funding for v in vs if v.card_funding}
        out.append({
            "contact_id": contact_id(brand, group_key),
            "brand": brand,
            "email": email,
            "visitor_keys_json": json.dumps(sorted(keys)),
            "stripe_customer_id": (sub or {}).get("customer_id", ""),
            "subscription_id": (sub or {}).get("subscription_id", ""),
            "subscription_status": facts.subscription_status,
            "first_seen_at": min(firsts) if firsts else "",
            "last_seen_at": max(seen_lasts) if seen_lasts else "",
            **{k: first_touch.get(k, "") for k in UTM_KEYS},
            "referrer": next((v.referrer for v in sorted(vs, key=lambda v: v.first_seen)
                              if v.referrer), ""),
            "last_touch_json": json.dumps(last_touch, sort_keys=True),
            "lifecycle_stage": lifecycle_stage(facts),
            "flags_json": json.dumps(list(flags(facts))),
            "marketing_opt_in": int(bool(consent and consent.get("opted_in")
                                         and not consent.get("unsubscribed_at"))),
            "unsubscribed_at": (consent or {}).get("unsubscribed_at", "") or "",
            "plan": (sub or {}).get("plan", ""),
            "trial_end": (sub or {}).get("trial_end", ""),
            "current_period_end": (sub or {}).get("current_period_end", ""),
            "paid_total_minor": sum(v.paid_minor for v in vs),
            "refunded_minor": sum(v.refunded_minor for v in vs),
            "currency": next((v.currency for v in vs if v.currency), "")
                        or (sub or {}).get("currency", ""),
            "card_funding": "prepaid" if "prepaid" in funding else
                            (sorted(funding)[0] if funding else ""),
            "built_at": built_at,
        })
    return out


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BuildResult:
    brand: str
    contacts: int
    stage_changes: int
    by_stage: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {"brand": self.brand, "contacts": self.contacts,
                "stage_changes": self.stage_changes, "by_stage": self.by_stage}


def open_crm(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode = wal")
    conn.executescript(_SCHEMA)
    return conn


def write_contacts(conn: sqlite3.Connection, brand: str, rows: Iterable[dict[str, Any]],
                   *, now: str) -> int:
    """Replace the brand's contacts; append history for new or changed stages. One transaction."""
    rows = list(rows)
    previous = {r["contact_id"]: (r["lifecycle_stage"], r["stage_changed_at"]) for r in
                conn.execute("select contact_id, lifecycle_stage, stage_changed_at "
                             "from contacts where brand = ?", (brand,))}
    changes = 0
    placeholders = ", ".join("?" for _ in _COLUMNS)
    with conn:
        conn.execute("delete from contacts where brand = ?", (brand,))
        for row in rows:
            old_stage, old_changed = previous.get(row["contact_id"], ("", ""))
            if row["lifecycle_stage"] == old_stage:
                row["stage_changed_at"] = old_changed
            else:
                row["stage_changed_at"] = now
                conn.execute(
                    "insert into contact_stage_history "
                    "(contact_id, brand, stage, previous_stage, recorded_at) "
                    "values (?, ?, ?, ?, ?)",
                    (row["contact_id"], brand, row["lifecycle_stage"], old_stage, now))
                changes += 1
            conn.execute(f"insert into contacts ({', '.join(_COLUMNS)}) values ({placeholders})",
                         [row[c] for c in _COLUMNS])
    return changes


def build(brand: str, responses_db: Path, billing_db: Path, out: Path, *,
          include_anonymous: bool = False, now: str | None = None) -> BuildResult:
    now = now or utc_now()
    rows = contacts_for(brand, read_sources(responses_db, billing_db),
                        include_anonymous=include_anonymous, built_at=now)
    conn = open_crm(out)
    try:
        changes = write_contacts(conn, brand, rows, now=now)
    finally:
        conn.close()
    by_stage: dict[str, int] = {}
    for row in rows:
        by_stage[row["lifecycle_stage"]] = by_stage.get(row["lifecycle_stage"], 0) + 1
    return BuildResult(brand=brand, contacts=len(rows), stage_changes=changes,
                       by_stage=dict(sorted(by_stage.items())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m crm.build", description=__doc__.split("\n")[0])
    parser.add_argument("--brand", required=True, choices=sorted(BRANDS))
    parser.add_argument("--responses", type=Path, help="funnel responses.sqlite3")
    parser.add_argument("--billing", type=Path, help="funnel billing.sqlite3")
    parser.add_argument("--out", type=Path,
                        default=crm_db_path())
    parser.add_argument("--include-anonymous", action="store_true",
                        help="also keep visitors with no email (one contact per visitor key)")
    args = parser.parse_args(argv)
    responses, billing = source_paths(args.brand)
    try:
        result = build(args.brand, args.responses or responses, args.billing or billing,
                       args.out, include_anonymous=args.include_anonymous)
    except (BuildError, ValueError, sqlite3.Error) as exc:
        print(f"crm build failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result.as_dict(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
