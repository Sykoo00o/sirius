# kegeldoc campaign drafts — for owner review, NOT sent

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

## `kd_abandoned_checkout_1h` — 1 h after first checkout view (up to 12 h late)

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
