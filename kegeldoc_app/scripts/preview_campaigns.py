"""Write every draft marketing email to an outbox folder as .eml, for review. Sends nothing.

    ../backend/.venv/bin/python scripts/preview_campaigns.py [OUT_DIR]

Uses a placeholder address and placeholder sender/secret when the real ones are unset, so it
runs on a laptop with no marketing configuration. No database is read and no provider is called.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import marketing                       # noqa: E402
from config import FunnelSettings      # noqa: E402
from funnel_copy import build_copy     # noqa: E402


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "marketing_preview"
    out.mkdir(parents=True, exist_ok=True)
    settings = FunnelSettings.from_env()
    settings = replace(
        settings,
        marketing_from=settings.marketing_from or "hello@news.kegeldoc.fit",
        unsub_secret=settings.unsub_secret or "preview-only-secret",
    )
    sender = marketing.marketing_sender(settings)
    to = "preview@example.com"
    price_line = build_copy(settings).price_line
    drafts = [marketing.abandoned_checkout_email(settings, email=to, step=step,
                                                 price_line=price_line)
              for step in ("1h", "24h")]
    drafts += [marketing.winback_email(settings, email=to, step=step) for step in ("14d", "30d")]
    for email in drafts:
        name = email.headers["X-Funnel-Email"]
        path = out / f"{name}.eml"
        path.write_bytes(bytes(email.to_message(sender=sender)))
        print(path)


if __name__ == "__main__":
    main()
