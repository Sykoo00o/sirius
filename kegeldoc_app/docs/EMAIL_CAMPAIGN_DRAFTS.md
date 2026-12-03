# kegeldoc campaign drafts — for owner review, NOT sent

**Status (2026-12-03): built in Loops as four DRAFT loops through the API. None is started.**

| Loop | Loops workflow |
|---|---|
| `kd_abandoned_checkout_1h` | https://app.loops.so/workflows/cmx6rd2a100qr0k0xy5fmz72z |
| `kd_abandoned_checkout_24h` | https://app.loops.so/workflows/cmx6re80e00sj0kyj4cfu0dxx |
| `kd_winback_14d` | https://app.loops.so/workflows/cmx6re8r800rm0k0xoi3jv6bw |
| `kd_winback_30d` | https://app.loops.so/workflows/cmx6re9j900th0kyg6ag634tw |

How each loop is set up:
- **Trigger:** "Event received" with the event name above. It fires once per contact (`reEligible: false`).
- **Steps:** a single email, then exit. No delay and no mailing list.
- **Sender:** from `kegeldoc <hello@mail.kegeldoc.fit>`, with **no reply-to**. Replies would go to an address with no inbox, so no email invites a reply.
- **Design (restyled 2026-12-03):** styled format. A white card with rounded corners on cream (`#FBF7F4`), Inter, 17px body text in `#2B1145`, and a 26px heading.
- **Logo:** at the top (a PNG uploaded to Loops, linking to kegeldoc.fit).
- **Button:** bold white on `#C2410C`, linking to `{event.resumeUrl}` or `{event.restartUrl}`.
- **Bottom:** a divider, then the "not medical advice" line, then Loops' footer with the unsubscribe link.
- **Fallbacks:** `resumeUrl` and `restartUrl` fall back to `https://kegeldoc.fit/`. `priceLine` falls back to "The price is shown on the page before you pay."

To edit a running loop:
1. Pause it in Loops.
2. Edit and save.
3. Resume it. Events that arrive while it's paused queue for up to 24 h.

**The live copy is in Loops.** The sections below are the original drafts. The restyled versions add a heading per email and a button in place of the bare link. The 1 h email no longer has the "just reply" line.

Only after that, set `KD_CAMPAIGNS_ENABLED=true` so the app sends the events.

These go into **Loops** (marketing), not the app. Transactional mail stays on Resend.

For each email: in kegeldoc's Loops team, create a loop triggered by the **event name** below and paste the copy into it.
`{resumeUrl}`, `{priceLine}` and `{restartUrl}` are event properties. Insert them with Loops' event-property tag in the editor.
Loops adds the unsubscribe link and footer itself. Leave the loop as a **draft** until you've approved the copy.

The app sends the event only when all of these hold:
- `KD_MARKETING_ENABLED=true` and `KD_CAMPAIGNS_ENABLED=true`.
- The contact ticked the box and has already been synced to Loops.
- The step hasn't been sent to them before.

Timing is decided by the app (`marketing.SCHEDULE`). In Loops, send the email straight after the trigger, with no delay.
No quiz answer is ever in an event.

---

## `kd_abandoned_checkout_1h` — 30 min after first checkout view (up to 12 h late; event name kept)

**Subject:** Your kegel plan is saved

```
Hi there,

You finished the questions and your plan is ready, but you did not start it. It is saved, so you can pick up where you left off:

{resumeUrl}

The terms are the same as on the page: {priceLine}

If something on the checkout page was unclear, just reply. A person reads these.

kegeldoc: general pelvic floor exercise guidance, not medical advice.
```

## `kd_abandoned_checkout_24h` — 24 h after (up to 72 h late)

**Subject:** Still thinking it over?

```
Hi there,

A quick note in case the timing was not right yesterday. Your plan is still saved, and it takes a few minutes a day.

{resumeUrl}

{priceLine} Cancel in one click from your account page, any time.

This is the last reminder we will send about it.

kegeldoc: general pelvic floor exercise guidance, not medical advice.
```

## `kd_winback_14d` — 14 days after access ended (up to 21 days)

**Subject:** How is your routine going?

```
Hi there,

It has been a couple of weeks since your kegeldoc plan ended. Many people find the habit is the hard part, not the exercises.

If you would like a fresh plan built around where you are now, it takes about two minutes:

{restartUrl}

No pressure either way. You can unsubscribe below.

kegeldoc: general pelvic floor exercise guidance, not medical advice.
```

## `kd_winback_30d` — 30 days after (up to 40 days)

**Subject:** A fresh plan, whenever you want it

```
Hi there,

One last note from us. If you want to pick your routine back up, you can answer the questions again and get a plan that starts from today:

{restartUrl}

We will not email about this again.

kegeldoc: general pelvic floor exercise guidance, not medical advice.
```

## Review notes
- `{resumeUrl}` opens `/preview`, which needs the visitor's browser cookie. On another device they'll land at the start of the quiz.
- `{priceLine}` is the 1-week plan's terms, even if the visitor looked at the 4- or 12-week plan.
