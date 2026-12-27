"""Customer memory on top of the kernel's Chitta module.

Chitta itself is in-process only, so episodes are written to SQLite and loaded
back into it on start.
"""
import logging

from antahkarana_kernel.modules.MemoryContinuity import ChittaMemoryDB

logging.getLogger("antahkarana_kernel").setLevel(logging.WARNING)

OUTCOMES = {"done": ("success", 1.0), "queued": ("partial", 0.5), "asked": ("partial", 0.5),
            "blocked": ("conflict", 0.0), "rejected": ("failure", 0.0)}


class CustomerMemory:
    def __init__(self, store):
        self.store = store
        self.chitta = ChittaMemoryDB()
        self.chitta.load_exported_memories({"memories": [
            {"memory_id": f"ep{e['id']}", "timestamp": e["at"], "content": e["content"],
             "interaction_type": e["kind"], "outcome": OUTCOMES[e["outcome"]][0],
             "success_score": OUTCOMES[e["outcome"]][1], "tags": [f"customer:{e['customer_id']}"]}
            for e in store.all("SELECT * FROM episodes ORDER BY id")]})

    def remember(self, customer_id, kind, outcome, content):
        self.store.run("INSERT INTO episodes(customer_id,kind,outcome,content,at) VALUES(?,?,?,?,?)",
                       customer_id, kind, outcome, content, self.store.now())
        label, score = OUTCOMES[outcome]
        self.chitta.record_experience(content=content, interaction_type=kind, outcome=label,
                                      success_score=score, logic_conflicts=int(outcome == "blocked"),
                                      tags=[f"customer:{customer_id}"])

    def recent(self, customer_id, limit=5):
        tag = f"customer:{customer_id}"
        found = [m for m in self.chitta.retrieve_recent_experiences(len(self.chitta.memories)) if tag in m.tags]
        return [m.content for m in found[-limit:]]

    def profile(self, customer_id):
        """What the agent knows about a customer, each fact traceable to a row."""
        s = self.store
        ledger = s.ledger(customer_id)
        largest = {r["sku"]: r["top"] for r in s.all(
            "SELECT sku, MAX(qty) AS top FROM order_items JOIN orders ON orders.id=order_id "
            "WHERE customer_id=? AND status='confirmed' GROUP BY sku", customer_id)}
        return {
            "ledger": ledger,
            "orders": len(ledger["invoices"]),
            "largest_qty": largest,
            "notes": [n["text"] for n in s.all("SELECT text FROM notes WHERE customer_id=? ORDER BY id", customer_id)],
            "reliable": ledger["settled"] >= 2 and ledger["paid_on_time"] / ledger["settled"] >= 0.8
            and not ledger["overdue"],
        }
