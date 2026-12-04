"""One contact's timeline: every recorded moment, oldest first, from the funnel's own tables.

    python -m crm.timeline --brand kegeldoc --email someone@example.com
    python -m crm.timeline --brand kegeldoc --contact-id 3f2a... [--responses P --billing P]

The timeline is a query, not a copy. The contact (its visitor keys and email) comes from
`crm.sqlite3`, written by `crm.build`; the moments come from the funnel's two SQLite files,
opened as `crm.build.open_source` opens them (no write is ever issued), plus the CRM's own
`contact_stage_history`. So a timeline is as fresh as the funnel, while the contact list is
as fresh as the last build.

Sources and how they are labelled (`source`):

  * `funnel`  `funnel_responses` status rows (quiz progress; a run of identical statuses is one
              item with a `count`) and the `trial_events` the app records itself.
  * `stripe`  `trial_events` written from a Stripe webhook: money, disputes, Radar, expiry.
  * `resend`  `funnel_notifications`: a transactional email sent (receipt, notices, decline).
  * `loops`   `marketing_sends` (a campaign event fired) and `marketing_consent_events`.
  * `crm`     `contact_stage_history`: the stage the CRM build saw change.

What is left out on purpose: quiz answers (`answers_json`, `notes_json`), IP addresses and user
agents. The timeline is shown in the Web UI, and none of those help anyone read a contact.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crm.build import (  # noqa: E402
    BRANDS, DEFAULT_OUT, BuildError, _has_table, normalise, open_source,
)

#: `trial_events` names that arrive from a Stripe webhook rather than from a page the app served.
STRIPE_EVENTS = frozenset({
    "trial_paid", "rebill_succeeded", "rebill_declined", "rebill_decline_terminal",
    "refund_issued", "dispute_created", "radar_early_warning", "checkout_expired",
})

#: `trial_events.detail_json` keys worth showing. Anything else (and the whole of a key not
#: listed) stays in the funnel's table.
_DETAIL_KEYS = ("utm", "via", "live", "stripe_event", "event_type", "dispute_status",
                "previous_period_end", "subscription_id")

DEFAULT_LIMIT = 500


@dataclass(frozen=True)
class Item:
    occurred_at: str
    source: str
    kind: str
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"occurred_at": self.occurred_at, "source": self.source, "kind": self.kind,
                "detail": self.detail}


@dataclass(frozen=True)
class Timeline:
    contact: dict[str, Any]
    items: list[Item]
    truncated: bool

    def as_dict(self) -> dict[str, Any]:
        return {"contact": self.contact, "items": [i.as_dict() for i in self.items],
                "truncated": self.truncated}


class ContactNotFound(LookupError):
    """No contact in `crm.sqlite3` for that brand and id or email."""


def find_contact(crm_db: Path, brand: str, *, contact_id: str = "",
                 email: str = "") -> dict[str, Any]:
    if not (contact_id or email):
        raise ValueError("give a contact id or an email")
    if not crm_db.is_file():
        raise BuildError(f"no CRM database at {crm_db}: run `python -m crm.build` first")
    conn = sqlite3.connect(f"file:{crm_db.as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        if contact_id:
            row = conn.execute("select * from contacts where brand = ? and contact_id = ?",
                               (brand, contact_id)).fetchone()
        else:
            row = conn.execute("select * from contacts where brand = ? and email = ?",
                               (brand, normalise(email))).fetchone()
        if row is None:
            raise ContactNotFound(f"no {brand} contact for {contact_id or normalise(email)}")
        contact = dict(row)
        history = conn.execute(
            "select stage, previous_stage, recorded_at from contact_stage_history "
            "where contact_id = ? order by recorded_at, id", (contact["contact_id"],)).fetchall()
    finally:
        conn.close()
    contact["visitor_keys"] = json.loads(contact.pop("visitor_keys_json") or "[]")
    contact["flags"] = json.loads(contact.pop("flags_json") or "[]")
    contact["last_touch"] = json.loads(contact.pop("last_touch_json") or "{}")
    contact["_history"] = [dict(h) for h in history]
    return contact


def _in(keys: list[str]) -> str:
    return ", ".join("?" for _ in keys)


def _json(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _response_items(conn: sqlite3.Connection, keys: list[str]) -> list[Item]:
    if not keys or not _has_table(conn, "funnel_responses"):
        return []
    items: list[Item] = []
    last: tuple[str, str] | None = None  # (visitor, status) of the run being collapsed
    for row in conn.execute(
            f"select visitor_key, occurred_at, status, step from funnel_responses "
            f"where visitor_key in ({_in(keys)}) order by visitor_key, occurred_at, id", keys):
        run = (row["visitor_key"], row["status"])
        if run == last:
            prev = items[-1]
            prev.detail["count"] += 1
            prev.detail["last_at"] = row["occurred_at"]
            prev.detail["step"] = max(prev.detail["step"], row["step"])
            continue
        last = run
        items.append(Item(row["occurred_at"], "funnel", f"quiz_{row['status']}",
                          {"visitor_key": row["visitor_key"], "step": row["step"],
                           "count": 1, "last_at": row["occurred_at"]}))
    return items


def _consent_items(conn: sqlite3.Connection, email: str) -> list[Item]:
    items: list[Item] = []
    if not email:
        return items
    if _has_table(conn, "marketing_consent_events"):
        for row in conn.execute("select event, occurred_at, source from marketing_consent_events "
                                "where email = ?", (email,)):
            items.append(Item(row["occurred_at"], "loops", f"consent_{row['event']}",
                              {"via": row["source"]}))
    if _has_table(conn, "marketing_sends"):
        for row in conn.execute("select campaign, step, sent_at from marketing_sends "
                                "where email = ?", (email,)):
            items.append(Item(row["sent_at"], "loops", "campaign_sent",
                              {"campaign": row["campaign"], "step": row["step"]}))
    return items


def _billing_items(conn: sqlite3.Connection, keys: list[str]) -> list[Item]:
    items: list[Item] = []
    if not keys:
        return items
    if _has_table(conn, "trial_events"):
        for row in conn.execute(
                f"select occurred_at, visitor_key, event, amount_minor, refunded_minor, currency, "
                f"card_funding, reference_id, detail_json from trial_events "
                f"where visitor_key in ({_in(keys)})", keys):
            raw = _json(row["detail_json"])
            detail: dict[str, Any] = {k: raw[k] for k in _DETAIL_KEYS if raw.get(k)}
            for col in ("amount_minor", "refunded_minor"):
                if row[col]:
                    detail[col] = row[col]
            if row["amount_minor"] or row["refunded_minor"]:
                detail["currency"] = row["currency"]
            for col in ("card_funding", "reference_id"):
                if row[col]:
                    detail[col] = row[col]
            detail["visitor_key"] = row["visitor_key"]
            source = "stripe" if row["event"] in STRIPE_EVENTS else "funnel"
            items.append(Item(row["occurred_at"], source, row["event"], detail))
    if _has_table(conn, "funnel_notifications"):
        for row in conn.execute(f"select kind, sent_at, detail from funnel_notifications "
                                f"where visitor_key in ({_in(keys)})", keys):
            items.append(Item(row["sent_at"], "resend", f"email_{row['kind']}",
                              {"detail": row["detail"]} if row["detail"] else {}))
    if _has_table(conn, "funnel_save_offer_events"):
        for row in conn.execute(f"select event, occurred_at, detail_json "
                                f"from funnel_save_offer_events "
                                f"where visitor_key in ({_in(keys)})", keys):
            items.append(Item(row["occurred_at"], "funnel", f"save_offer_{row['event']}",
                              _json(row["detail_json"])))
    return items


def timeline(crm_db: Path, brand: str, responses_db: Path, billing_db: Path, *,
             contact_id: str = "", email: str = "", limit: int = DEFAULT_LIMIT) -> Timeline:
    """The contact plus its moments, oldest first. With more than `limit`, the newest are kept."""
    contact = find_contact(crm_db, brand, contact_id=contact_id, email=email)
    keys = list(contact["visitor_keys"])
    items = [Item(h["recorded_at"], "crm", "stage_changed",
                  {"stage": h["stage"], "from": h["previous_stage"]})
             for h in contact.pop("_history")]
    responses = open_source(responses_db)
    try:
        items += _response_items(responses, keys)
        items += _consent_items(responses, contact["email"])
    finally:
        responses.close()
    billing = open_source(billing_db)
    try:
        items += _billing_items(billing, keys)
    finally:
        billing.close()
    items.sort(key=lambda i: (i.occurred_at, i.source, i.kind))
    truncated = len(items) > limit
    return Timeline(contact=contact, items=items[-limit:] if truncated else items,
                    truncated=truncated)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m crm.timeline",
                                     description=__doc__.split("\n")[0])
    parser.add_argument("--brand", required=True, choices=sorted(BRANDS))
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--email")
    who.add_argument("--contact-id")
    parser.add_argument("--responses", type=Path)
    parser.add_argument("--billing", type=Path)
    parser.add_argument("--crm", type=Path,
                        default=Path(os.environ.get("CRM_DB_PATH") or DEFAULT_OUT))
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    responses, billing = BRANDS[args.brand]
    try:
        result = timeline(args.crm, args.brand, args.responses or responses,
                          args.billing or billing, contact_id=args.contact_id or "",
                          email=args.email or "", limit=max(1, args.limit))
    except (BuildError, ContactNotFound, ValueError) as exc:
        print(f"crm timeline failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
