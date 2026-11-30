"""Turns free text into steps: [{"tool": name, "params": {...}}].

1. Rule planner: deterministic regexes, works offline, no API key.
2. LLM planner (optional): used only when the rules don't match and ANTHROPIC_API_KEY is set.

Neither planner is trusted for safety. The Agent enforces approval for every irreversible tool no
matter who proposed the step, so a mistaken (or manipulated) plan can at worst create a pending
request that a human then reads and rejects.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from datetime import date, timedelta

from .tools import TOOLS

I = re.I
NUM = r"\d[\d,]*(?:\.\d+)?"
KV = re.compile(r"""(\w+)\s*=\s*("[^"]*"|'[^']*'|\S+)""")


def step(tool, **params):
    return {"tool": tool, "params": {k: v for k, v in params.items() if v is not None}}


def _date(s):
    s = s.lower()
    if s == "today":
        return date.today().isoformat()
    if s == "tomorrow":
        return (date.today() + timedelta(days=1)).isoformat()
    return s


def _num(s):
    return s.replace(",", "") if s else None


def _kv(text):
    return {k: v.strip("\"'") for k, v in KV.findall(text)}


GROC = r"(?:my |the )?(?:groceries|grocery list|grocery|shopping list|shopping)"

RULES = [
    (rf"^add bill (?P<name>.+?)\s+(?:rs\.?\s*|inr\s*|₹\s*)?(?P<amount>{NUM})\s+due\s+(?P<due>\S+)$",
     lambda m: [step("bills.add", name=m["name"], amount=_num(m["amount"]), due=_date(m["due"]))]),
    (rf"^add renewal (?P<name>.+?)\s+expires\s+(?P<exp>\S+)(?:\s+cost\s+(?P<cost>{NUM}))?$",
     lambda m: [step("renewals.add", name=m["name"], expires=_date(m["exp"]), cost=_num(m["cost"]))]),
    (rf"^plan (?:a )?trip to (?P<dest>.+?) from (?P<s>\S+) to (?P<e>\S+)(?: budget (?P<b>{NUM}))?$",
     lambda m: [step("travel.plan", destination=m["dest"], start=_date(m["s"]), end=_date(m["e"]),
                     budget=_num(m["b"]))]),
    (rf"^book (?:a )?(?P<kind>flight|train|bus|hotel|table|appointment)s?\s+(?:for |to |at |in )?"
     rf"(?P<details>.+?)(?:\s+on\s+(?P<when>\S+))?(?:\s+cost\s+(?P<cost>{NUM}))?$",
     lambda m: [step("bookings.hold", kind=m["kind"].lower(), details=m["details"],
                     when=_date(m["when"]) if m["when"] else None, cost=_num(m["cost"]))]),
    (r"^confirm booking (?P<ref>.+)$", lambda m: [step("bookings.confirm", booking=m["ref"])]),
    (r"^cancel booking (?P<ref>.+)$", lambda m: [step("bookings.cancel", booking=m["ref"])]),
    (r"^submit (?:the )?form (?P<ref>.+)$", lambda m: [step("forms.submit", draft=m["ref"])]),
    (r"^set (?:profile )?(?P<rest>\w+\s*=.+)$",
     lambda m: [step("profile.set", key=k, value=v) for k, v in _kv(m["rest"]).items()]),
    (r"^fill\s+(?:the\s+)?(?:form\s+)?(?P<form>\w+)(?P<rest>.*)$",
     lambda m: [step("forms.fill", form=m["form"].lower(), fields=_kv(m["rest"]))]),
    (r"^renew (?P<ref>.+)$", lambda m: [step("renewals.renew", renewal=m["ref"])]),
    (r"^pay (?:my |the )?(?P<ref>.+?)(?: bill)?$", lambda m: [step("bills.pay", bill=m["ref"])]),
    (rf"^add (?P<items>.+?) to {GROC}$", lambda m: [step("grocery.add", items=m["items"])]),
    (rf"^(?:remove|delete) (?P<items>.+?) from {GROC}$", lambda m: [step("grocery.remove", items=m["items"])]),
    (r"^order (?:my |the )?(?:groceries|grocery list)$", lambda m: [step("grocery.order")]),
    (rf"^(?:show|list)\s+{GROC}$", lambda m: [step("grocery.list")]),
    (r"^(?:show|list)(?: my)? bills$", lambda m: [step("bills.list")]),
    (r"^(?:show|list)(?: my)? renewals$", lambda m: [step("renewals.list")]),
    (r"^(?:show|list)(?: my)? bookings$", lambda m: [step("bookings.list")]),
    (r"^(?:what'?s|whats) due(?: soon)?$|^due soon$|^upcoming$", lambda m: [step("reminders.due")]),
]
RULES = [(re.compile(rx, I), fn) for rx, fn in RULES]


def rule_plan(text):
    t = text.strip().rstrip(".")
    for rx, build in RULES:
        m = rx.match(t)
        if m:
            return build(m)
    return None


class LLMPlanner:
    def __init__(self, api_key=None, model=None):
        self.key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self.model = model or os.environ.get("ADMIN_AGENT_MODEL", "claude-sonnet-5-5")

    @property
    def enabled(self):
        return bool(self.key)

    def plan(self, text):
        if not self.enabled:
            return None
        catalogue = "\n".join(f"- {t.name}({', '.join(t.params)}): {t.desc}" for t in TOOLS.values())
        system = (
            "You convert a personal-admin request into tool calls. Reply with ONLY a JSON array of "
            '{"tool": name, "params": {...}} objects, no prose, no code fences. Use only these tools:\n'
            f"{catalogue}\n"
            f"Today is {date.today().isoformat()}. Dates must be YYYY-MM-DD. Never invent values the "
            "user did not give: omit unknown optional params, and return [] if the request cannot be "
            "expressed with these tools. Irreversible tools are gated by a human approver downstream."
        )
        body = json.dumps({"model": self.model, "max_tokens": 1000, "system": system,
                           "messages": [{"role": "user", "content": text}]}).encode()
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body,
            headers={"content-type": "application/json", "x-api-key": self.key,
                     "anthropic-version": "2023-06-01"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                reply = json.load(r)["content"][0]["text"]
            reply = re.sub(r"^```(?:json)?|```$", "", reply.strip(), flags=re.M).strip()
            steps = json.loads(reply)
            return [s for s in steps if isinstance(s, dict) and "tool" in s] or None
        except Exception:
            return None


class Planner:
    def __init__(self, llm=None):
        self.llm = llm if llm is not None else LLMPlanner()

    def plan(self, text):
        return rule_plan(text) or self.llm.plan(text)
