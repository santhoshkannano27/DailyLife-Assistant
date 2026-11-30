"""The agent loop and the human-approval gate."""
from __future__ import annotations

import re
import time

from .planner import Planner
from .store import Store
from .tools import CUR, TOOLS, Ctx, DryRunConnectors, ToolError, _days_left


class Agent:
    def __init__(self, db="adminagent.db", outbox="outbox", planner=None, connectors=None):
        self.store = Store(db)
        self.ctx = Ctx(self.store, connectors or DryRunConnectors(outbox), outbox)
        self.planner = planner or Planner()

    # ---- entry point -------------------------------------------------------------
    def handle(self, text):
        """Plan and run a request. Returns human-readable result lines."""
        out = []
        for chunk in re.split(r"[;\n]+", text):
            chunk = chunk.strip()
            if not chunk:
                continue
            steps = self.planner.plan(chunk)
            if not steps:
                out.append(f"? I couldn't work out: {chunk!r}. Type 'help' for examples.")
                continue
            for s in steps:
                out.append(self.do(s.get("tool"), s.get("params") or {}))
        return out

    def do(self, name, params):
        t = TOOLS.get(name)
        if not t:
            return f"✗ Unknown tool '{name}'"
        bad = set(params) - set(t.params)
        if bad:
            return f"✗ {name}: unexpected parameter(s) {sorted(bad)}"
        try:
            if t.irreversible:
                return self._propose(t, params)
            res = t.fn(self.ctx, **params)
            self.store.log("executed", tool=name, params=params, auto=True)
            return "✓ " + res["summary"]
        except (ToolError, TypeError) as e:
            return f"✗ {name}: {e}"

    # ---- approval gate -----------------------------------------------------------
    def _propose(self, t, params):
        pinned, text = t.preview(self.ctx, **params) if t.preview else (params, f"{t.name} {params}")
        for a in self.pending():
            if a["tool"] == t.name and a["params"] == pinned:
                return f"⏸ already waiting as #{a['id']}: {a['preview']}"
        a = self.store.put("action", {"tool": t.name, "params": pinned, "preview": text,
                                      "status": "pending", "created": time.time()})
        self.store.log("proposed", action=a["id"], tool=t.name, params=pinned)
        return f"⏸ #{a['id']} needs your approval: {text}\n    -> approve {a['id']}   or   reject {a['id']}"

    def pending(self):
        return [a for a in self.store.all("action") if a["status"] == "pending"]

    def approve(self, action_id, approver="user"):
        a = self.store.get("action", action_id)
        if not a:
            return f"✗ No action #{action_id}"
        if a["status"] != "pending":
            return f"✗ #{action_id} is already {a['status']}; nothing done"
        self.store.update("action", a["id"], status="approved", approver=approver)
        self.store.log("approved", action=a["id"], by=approver)
        try:
            res = TOOLS[a["tool"]].fn(self.ctx, **a["params"])
        except Exception as e:  # never leave an action stuck in 'approved'
            self.store.update("action", a["id"], status="failed", error=str(e))
            self.store.log("failed", action=a["id"], error=str(e))
            return f"✗ #{a['id']} failed, nothing was changed: {e}"
        self.store.update("action", a["id"], status="executed", result=res["summary"])
        self.store.log("executed", action=a["id"], tool=a["tool"], result=res["summary"])
        return "✓ " + res["summary"]

    def reject(self, action_id, by="user"):
        a = self.store.get("action", action_id)
        if not a:
            return f"✗ No action #{action_id}"
        if a["status"] != "pending":
            return f"✗ #{action_id} is already {a['status']}"
        self.store.update("action", a["id"], status="rejected", by=by)
        self.store.log("rejected", action=a["id"], by=by)
        return f"✓ Rejected #{a['id']}: {a['preview']}"

    # ---- proactive scan (run daily from cron) -------------------------------------
    def scan(self, days=7):
        """Look ahead and queue approval requests for bills/renewals due soon. Never pays by itself."""
        out = []
        for b in self.store.all("bill"):
            if b["status"] == "unpaid" and _days_left(b["due"]) <= days:
                out.append(self.do("bills.pay", {"bill": b["id"]}))
        for r in self.store.all("renewal"):
            if _days_left(r["expires"]) <= days:
                out.append(self.do("renewals.renew", {"renewal": r["id"]}))
        return out or [f"Nothing due in the next {days} days."]
