# Sirius: Claude sessions and subagents

How to work on Sirius in the Claude desktop app (Code tab) so that each kind of work keeps its own context and its own safety rules.

The project folder is `/Users/Apple/Desktop/Sirius`. Older files, scripts and services may still say "Ghost X2" (`ghost-x2.tar.gz`, `start-ghost.sh`, `/opt/ghost-x2` in the deploy READMEs). Those are existing names, not mistakes. Don't rename them.

## The four subagents

They are defined in `.claude/agents/`. Each file is a short brief that states its scope and what that agent must never do.

| Agent | Works on | Never |
|---|---|---|
| `marketing` | `marketing_agent/`: briefs from the real quiz, compliance (`claims.py` + ad rules), render manifests, Meta Ad Library and Insights reads, UTM attribution (`lp_view` → `visitor_key` → trials) | runs with `MARKETING_DRY_RUN` off, turns on the publish, pause or render gates, asks for a Meta token in chat |
| `dev` | `funnel_app/` (8090), `kegeldoc_app/` (8091), `backend/`, the pytest suites | weakens `claims.py` disclosures or copy guardrails; sets `FUNNEL_CHARGES_ENABLED`, `SUPERVISOR_ENABLED` or `engine.dry_run=false` |
| `finance` | `sirius-finance` (8000), `sirius-supervisor`, spend tiers, `scripts/export_lane_c_metrics.py` ceilings (disputes ≤ 1%, fraud ≤ 0.5%, prepaid BIN share ≤ 20%) | approves or rejects spend (tier-2 approval stays human), writes ledger or settings, restarts services |
| `ops` | VPS `a-saas-ops` (`/home/ubuntu/Sirius`), `deploy/`, systemd units and timers, Cloudflare Tunnel (`routinelab.vegastudios.site`, `kegeldoc.fit`), `/health` and journals | changes anything before a read-only or preflight pass, or without a go-ahead; touches `.env` or `sirius-finance` |

Defaults for all four: no secrets in files or chat, nothing pushed or deployed until you say so, and a `SIRIUS_MASTER_BLUEPRINT.md` "Execution Log & Progress" entry after anything committed or deployed.

## One session per hat

Start a **new session** in the Code tab (project folder `Sirius`) whenever you switch between Marketing, Dev, Finance and Ops, and name it after the hat. This keeps a deploy log out of an ad-review thread, and a half-finished code change out of a finance audit.

- **Marketing session.** Keep the current marketing thread for ad briefs, Meta token and Insights checks, and UTM attribution only. Live Meta reads run in your own terminal, where the token is exported (a desktop session does not inherit it). Paste the JSON back into the thread.
- **Dev session.** Code and tests. It ends in a commit when you ask for one.
- **Finance session.** Audits and ceiling checks. It reads and reports; decisions stay with you.
- **Ops session.** VPS work. Read-only first, then preflight, then the change you approve, then verification.

When one session needs another's result (for example, marketing needs the funnel ceilings that only ops can read), take the result across rather than doing the other hat's work in the wrong thread.

## Calling an agent inside its session

In the matching session, type `@` and pick the agent (`marketing`, `dev`, `finance` or `ops`). You can also ask in words: "use the ops agent to check `/health`". Claude can also hand work to an agent itself when the task fits its description.

If `.claude/agents/` was just created or an agent file was added, **restart Claude Code** (or open a new session) so the agent watcher loads it.

## Local gotchas

- **Meta reads on this Mac:** prefix with `SSL_CERT_FILE=/etc/ssl/cert.pem`, because the python.org Python 3.15 ships with an empty certificate store. Point `MARKETING_DB_PATH` at a scratch file for ad-hoc checks.
- **Funnel databases are on the VPS.** Locally, `funnel-health` and `attribution` report `available: false`, so winning ads are withheld as `keep`. Real ceiling checks go through the ops agent, read-only.
