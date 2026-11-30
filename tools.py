"""Tool registry. Every capability the agent has lives here.

Safety model
------------
* Reversible tools (record, list, draft, hold, add-to-list) run immediately.
* Irreversible tools (pay, renew, submit, confirm/cancel booking, place order) are
  marked `irreversible=True`. The Agent NEVER runs them directly: it resolves the
  request into pinned parameters via the tool's `preview`, stores a pending action,
  and waits for a human to approve it. At execution time each tool re-checks that
  what was approved still matches reality (amount, expiry, items ...).
* Real-world side effects go through `ctx.connectors`, a single swappable seam.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

CUR = "₹"


class ToolError(Exception):
    """Expected, user-facing failure (bad input, nothing found, state changed)."""


@dataclass
class Tool:
    name: str
    fn: Callable
    desc: str
    params: tuple
    irreversible: bool = False
    preview: Callable | None = None


TOOLS: dict[str, Tool] = {}


def tool(name, desc, params=(), irreversible=False):
    def deco(fn):
        TOOLS[name] = Tool(name, fn, desc, tuple(params), irreversible)
        return fn
    return deco


def preview(name):
    """Register a preview for an irreversible tool: (ctx, **params) -> (pinned_params, text)."""
    def deco(fn):
        TOOLS[name].preview = fn
        return fn
    return deco


# --------------------------------------------------------------------------- plumbing
class DryRunConnectors:
    """Stand-in for real integrations (bank/UPI, insurer portals, IRCTC, grocery APIs...).

    Writes a JSON receipt to <outbox>/receipts and returns a confirmation reference.
    Subclass and override `execute(kind, payload)` to wire up real services.
    """

    def __init__(self, outbox):
        self.outbox = outbox

    def execute(self, kind, payload):
        ref = f"{kind[:3].upper()}-{uuid.uuid4().hex[:8].upper()}"
        folder = os.path.join(self.outbox, "receipts")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{ref}.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"ref": ref, "kind": kind, "payload": payload, "dry_run": True, "at": time.time()},
                f, indent=2, ensure_ascii=False, default=str,
            )
        return ref


class Ctx:
    def __init__(self, store, connectors, outbox):
        self.store, self.connectors, self.outbox = store, connectors, outbox

    def write(self, sub, filename, text):
        folder = os.path.join(self.outbox, sub)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


def _d(s):
    try:
        return date.fromisoformat(str(s))
    except ValueError:
        raise ToolError(f"'{s}' is not a valid date (use YYYY-MM-DD)")


def _money(x):
    try:
        v = float(str(x).replace(",", ""))
    except ValueError:
        raise ToolError(f"'{x}' is not a valid amount")
    if v < 0:
        raise ToolError("Amount cannot be negative")
    return v


def _days_left(iso):
    return (_d(iso) - date.today()).days


def _find(ctx, kind, ref, skip_status=()):
    rows = [r for r in ctx.store.all(kind) if r.get("status") not in skip_status]
    s = str(ref).strip()
    if s.isdigit():
        hit = [r for r in rows if r["id"] == int(s)]
    else:
        hit = [r for r in rows if s.lower() in r["name"].lower()]
    if not hit:
        raise ToolError(f"No {kind} matching '{ref}'")
    if len(hit) > 1:
        opts = ", ".join(f"#{r['id']} {r['name']}" for r in hit)
        raise ToolError(f"'{ref}' matches several {kind}s ({opts}); use the number")
    return hit[0]


def _same(a, b):
    return abs(float(a) - float(b)) < 0.005


def _items(x):
    parts = re.split(r",|\band\b", x) if isinstance(x, str) else list(x)
    return [str(p).strip().lower() for p in parts if str(p).strip()]


def _due_tag(iso):
    n = _days_left(iso)
    return f"OVERDUE by {-n}d" if n < 0 else ("due today" if n == 0 else f"in {n}d")


# --------------------------------------------------------------------------- bills
@tool("bills.add", "Record a bill to track", ("name", "amount", "due", "payee"))
def bills_add(ctx, name, amount, due, payee=""):
    _d(due)
    b = ctx.store.put("bill", {"name": name, "amount": _money(amount), "due": due,
                               "payee": payee or name, "status": "unpaid"})
    return {"summary": f"Recorded bill #{b['id']} {name}: {CUR}{b['amount']:,.2f} due {due}"}


@tool("bills.list", "List unpaid bills, optionally only those due within N days", ("within_days",))
def bills_list(ctx, within_days=None):
    rows = [b for b in ctx.store.all("bill") if b["status"] == "unpaid"]
    if within_days is not None:
        rows = [b for b in rows if _days_left(b["due"]) <= int(within_days)]
    if not rows:
        return {"summary": "No unpaid bills" + (f" in the next {within_days} days" if within_days else "")}
    rows.sort(key=lambda b: b["due"])
    lines = [f"  #{b['id']} {b['name']}: {CUR}{b['amount']:,.2f} due {b['due']} ({_due_tag(b['due'])})"
             for b in rows]
    return {"summary": "Unpaid bills:\n" + "\n".join(lines)}


@tool("bills.pay", "Pay a bill (IRREVERSIBLE - needs approval)", ("bill", "amount"), irreversible=True)
def bills_pay(ctx, bill, amount=None):
    b = _find(ctx, "bill", bill, skip_status=("paid",))
    if amount is not None and not _same(amount, b["amount"]):
        raise ToolError(f"Bill amount changed since approval was requested "
                        f"({CUR}{amount} -> {CUR}{b['amount']}). Request payment again.")
    ref = ctx.connectors.execute("bill_payment", {"bill": b["id"], "payee": b["payee"], "amount": b["amount"]})
    ctx.store.update("bill", b["id"], status="paid", receipt=ref, paid_on=date.today().isoformat())
    return {"summary": f"Paid {CUR}{b['amount']:,.2f} to {b['payee']} (receipt {ref})"}


@preview("bills.pay")
def _pv_pay(ctx, bill, amount=None):
    b = _find(ctx, "bill", bill, skip_status=("paid",))
    return ({"bill": b["id"], "amount": b["amount"]},
            f"Pay {CUR}{b['amount']:,.2f} to {b['payee']} for '{b['name']}' (bill #{b['id']}, due {b['due']})")


# --------------------------------------------------------------------------- renewals
@tool("renewals.add", "Track something that expires (insurance, licence, subscription)",
      ("name", "expires", "cost"))
def renewals_add(ctx, name, expires, cost=0):
    _d(expires)
    r = ctx.store.put("renewal", {"name": name, "expires": expires, "cost": _money(cost), "status": "active"})
    return {"summary": f"Tracking renewal #{r['id']} {name}: expires {expires}, cost {CUR}{r['cost']:,.2f}"}


@tool("renewals.list", "List upcoming renewals, optionally only those expiring within N days", ("within_days",))
def renewals_list(ctx, within_days=None):
    rows = ctx.store.all("renewal")
    if within_days is not None:
        rows = [r for r in rows if _days_left(r["expires"]) <= int(within_days)]
    if not rows:
        return {"summary": "No renewals" + (f" expiring in the next {within_days} days" if within_days else "")}
    rows.sort(key=lambda r: r["expires"])
    lines = [f"  #{r['id']} {r['name']}: expires {r['expires']} ({_due_tag(r['expires'])}), "
             f"cost {CUR}{r['cost']:,.2f}" for r in rows]
    return {"summary": "Renewals:\n" + "\n".join(lines)}


@tool("renewals.renew", "Renew a tracked item for one year (IRREVERSIBLE - needs approval)",
      ("renewal", "cost", "expires"), irreversible=True)
def renewals_renew(ctx, renewal, cost=None, expires=None):
    r = _find(ctx, "renewal", renewal)
    if expires is not None and expires != r["expires"]:
        raise ToolError(f"'{r['name']}' expiry is now {r['expires']} (approved against {expires}); "
                        "it may already have been renewed.")
    if cost is not None and not _same(cost, r["cost"]):
        raise ToolError("Renewal cost changed since approval was requested. Request it again.")
    new_exp = (max(_d(r["expires"]), date.today()) + timedelta(days=365)).isoformat()
    ref = ctx.connectors.execute("renewal", {"renewal": r["id"], "name": r["name"],
                                             "cost": r["cost"], "new_expiry": new_exp})
    ctx.store.update("renewal", r["id"], expires=new_exp, receipt=ref)
    return {"summary": f"Renewed '{r['name']}' until {new_exp} (receipt {ref})"}


@preview("renewals.renew")
def _pv_renew(ctx, renewal, cost=None, expires=None):
    r = _find(ctx, "renewal", renewal)
    new_exp = (max(_d(r["expires"]), date.today()) + timedelta(days=365)).isoformat()
    return ({"renewal": r["id"], "cost": r["cost"], "expires": r["expires"]},
            f"Renew '{r['name']}' for {CUR}{r['cost']:,.2f} (expires {r['expires']} -> {new_exp})")


# --------------------------------------------------------------------------- profile + forms
FORMS = {
    "passport_renewal": ["full_name", "dob", "address", "phone", "passport_number"],
    "address_change": ["full_name", "old_address", "new_address", "phone"],
    "leave_application": ["full_name", "from_date", "to_date", "reason"],
}


@tool("profile.set", "Save a personal detail used to pre-fill forms", ("key", "value"))
def profile_set(ctx, key, value):
    if key == "id":
        raise ToolError("'id' is reserved")
    rows = ctx.store.all("profile")
    if rows:
        ctx.store.update("profile", rows[0]["id"], **{key: value})
    else:
        ctx.store.put("profile", {key: value})
    return {"summary": f"Saved profile field '{key}'"}


@tool("forms.fill", "Pre-fill a form draft from the saved profile plus given fields (no submission)",
      ("form", "fields"))
def forms_fill(ctx, form, fields=None):
    if form not in FORMS:
        raise ToolError(f"Unknown form '{form}'. Known forms: {', '.join(FORMS)}")
    fields = fields or {}
    extra = set(fields) - set(FORMS[form])
    if extra:
        raise ToolError(f"Unknown field(s) {sorted(extra)} for {form}. Valid: {', '.join(FORMS[form])}")
    profile = (ctx.store.all("profile") or [{}])[0]
    values = {k: profile[k] for k in FORMS[form] if k in profile}
    values.update(fields)
    missing = [k for k in FORMS[form] if not values.get(k)]
    d = ctx.store.put("form", {"name": form, "values": values, "missing": missing, "status": "draft"})
    path = ctx.write("drafts", f"form-{d['id']}-{form}.json",
                     json.dumps({"form": form, "values": values, "missing": missing},
                                indent=2, ensure_ascii=False))
    msg = f"Draft form #{d['id']} ({form}) saved to {path}"
    if missing:
        msg += f"\n  Missing: {', '.join(missing)} - add with 'set key=value' and fill again"
    else:
        msg += "\n  Complete. Review it, then 'submit form " + str(d["id"]) + "'"
    return {"summary": msg}


@tool("forms.submit", "Submit a completed form draft (IRREVERSIBLE - needs approval)",
      ("draft",), irreversible=True)
def forms_submit(ctx, draft):
    d = _find(ctx, "form", draft, skip_status=("submitted",))
    if d["missing"]:
        raise ToolError(f"Draft #{d['id']} is incomplete: missing {', '.join(d['missing'])}")
    ref = ctx.connectors.execute("form_submission", {"form": d["name"], "values": d["values"]})
    ctx.store.update("form", d["id"], status="submitted", receipt=ref)
    return {"summary": f"Submitted {d['name']} (draft #{d['id']}), reference {ref}"}


@preview("forms.submit")
def _pv_submit(ctx, draft):
    d = _find(ctx, "form", draft, skip_status=("submitted",))
    if d["missing"]:
        raise ToolError(f"Draft #{d['id']} is incomplete: missing {', '.join(d['missing'])}")
    vals = "; ".join(f"{k}={v}" for k, v in d["values"].items())
    return {"draft": d["id"]}, f"Submit {d['name']} (draft #{d['id']}): {vals}"


# --------------------------------------------------------------------------- bookings
BOOKING_KINDS = ("flight", "train", "bus", "hotel", "table", "appointment")


@tool("bookings.hold", "Create a tentative booking record (not confirmed, nothing charged)",
      ("kind", "details", "when", "cost"))
def bookings_hold(ctx, kind, details, when=None, cost=0):
    if kind not in BOOKING_KINDS:
        raise ToolError(f"Unknown booking kind '{kind}'. Use one of: {', '.join(BOOKING_KINDS)}")
    if when:
        _d(when)
    b = ctx.store.put("booking", {"name": f"{kind}: {details}", "kind": kind, "details": details,
                                  "when": when, "cost": _money(cost), "status": "held"})
    return {"summary": f"Held booking #{b['id']} {b['name']}" + (f" on {when}" if when else "")
            + f" (est. {CUR}{b['cost']:,.2f}). Not confirmed yet."}


@tool("bookings.list", "List bookings that are held or confirmed")
def bookings_list(ctx):
    rows = [b for b in ctx.store.all("booking") if b["status"] != "cancelled"]
    if not rows:
        return {"summary": "No active bookings"}
    lines = [f"  #{b['id']} [{b['status']}] {b['name']} on {b['when'] or 'date TBD'} "
             f"({CUR}{b['cost']:,.2f})" for b in rows]
    return {"summary": "Bookings:\n" + "\n".join(lines)}


@tool("bookings.confirm", "Confirm and pay for a held booking (IRREVERSIBLE - needs approval)",
      ("booking", "cost"), irreversible=True)
def bookings_confirm(ctx, booking, cost=None):
    b = _find(ctx, "booking", booking, skip_status=("cancelled", "confirmed"))
    if cost is not None and not _same(cost, b["cost"]):
        raise ToolError("Booking cost changed since approval was requested. Request it again.")
    ref = ctx.connectors.execute("booking", {"booking": b["id"], "name": b["name"],
                                             "when": b["when"], "cost": b["cost"]})
    ctx.store.update("booking", b["id"], status="confirmed", confirmation=ref)
    return {"summary": f"Confirmed {b['name']} (confirmation {ref})"}


@preview("bookings.confirm")
def _pv_confirm(ctx, booking, cost=None):
    b = _find(ctx, "booking", booking, skip_status=("cancelled", "confirmed"))
    return ({"booking": b["id"], "cost": b["cost"]},
            f"Confirm {b['name']} on {b['when'] or 'date TBD'} for {CUR}{b['cost']:,.2f} (booking #{b['id']})")


@tool("bookings.cancel", "Cancel a booking (IRREVERSIBLE - needs approval; may incur fees)",
      ("booking",), irreversible=True)
def bookings_cancel(ctx, booking):
    b = _find(ctx, "booking", booking, skip_status=("cancelled",))
    ref = ctx.connectors.execute("cancellation", {"booking": b["id"], "name": b["name"]})
    ctx.store.update("booking", b["id"], status="cancelled", cancellation=ref)
    return {"summary": f"Cancelled {b['name']} (reference {ref})"}


@preview("bookings.cancel")
def _pv_cancel(ctx, booking):
    b = _find(ctx, "booking", booking, skip_status=("cancelled",))
    return ({"booking": b["id"]},
            f"Cancel {b['name']} (booking #{b['id']}, currently {b['status']}) - cancellation fees may apply")


# --------------------------------------------------------------------------- travel
@tool("travel.plan", "Build an itinerary checklist and hold transport + stay (nothing is booked)",
      ("destination", "start", "end", "budget", "transport"))
def travel_plan(ctx, destination, start, end, budget=0, transport="train"):
    s, e = _d(start), _d(end)
    if e < s:
        raise ToolError("Trip end date is before the start date")
    nights, budget = (e - s).days, _money(budget)
    split = {"transport": 0.30, "stay": 0.50, "food & local": 0.20}
    md = [f"# Trip to {destination}", f"{start} -> {end} ({nights} night{'s' if nights != 1 else ''})", ""]
    if budget:
        md += [f"Budget {CUR}{budget:,.0f} (planning caps, not quotes):"]
        md += [f"- {k}: {CUR}{budget * v:,.0f}" for k, v in split.items()] + [""]
    md += ["## Before you go", "- [ ] ID / tickets / documents ready",
           "- [ ] Confirm transport hold", "- [ ] Confirm stay hold" if nights else "- [ ] No overnight stay needed",
           "- [ ] Tell bank/family your plans", "", "## Days"]
    for i in range(nights + 1):
        day = (s + timedelta(days=i)).isoformat()
        tag = " - travel/arrival" if i == 0 else (" - return" if i == nights and nights else "")
        md.append(f"- Day {i + 1} ({day}){tag}: ______")
    path = ctx.write("itineraries", f"trip-{destination.lower().replace(' ', '-')}-{start}.md", "\n".join(md))
    holds = [bookings_hold(ctx, transport, f"to {destination}", start, budget * split["transport"])]
    if nights:
        holds.append(bookings_hold(ctx, "hotel", f"in {destination} ({nights} nights)", start,
                                   budget * split["stay"]))
    lines = "\n  ".join(h["summary"] for h in holds)
    return {"summary": f"Itinerary saved to {path}\n  {lines}\n  Say 'confirm booking N' "
                       "when you're ready to pay."}


# --------------------------------------------------------------------------- groceries
@tool("grocery.add", "Add items to the grocery list", ("items",))
def grocery_add(ctx, items):
    have = {g["name"] for g in ctx.store.all("grocery") if g["status"] == "needed"}
    new = [i for i in _items(items) if i not in have]
    for i in new:
        ctx.store.put("grocery", {"name": i, "status": "needed"})
    return {"summary": f"Added to groceries: {', '.join(new) or 'nothing new'}"}


@tool("grocery.remove", "Remove items from the grocery list", ("items",))
def grocery_remove(ctx, items):
    want, gone = set(_items(items)), []
    for g in ctx.store.all("grocery"):
        if g["status"] == "needed" and g["name"] in want:
            ctx.store.delete("grocery", g["id"])
            gone.append(g["name"])
    return {"summary": f"Removed: {', '.join(gone) or 'nothing matched'}"}


@tool("grocery.list", "Show the grocery list")
def grocery_list(ctx):
    names = [g["name"] for g in ctx.store.all("grocery") if g["status"] == "needed"]
    return {"summary": "Grocery list: " + (", ".join(names) if names else "(empty)")}


@tool("grocery.order", "Place the grocery order for the current list (IRREVERSIBLE - needs approval)",
      ("items",), irreversible=True)
def grocery_order(ctx, items=None):
    rows = [g for g in ctx.store.all("grocery") if g["status"] == "needed"
            and (items is None or g["name"] in set(_items(items)))]
    if not rows:
        raise ToolError("Nothing left to order")
    names = [g["name"] for g in rows]
    ref = ctx.connectors.execute("grocery_order", {"items": names})
    for g in rows:
        ctx.store.update("grocery", g["id"], status="ordered", receipt=ref)
    return {"summary": f"Ordered {len(names)} items: {', '.join(names)} (order {ref})"}


@preview("grocery.order")
def _pv_order(ctx, items=None):
    names = [g["name"] for g in ctx.store.all("grocery") if g["status"] == "needed"]
    if not names:
        raise ToolError("The grocery list is empty")
    return {"items": names}, f"Order {len(names)} grocery items: {', '.join(names)}"


# --------------------------------------------------------------------------- overview
@tool("reminders.due", "Show bills and renewals due soon", ("days",))
def reminders_due(ctx, days=14):
    return {"summary": bills_list(ctx, within_days=days)["summary"] + "\n"
            + renewals_list(ctx, within_days=days)["summary"]}
