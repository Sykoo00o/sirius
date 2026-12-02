# Daygo email marketing on Loops — plan (draft for approval, 2026-12-02)

Same design as kegeldoc (`kegeldoc_app/marketing.py`, commits 6582d7c, e8b371c), adapted to Daygo.
Resend = transactional (receipts etc., unchanged). Loops = marketing, in **Daygo's own Loops team**.
Nothing sends, and no Loops resource is created, without your go-ahead.

## Differences from kegeldoc
1. **Where consent is asked.** Daygo has no email step: the only email field is "Email for your
   receipt" on the live checkout page (`checkout_live.html` -> `POST /checkout/start`). The unticked
   box goes under that field. Consequence: while `FUNNEL_CHARGES_ENABLED=false` (today), that page
   isn't shown, so **no consent is collected until charges are on**.
2. **Abandoned checkout anchor.** Anchor = the time the visitor ticked the box and went to
   Stripe. If no subscription exists for that visitor or address after 1 h / 24 h, the event fires.
3. **Env prefix `DG_`** (`DG_MARKETING_ENABLED`, `DG_CAMPAIGNS_ENABLED`, `DG_LOOPS_API_KEY`,
   `DG_LOOPS_LIST_ID`, `DG_LOOPS_WEBHOOK_SECRET`, `DG_UNSUB_SECRET`, `DG_OPS_TOKEN`), so nothing
   collides with kegeldoc's `KD_` values if either lands in the shared `/etc/sirius/funnels.env`.
4. **Names.** Events `dg_abandoned_checkout_1h/24h`, `dg_winback_14d/30d`; Loops source tag
   `daygo_checkout`; consent wording "Send me tips and offers from Daygo by email. Unsubscribe
   any time."

## Same as kegeldoc
- Consent row + audit trail (wording, timestamp, IP, user agent); unticked records nothing;
  unsubscribe stands until the person ticks again.
- `POST /ops/sync-contacts`, `POST /ops/fire-campaigns` (need `X-Ops-Token`; dry runs while the
  switches are off), `POST /webhooks/loops` (signature-checked; unsubscribe/bounce/spam ->
  local unsubscribe), `/u/{token}` fallback unsubscribe.
- Only email, subscribed flag, source tag and optional list go to Loops; quiz answers never do.
- Privacy page gains one line: marketing is opt-in, only the address goes to the sending service.
- Campaign copy drafted in `funnel_app/docs/EMAIL_CAMPAIGN_DRAFTS.md` for your review; it goes
  into Loops, not the app.
- Tests ported and adapted; full `funnel_app` suite run.

## Your steps later
Daygo Loops team, sending subdomain (e.g. `mail.daygo.fit`; note daygo.fit's DNS still points at a
parking page per the blueprint), API key, webhook to `https://daygo.fit/webhooks/loops`, four
loops from the drafts, env vars, deploy, one test send.
