# kegeldoc email marketing — plan (approved 2026-12-02, revised for Resend + Loops)

Sirius-wide split: **Resend = transactional** (receipts, renewal notices, decline, cancellation,
over `FUNNEL_SMTP_URL` from `billing@kegeldoc.fit`). **Loops = marketing** (contacts, campaigns,
loops). Nothing mails until the operator enables it and publishes the loop in Loops.

## 1. Consent capture (`POST /email`) — built
- Unticked checkbox: "Send me tips and offers from kegeldoc by email. Unsubscribe any time."
- A tick writes `marketing_consent` (wording, timestamp, IP, user agent) plus an audit row in
  `marketing_consent_events` (responses SQLite). Unticked records nothing. Transactional mail
  never reads this.
- Privacy page states marketing is opt-in and only the address goes to the sending service.

## 2. Sending identity — operator, in Loops
- kegeldoc's own Loops team; sending subdomain e.g. `mail.kegeldoc.fit` (Loops' SPF/DKIM/MX,
  separate from Resend's `send.` records). `billing@` stays on Resend for receipts only.

## 3. Contact sync + unsubscribe — built
- `POST /ops/sync-contacts` (`X-Ops-Token`): `PUT /v1/contacts/update` with
  `{email, subscribed, source, mailingLists}` only. Dry run unless `KD_MARKETING_ENABLED` and
  `KD_LOOPS_API_KEY`.
- `POST /webhooks/loops` (signature-checked, 300 s tolerance, deduped by webhook id):
  unsubscribe / hard bounce / spam report / contact.unsubscribed → local unsubscribe;
  `email.resubscribed` → opt-in. A later sync never resubscribes anyone Loops dropped.
- Loops puts its own unsubscribe link in every email; `/u/{token}` stays as a fallback.

## 4. Campaigns — built (events), copy drafted for review
- The app decides who and when; Loops holds the copy. Events: `kd_abandoned_checkout_1h`,
  `kd_abandoned_checkout_24h`, `kd_winback_14d`, `kd_winback_30d`. Properties are links and
  the price line only. Drafts: `docs/EMAIL_CAMPAIGN_DRAFTS.md`.
- `POST /ops/fire-campaigns` (`X-Ops-Token`): dry run unless `KD_CAMPAIGNS_ENABLED` too. Only
  to subscribers already synced; each step claimed once, released on failure; Idempotency-Key.
- `kegeldoc-marketing.timer` (every 5 min; first abandoned email 30 min after checkout) runs sync then fire on the VPS since 2026-12-03.

## Operator steps before go-live
Create the Loops team, verify the sending domain, create the API key, the webhook
(`https://kegeldoc.fit/webhooks/loops`, events: email.unsubscribed, email.resubscribed,
email.hardBounced, email.spamReported, contact.unsubscribed) and optionally a list; build the
four loops from the drafts; set the env vars; deploy; send one test to check the unsubscribe
link and List-Unsubscribe header; then enable the switches.
