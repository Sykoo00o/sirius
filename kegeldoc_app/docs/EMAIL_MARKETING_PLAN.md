# kegeldoc email marketing — plan (draft for approval, 2026-12-02)

Nothing here sends mail or creates provider resources until you say so.

## 1. Consent capture (`POST /email`)
- Add an **unticked** checkbox under the email field on `templates/email.html`:
  "Send me tips and offers from kegeldoc. Unsubscribe any time." (wording is yours to edit).
- New table `marketing_consent` in the existing responses SQLite file (`storage.py`):
  `email` (lower-cased, primary key), `visitor_key`, `opted_in` (0/1), `consent_text` (the exact
  checkbox wording shown), `consent_at`, `source` (`email_step`), `ip`, `user_agent`,
  `unsubscribed_at`, `unsub_source`, `synced_at`, `sync_state`.
- Ticked → row with `opted_in=1, consent_at=now`. Unticked → no opt-in recorded (an existing
  opt-in is never cleared by an unticked resubmit, and never set by a default).
- An unsubscribe always wins: once `unsubscribed_at` is set, a later tick only re-opts in with a
  new timestamp if the person ticks the box again themselves.
- Transactional mail (receipt, renewal notice, decline, cancellation) is untouched and ignores
  this table entirely.
- Privacy page: one added line saying marketing email is opt-in and how to stop it.

## 2. Separate sending identity
- Marketing sends from `hello@news.kegeldoc.fit` (subdomain verified in Resend, own DKIM/SPF/
  return-path; DMARC `p=none` to start). `billing@kegeldoc.fit` stays receipts/notices only.
- New env vars (none hard-coded): `KD_MARKETING_FROM`, `KD_MARKETING_REPLY_TO`
  (support@kegeldoc.fit), `RESEND_API_KEY`, `RESEND_AUDIENCE_ID`, `KD_UNSUB_SECRET`
  (HMAC key for unsubscribe links), `KD_MARKETING_ENABLED` (default `false`).
- **Your steps (I will not do these without your go-ahead):** add `news.kegeldoc.fit` in Resend,
  add its DNS records in Cloudflare, create a Resend Audience, create a send-scoped API key.

## 3. Audience sync + unsubscribe
- New module `kegeldoc_app/marketing.py`:
  - `sync_audience()` pushes opted-in, not-unsubscribed contacts to the Resend Audience
    (`POST /audiences/{id}/contacts`), and marks unsubscribed ones `unsubscribed: true` there.
    Idempotent; records `synced_at`/`sync_state` per row. With `KD_MARKETING_ENABLED=false` or
    no key it is a dry run that reports what it would push.
  - Only the email address goes to Resend. **No quiz answers** (the privacy page promises the
    sexual/bladder-health answers are not used for advertising, so segmentation stays off them).
- Ops route `POST /ops/sync-audience` (same pattern as `/ops/send-notices`, same auth).
- Unsubscribe: `GET /u/{token}` (confirm page) and `POST /u/{token}` (RFC 8058 one-click),
  token = HMAC of the email, no login. Sets `unsubscribed_at` locally first, then flags it in
  Resend on the next sync. Every marketing email carries
  `List-Unsubscribe: <https://kegeldoc.fit/u/{token}>, <mailto:unsubscribe@news.kegeldoc.fit>` and
  `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, plus a visible footer link.
- Resend webhook for bounces/complaints → treated as unsubscribe (optional, phase 2; needs a
  webhook secret you would create).

## 4. First campaigns (drafts only)
- Builders in `marketing.py` return `Email` objects (same pattern as `mailer.py`) and a
  `scripts/preview_campaigns.py` writes them to the outbox as `.eml` for you to read.
- **Abandoned checkout**: opted-in visitors with an email and a `checkout_viewed` but no `paid`
  row, 1 h and 24 h later (2 emails max). Price wording comes from `claims.price_line` so it
  cannot drift from the paywall.
- **Win-back**: cancelled subscribers who opted in, ~14 and ~30 days after access ends.
- Copy is generic (no health answers quoted), and every medical-sounding line is flagged for
  your review. Sending is a separate step that needs your explicit approval per campaign.

## Tests
- Checkbox renders unticked; unticked submit records nothing; ticked records timestamp + text.
- Unsubscribe token round-trip, bad token rejected, one-click POST works, unsubscribe beats
  later sync, re-tick after unsubscribe.
- Sync selects only opted-in & not-unsubscribed; dry-run makes no HTTP call; payload holds
  email only; HTTP layer mocked.
- Campaign emails carry List-Unsubscribe headers and the marketing From, never `billing@`.

## Out of scope until you approve
Creating Resend domain/audience/key/webhook, DNS changes, deploy, any real send.
