"""Customer-list export for ad retargeting: SHA-256 hashed emails, one segment at a time.

    python -m crm.export --brand routinelab --stage checkout_started,lead > audience.csv

The file is the shape Meta (and TikTok and Google) accept for a customer-list audience: one
`email` column holding the SHA-256 hex of the trimmed, lowercased address. Plain addresses never
leave this module, so a file that is mailed around or left in Downloads exposes no one directly.

Always left out, whatever stages are asked for:

  * an address that unsubscribed from marketing email (`unsubscribed_at` set). They said no to
    being marketed to, and an ad that follows them is the complaint that sentence predicts;
  * anyone `disputed` or `refunded`, or flagged for a dispute, refund or Radar fraud warning. A
    chargeback customer shown the offer again is a second chargeback waiting to happen;
  * contacts with no email (there is nothing to match on).

kegeldoc is allowed but flagged (`SENSITIVE_BRANDS`): Meta's Business Tools terms forbid sending
health information, and a kegeldoc customer list says its members bought a pelvic-floor product.
The flag shows up in the filename, in `Audience.warning`, and on stderr from the CLI. Whether to
upload it is the operator's decision, per file.

Read-only: opens `crm.sqlite3` `mode=ro` through `crm.query`; nothing is sent anywhere.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crm.build import BRANDS, BuildError, crm_db_path, normalise  # noqa: E402
from crm.query import _open  # noqa: E402
from crm.stages import STAGES  # noqa: E402

#: Stages that may be exported. `disputed` and `refunded` never are.
EXPORTABLE_STAGES = tuple(s for s in STAGES if s not in ("disputed", "refunded"))
#: Flags that exclude a contact from every export.
EXCLUDING_FLAGS = frozenset({"disputed", "refunded", "fraud_warning"})
#: Brands whose customer list is itself health information under ad-platform terms.
SENSITIVE_BRANDS = frozenset({"kegeldoc"})
#: Meta will not build a customer-list audience under this many matched people.
META_MINIMUM = 100

SENSITIVE_WARNING = ("kegeldoc is a health product: Meta's Business Tools terms forbid uploading "
                     "health information, and this list says its members bought a pelvic-floor "
                     "product. Uploading it risks ad account restrictions. Your call, per file.")


@dataclass(frozen=True)
class Audience:
    brand: str
    stages: tuple[str, ...]
    rows: int
    excluded: dict[str, int]
    csv_text: str
    filename: str
    warning: str

    def summary(self) -> dict[str, object]:
        """Everything but the file itself, for a preview."""
        return {"brand": self.brand, "stages": list(self.stages), "rows": self.rows,
                "excluded": self.excluded, "filename": self.filename, "warning": self.warning,
                "sensitive": self.brand in SENSITIVE_BRANDS,
                "below_meta_minimum": self.rows < META_MINIMUM}


def hash_email(email: str) -> str:
    return hashlib.sha256(normalise(email).encode("utf-8")).hexdigest()


def parse_stages(value: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    raw = value.split(",") if isinstance(value, str) else list(value)
    stages = tuple(dict.fromkeys(s.strip() for s in raw if s and s.strip()))
    if not stages:
        raise ValueError("choose at least one stage")
    bad = [s for s in stages if s not in EXPORTABLE_STAGES]
    if bad:
        raise ValueError(f"stage(s) {', '.join(bad)} cannot be exported; choose from "
                         f"{', '.join(EXPORTABLE_STAGES)}")
    return stages


def build_audience(crm_db: Path, brand: str, stages: str | list[str] | tuple[str, ...], *,
                   today: str | None = None) -> Audience:
    if brand not in BRANDS:
        raise ValueError(f"brand must be one of {', '.join(sorted(BRANDS))}")
    wanted = parse_stages(stages)
    excluded = {"no_email": 0, "unsubscribed": 0, "dispute_refund_or_fraud": 0}
    hashes: set[str] = set()
    with _open(crm_db) as conn:
        rows = conn.execute(
            f"select email, unsubscribed_at, flags_json from contacts where brand = ? "
            f"and lifecycle_stage in ({', '.join('?' for _ in wanted)})",
            (brand, *wanted)).fetchall()
    for row in rows:
        if not normalise(row["email"]):
            excluded["no_email"] += 1
        elif row["unsubscribed_at"]:
            excluded["unsubscribed"] += 1
        elif EXCLUDING_FLAGS & set(json.loads(row["flags_json"] or "[]")):
            excluded["dispute_refund_or_fraud"] += 1
        else:
            hashes.add(hash_email(row["email"]))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["email"])
    for h in sorted(hashes):
        writer.writerow([h])
    day = today or datetime.now(timezone.utc).date().isoformat()
    sensitive = brand in SENSITIVE_BRANDS
    filename = (f"{brand}{'-SENSITIVE-HEALTH' if sensitive else ''}-"
                f"{'+'.join(wanted)}-{day}-sha256.csv")
    return Audience(brand=brand, stages=wanted, rows=len(hashes), excluded=excluded,
                    csv_text=out.getvalue(), filename=filename,
                    warning=SENSITIVE_WARNING if sensitive else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m crm.export",
                                     description=__doc__.split("\n")[0])
    parser.add_argument("--brand", required=True, choices=sorted(BRANDS))
    parser.add_argument("--stage", required=True,
                        help=f"comma-separated, from: {', '.join(EXPORTABLE_STAGES)}")
    parser.add_argument("--crm", type=Path, default=crm_db_path())
    args = parser.parse_args(argv)
    try:
        audience = build_audience(args.crm, args.brand, args.stage)
    except (BuildError, ValueError) as exc:
        print(f"crm export failed: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(audience.csv_text)
    print(json.dumps(audience.summary(), sort_keys=True), file=sys.stderr)
    if audience.warning:
        print(f"WARNING: {audience.warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
