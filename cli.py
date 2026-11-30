"""Command line + interactive chat. Approvals are decided here, by a person."""
from __future__ import annotations

import argparse
import time

from .agent import Agent

HELP = """Examples
  add bill electricity 1850 due 2026-12-05
  pay electricity bill              (asks for approval)
  add renewal car insurance expires 2026-12-20 cost 9000
  renew car insurance               (asks for approval)
  set full_name="Santhosh Kannan N" phone=9999999999
  fill passport_renewal form dob=2005-01-01 address="Dindigul"
  submit form 1                     (asks for approval)
  plan a trip to Goa from 2026-12-20 to 2026-12-24 budget 30000
  book hotel Goa beach resort on 2026-12-20 cost 12000
  confirm booking 2                 (asks for approval)
  add milk, eggs, bread to groceries ; order groceries
  what's due                        list bills | list renewals | list bookings
Commands: pending | approve N.. | reject N.. | scan [days] | audit | help | quit"""

BUILTINS = {"help", "pending", "approve", "reject", "scan", "audit"}


def dispatch(agent, line, confirm):
    tokens = line.split()
    if not tokens:
        return []
    cmd, rest = tokens[0].lower(), tokens[1:]
    if cmd == "help":
        return [HELP]
    if cmd == "pending":
        p = agent.pending()
        return [f"#{a['id']} {a['preview']}" for a in p] or ["Nothing waiting for approval."]
    if cmd == "scan":
        return agent.scan(int(rest[0]) if rest else 7)
    if cmd == "audit":
        return [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))}  {ev:<9} {d}"
                for ts, ev, d in agent.store.audit()] or ["Audit log is empty."]
    if cmd in ("approve", "reject"):
        out = []
        for tok in rest:
            if not tok.isdigit():
                out.append(f"✗ '{tok}' is not an action number")
                continue
            if cmd == "reject":
                out.append(agent.reject(int(tok)))
                continue
            a = agent.store.get("action", int(tok))
            if a and a["status"] == "pending" and not confirm(a):
                out.append(f"– Skipped #{tok} (still pending)")
                continue
            out.append(agent.approve(int(tok)))
        return out or [f"Usage: {cmd} <number> [...]"]
    return agent.handle(line)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="adminagent", description="Approval-gated personal admin agent")
    ap.add_argument("--db", default="adminagent.db")
    ap.add_argument("--outbox", default="outbox")
    ap.add_argument("--yes", action="store_true", help="skip the y/N prompt when approving (use with care)")
    ap.add_argument("command", nargs="*", help="a request or command; omit for interactive chat")
    args = ap.parse_args(argv)
    agent = Agent(db=args.db, outbox=args.outbox)

    def confirm(a):
        if args.yes:
            return True
        return input(f"\n  APPROVE #{a['id']}?  {a['preview']}\n  [y/N] ").strip().lower() in ("y", "yes")

    if args.command:
        print("\n".join(dispatch(agent, " ".join(args.command), confirm)))
        return
    print("Admin agent ready. Irreversible actions always wait for your approval. 'help' for examples.")
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if line.lower() in ("quit", "exit"):
            break
        print("\n".join(dispatch(agent, line, confirm)))
