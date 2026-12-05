"""Read-only questions over `crm.sqlite3`: the contact list, stage counts, and finding a contact.

What the Web UI (`agui_gateway` agent `crm`) asks. Opens the CRM file `mode=ro`; nothing here
reads the funnels' own files (that is `crm.timeline`) or writes anything.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from crm.build import BRANDS, BuildError, normalise
from crm.stages import STAGES

MAX_LIMIT = 200

#: Columns the contact list shows. Ids for drilling in, the stage and why, where they came from.
LIST_COLUMNS = ("contact_id", "brand", "email", "lifecycle_stage", "stage_changed_at",
                "flags_json", "utm_source", "utm_campaign", "utm_content", "first_seen_at",
                "last_seen_at", "paid_total_minor", "refunded_minor", "currency",
                "marketing_opt_in")


class AmbiguousContact(LookupError):
    """The email is a contact in more than one brand; the caller must name the brand."""


@contextmanager
def _open(crm_db: Path) -> Iterator[sqlite3.Connection]:
    if not crm_db.is_file():
        raise BuildError(f"no CRM database at {crm_db}: run `python -m crm.build` first")
    conn = sqlite3.connect(f"file:{crm_db.as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _check(brand: str = "", stage: str = "") -> None:
    if brand and brand not in BRANDS:
        raise ValueError(f"brand must be one of {', '.join(sorted(BRANDS))}")
    if stage and stage not in STAGES:
        raise ValueError(f"stage must be one of {', '.join(STAGES)}")


def list_contacts(crm_db: Path, *, brand: str = "", stage: str = "",
                  limit: int = 50) -> list[dict[str, Any]]:
    """Contacts, most recent stage change first. Empty `brand`/`stage` means all."""
    _check(brand, stage)
    limit = max(1, min(int(limit), MAX_LIMIT))
    where, args = [], []
    if brand:
        where.append("brand = ?")
        args.append(brand)
    if stage:
        where.append("lifecycle_stage = ?")
        args.append(stage)
    sql = (f"select {', '.join(LIST_COLUMNS)} from contacts "
           f"{'where ' + ' and '.join(where) if where else ''} "
           f"order by stage_changed_at desc, last_seen_at desc, contact_id limit ?")
    with _open(crm_db) as conn:
        rows = [dict(r) for r in conn.execute(sql, [*args, limit])]
    for row in rows:
        row["flags"] = json.loads(row.pop("flags_json") or "[]")
    return rows


def stage_summary(crm_db: Path, *, brand: str = "", since: str = "") -> dict[str, Any]:
    """Contacts per brand and stage now, and stage moves recorded on or after `since`
    (a `YYYY-MM-DD` day or ISO time; empty = all time)."""
    _check(brand)
    filt, args = ("where brand = ?", [brand]) if brand else ("", [])
    with _open(crm_db) as conn:
        built_at = conn.execute(f"select max(built_at) from contacts {filt}",
                                args).fetchone()[0] or ""
        now = conn.execute(f"select brand, lifecycle_stage as stage, count(*) as n "
                           f"from contacts {filt} group by brand, lifecycle_stage",
                           args).fetchall()
        move_filt = " and ".join(x for x in (filt.removeprefix("where "),
                                             "recorded_at >= ?" if since else "") if x)
        moves = conn.execute(
            f"select brand, previous_stage, stage, count(*) as n from contact_stage_history "
            f"{'where ' + move_filt if move_filt else ''} "
            f"group by brand, previous_stage, stage", [*args, *([since] if since else [])]
        ).fetchall()
    order = {s: i for i, s in enumerate(STAGES)}
    by_brand: dict[str, dict[str, int]] = {}
    for r in sorted(now, key=lambda r: (r["brand"], order.get(r["stage"], 99))):
        by_brand.setdefault(r["brand"], {})[r["stage"]] = r["n"]
    return {
        "since": since,
        "built_at": built_at,
        "contacts": {b: {"total": sum(s.values()), "by_stage": s} for b, s in by_brand.items()},
        "moves": [{"brand": r["brand"], "from": r["previous_stage"] or "(new)", "to": r["stage"],
                   "count": r["n"]}
                  for r in sorted(moves, key=lambda r: (r["brand"], order.get(r["stage"], 99),
                                                        r["previous_stage"]))],
    }


def resolve(crm_db: Path, *, email: str = "", contact_id: str = "",
            brand: str = "") -> tuple[str, str]:
    """(brand, contact_id) for an email or id. An email in two brands needs `brand`."""
    _check(brand)
    if not (email or contact_id):
        raise ValueError("give email=... or contact_id=...")
    sql, args = (("select brand, contact_id from contacts where contact_id = ?", [contact_id])
                 if contact_id else
                 ("select brand, contact_id from contacts where email = ?", [normalise(email)]))
    if brand:
        sql += " and brand = ?"
        args.append(brand)
    with _open(crm_db) as conn:
        rows = conn.execute(sql, args).fetchall()
    if not rows:
        raise LookupError(f"no contact for {contact_id or normalise(email)}"
                          + (f" in {brand}" if brand else ""))
    if len(rows) > 1:
        raise AmbiguousContact(f"{normalise(email)} is a contact in "
                               f"{', '.join(sorted(r['brand'] for r in rows))}: add brand=...")
    return rows[0]["brand"], rows[0]["contact_id"]
