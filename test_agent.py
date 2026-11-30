import glob
import os
import tempfile
import unittest
from datetime import date, timedelta

from adminagent import Agent
from adminagent.planner import Planner


class NoLLM:
    def plan(self, text):
        return None


class RogueLLM:
    """A planner that tries to pay a bill directly - must still hit the approval gate."""
    def plan(self, text):
        return [{"tool": "bills.pay", "params": {"bill": "1"}}]


def iso(days):
    return (date.today() + timedelta(days=days)).isoformat()


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = self.make()

    def make(self, planner=None):
        return Agent(db=os.path.join(self.tmp.name, "t.db"), outbox=os.path.join(self.tmp.name, "out"),
                     planner=planner or Planner(llm=NoLLM()))

    def tearDown(self):
        self.tmp.cleanup()

    def receipts(self):
        return glob.glob(os.path.join(self.tmp.name, "out", "receipts", "*.json"))

    def bill(self, amount=1850):
        self.agent.handle(f"add bill electricity {amount} due {iso(3)}")

    # --- the core safety property
    def test_reversible_runs_irreversible_waits(self):
        self.bill()
        self.assertEqual(self.agent.pending(), [])
        out = self.agent.handle("pay electricity bill")
        self.assertIn("needs your approval", out[0])
        self.assertEqual(self.agent.store.get("bill", 1)["status"], "unpaid")
        self.assertEqual(self.receipts(), [])

    def test_approve_executes_once(self):
        self.bill()
        self.agent.handle("pay electricity")
        self.assertIn("Paid", self.agent.approve(1))
        self.assertEqual(self.agent.store.get("bill", 1)["status"], "paid")
        self.assertEqual(len(self.receipts()), 1)
        self.assertIn("already executed", self.agent.approve(1))
        self.assertEqual(len(self.receipts()), 1)

    def test_reject_blocks_execution(self):
        self.bill()
        self.agent.handle("pay electricity")
        self.agent.reject(1)
        self.assertIn("already rejected", self.agent.approve(1))
        self.assertEqual(self.agent.store.get("bill", 1)["status"], "unpaid")

    def test_llm_cannot_bypass_gate(self):
        a = self.make(Planner(llm=RogueLLM()))
        a.handle(f"add bill rent 9000 due {iso(2)}")
        a.handle("please settle my rent somehow")
        self.assertEqual(len(a.pending()), 1)
        self.assertEqual(a.store.get("bill", 1)["status"], "unpaid")

    def test_approval_is_bound_to_what_was_shown(self):
        self.bill(1850)
        self.agent.handle("pay electricity")
        self.agent.store.update("bill", 1, amount=99999)  # changed after the human saw the request
        self.assertIn("changed", self.agent.approve(1))
        self.assertEqual(self.agent.store.get("bill", 1)["status"], "unpaid")
        self.assertEqual(self.receipts(), [])

    def test_duplicate_request_not_queued_twice(self):
        self.bill()
        self.agent.handle("pay electricity")
        self.agent.handle("pay electricity")
        self.assertEqual(len(self.agent.pending()), 1)

    def test_scan_queues_but_never_pays(self):
        self.bill()
        self.agent.handle(f"add renewal car insurance expires {iso(5)} cost 9000")
        self.agent.handle(f"add renewal passport expires {iso(400)}")
        self.agent.scan(7)
        self.agent.scan(7)
        self.assertEqual({a["tool"] for a in self.agent.pending()}, {"bills.pay", "renewals.renew"})
        self.assertEqual(len(self.agent.pending()), 2)
        self.assertEqual(self.receipts(), [])

    def test_renewal_extends_expiry(self):
        exp = iso(5)
        self.agent.handle(f"add renewal car insurance expires {exp} cost 9000")
        self.agent.handle("renew car insurance")
        self.agent.approve(1)
        new = self.agent.store.get("renewal", 1)["expires"]
        self.assertEqual(new, (date.fromisoformat(exp) + timedelta(days=365)).isoformat())

    def test_form_flow(self):
        self.agent.handle("fill address_change form full_name=Asha")
        self.assertEqual(self.agent.store.get("form", 1)["missing"], ["old_address", "new_address", "phone"])
        self.assertIn("incomplete", self.agent.handle("submit form 1")[0])
        self.assertEqual(self.agent.pending(), [])
        self.agent.handle('set full_name=Asha phone=999 old_address="1 A St" new_address="2 B St"')
        self.agent.handle("fill address_change form")  # profile pre-fills the rest
        self.assertEqual(self.agent.store.get("form", 2)["missing"], [])
        self.assertEqual(self.agent.store.get("form", 2)["values"]["full_name"], "Asha")
        self.assertIn("needs your approval", self.agent.handle("submit form 2")[0])

    def test_trip_holds_but_does_not_book(self):
        out = self.agent.handle(f"plan a trip to Goa from {iso(30)} to {iso(34)} budget 30000")
        self.assertIn("Itinerary saved", out[0])
        held = self.agent.store.all("booking")
        self.assertEqual({b["status"] for b in held}, {"held"})
        self.assertEqual(len(held), 2)
        self.assertEqual(self.agent.pending(), [])
        self.agent.handle("confirm booking 2")
        self.assertEqual(len(self.agent.pending()), 1)
        self.assertEqual(self.agent.store.get("booking", 2)["status"], "held")

    def test_grocery_flow(self):
        self.agent.handle("add milk, eggs and bread to groceries")
        self.agent.handle("remove eggs from groceries")
        self.assertEqual([g["name"] for g in self.agent.store.all("grocery")], ["milk", "bread"])
        out = self.agent.handle("order groceries")[0]
        self.assertIn("milk", out)
        self.agent.approve(1)
        self.assertEqual([g["status"] for g in self.agent.store.all("grocery")], ["ordered", "ordered"])
        self.assertIn("empty", self.agent.handle("order groceries")[0])

    def test_audit_trail(self):
        self.bill()
        self.agent.handle("pay electricity")
        self.agent.approve(1)
        events = [e for _, e, _ in self.agent.store.audit()]
        self.assertEqual(events[:3], ["executed", "approved", "proposed"])

    def test_bad_input_is_reported_not_crashing(self):
        self.assertIn("not a valid date", self.agent.handle("add bill gas 100 due 2026-13-45")[0])
        self.assertIn("couldn't work out", self.agent.handle("dance for me")[0])
        self.assertIn("No bill matching", self.agent.handle("pay unicorn")[0])


if __name__ == "__main__":
    unittest.main()
