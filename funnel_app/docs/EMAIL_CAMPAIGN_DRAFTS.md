# Daygo campaign drafts — for owner review, NOT sent

These go into **Daygo's Loops team** (marketing), not the app. Transactional mail stays on Resend.

For each email: create a loop triggered by the **event name** below and paste the copy into it.
`{resumeUrl}`, `{priceLine}` and `{restartUrl}` are event properties. Insert them with Loops' event-property tag in the editor.
Loops adds the unsubscribe link and footer itself. Leave each loop as a **draft** until you've approved the copy.

The app sends an event only when all of these hold:
- `DG_MARKETING_ENABLED=true` and `DG_CAMPAIGNS_ENABLED=true`.
- The contact ticked the box on the checkout page and has already been synced to Loops.
- The step hasn't been sent to them before.

Timing is decided by the app (`marketing.SCHEDULE`). In Loops, send straight after the trigger, with no delay.
No quiz answer is ever in an event.

---

## `dg_abandoned_checkout_1h` — 1 h after they left for the payment page (up to 12 h late)

**Subject:** Your routine is saved

```
Hi there,

You built your four-week routine and headed to the payment page, but the trial did not start. Your answers are saved, so you can pick up where you left off:

{resumeUrl}

The terms are the same as on the page: {priceLine}

If something on the payment page was unclear, just reply. A person reads these.
```

## `dg_abandoned_checkout_24h` — 24 h after (up to 72 h late)

**Subject:** Still deciding?

```
Hi there,

A quick note in case yesterday was not the right moment. Your week 1 is still waiting, built around the days and time you said you have.

{resumeUrl}

{priceLine} Cancel in one click from your account page, any time.

This is the last reminder we will send about it.
```

## `dg_winback_14d` — 14 days after access ended (up to 21 days)

**Subject:** Want a fresh four weeks?

```
Hi there,

It has been a couple of weeks since your Daygo routine ended. Weeks get busy, and a plan that fitted last month may not fit this one.

If you would like a new routine built around your week as it is now, it takes a couple of minutes:

{restartUrl}

No pressure either way. You can unsubscribe below.
```

## `dg_winback_30d` — 30 days after (up to 40 days)

**Subject:** A new routine, whenever you want it

```
Hi there,

One last note from us. If you want to start again, answer the questions once more and get a routine that starts from today:

{restartUrl}

We will not email about this again.
```

## Review notes
- `{resumeUrl}` opens `/preview`, which needs the visitor's browser cookie. On another device they'll land at the start of the quiz.
- No consent is collected until `FUNNEL_CHARGES_ENABLED=true`: the checkbox is on the live checkout page, which only shows when charges are on.
