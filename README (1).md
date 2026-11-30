# Admin Agent

A personal-admin agent that handles bills, renewals, forms, bookings, travel planning and
groceries, and **never takes an irreversible action without a human saying yes**.
Pure Python 3.10+ standard library: no installs needed.

## Run it

    python -m adminagent                      # interactive chat
    python -m adminagent "what's due"         # one-shot
    python -m adminagent approve 3            # decide a pending request (asks y/N)
    python -m unittest discover -s tests      # run tests

Type `help` in chat for example commands.

## How the safety model works

| Kind | Examples | Behaviour |
|---|---|---|
| Reversible | add bill, list, fill form draft, hold booking, plan trip, edit grocery list | runs immediately |
| Irreversible | `bills.pay`, `renewals.renew`, `forms.submit`, `bookings.confirm/cancel`, `grocery.order` | becomes a **pending action**; runs only on `approve N` |

Guarantees (each is covered by a test):

1. The gate lives in `Agent.do`, not in the planner. A rule planner, an LLM, or a bad plan
   cannot skip it.
2. A pending action stores **pinned parameters** (bill id + exact amount, expiry date, item list).
   At execution the tool re-checks them; if reality changed, it fails safely instead of doing
   something the human never saw.
3. Re-approving an executed/rejected action does nothing (no double payments).
4. `scan` (the daily proactive check) only *queues* requests; it never pays or renews.
5. Every proposal, approval, rejection, execution and failure is written to an audit log
   (`audit` command).

## Layout

    adminagent/
      tools.py     tool registry + all six domains, previews for irreversible tools
      agent.py     handle() / approval gate / approve / reject / scan
      planner.py   regex planner (offline) + optional LLM planner fallback
      store.py     SQLite records + audit log
      cli.py       chat REPL and one-shot commands
    tests/test_agent.py

## What is real and what is simulated

Side effects go through one seam, `DryRunConnectors.execute(kind, payload)`. By default it only
writes a JSON receipt to `outbox/receipts/`, so nothing real is paid or booked. To go live,
subclass it and call your real services (UPI/bank API, insurer portal, IRCTC, grocery app), then
pass `connectors=MyConnectors()` to `Agent`. Keep real credentials out of the planner.

Forms are limited to the templates in `tools.FORMS`; add your own. Dates are `YYYY-MM-DD`
(`today` and `tomorrow` also work).

## Optional: LLM planning for free-form requests

    export ANTHROPIC_API_KEY=...        # optional; ADMIN_AGENT_MODEL overrides the model

When no rule matches, the request goes to the model, which returns tool calls. They pass through
the same validation and approval gate. This path needs network access and was not exercised in
the automated tests (tests use a stub planner).

## Run the daily check

    0 8 * * *  cd /path/to/admin-agent && python -m adminagent scan 7

Then approve what it queued whenever you like: `python -m adminagent pending`.

## Ideas to extend

Email/SMS reminders when `scan` queues something; a small web UI for approvals; spending limits
that require a second confirmation; recurring bills; a connector for reading bills from email.
