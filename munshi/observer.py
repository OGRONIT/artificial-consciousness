"""Checks every action before it runs. Extends the kernel's Turiya observer.

Verdicts: "allow" runs now, "approve" waits for the owner, "block" never runs.
"""
import time
from dataclasses import dataclass, field

from antahkarana_kernel.modules.Observer import SystemAnomalyReport, TuriyaObserver


@dataclass
class Verdict:
    decision: str
    reasons: list = field(default_factory=list)


ALWAYS_ASK = {
    "record_payment": "A customer saying they paid is not proof. Check the bank first.",
    "cancel_order": "Cancelling changes stock and the customer's balance.",
    "escalate": "This needs a person.",
}


class ActionObserver(TuriyaObserver):
    def __init__(self, store):
        super().__init__()
        self.store = store

    def review(self, kind, params, profile, customer, suspicious=False, confidence=1.0):
        s, block, ask = self.store, [], []
        if kind == "create_order":
            self._check_order(params, profile, customer, block, ask)
        elif kind == "send_reminder":
            if params["stage"] > s.get("auto_reminders"):
                ask.append(f"{params['stage'] - 1} reminders already went out. You decide the next step.")
        elif kind in ALWAYS_ASK:
            ask.append(ALWAYS_ASK[kind])
        else:
            block.append(f"Unknown action: {kind}")
        if suspicious:
            ask.append("The message tries to give the agent instructions.")
        if confidence < 0.6 and kind != "escalate":
            ask.append("The agent is not sure it understood the message.")

        verdict = Verdict("block", block) if block else Verdict("approve", ask) if ask else Verdict("allow")
        if block or suspicious:
            with self.anomalies_lock:
                self.anomalies.append(SystemAnomalyReport(
                    anomaly_id=f"action_{len(self.anomalies) + 1}", timestamp=time.time(),
                    anomaly_type="blocked_action" if block else "instruction_in_message",
                    severity=0.9 if block else 0.7, affected_modules=["munshi"],
                    description="; ".join(block + ask), recommended_action="owner_review"))
        return verdict

    def _check_order(self, params, profile, customer, block, ask):
        s, products, total = self.store, self.store.products(), 0
        if not params["items"]:
            block.append("The order has no items.")
        for item in params["items"]:
            product, qty = products.get(item["sku"]), item["qty"]
            if product is None:
                block.append(f"Unknown product: {item['sku']}")
                continue
            if not isinstance(qty, int) or qty <= 0:
                block.append(f"Bad quantity for {product['name']}: {qty}")
                continue
            if qty > product["stock"]:
                block.append(f"Only {product['stock']} x {product['name']} in stock.")
            usual = profile["largest_qty"].get(item["sku"])
            if usual and qty > usual * s.get("unusual_quantity_factor"):
                ask.append(f"{qty} x {product['name']} is unusual. Their largest order was {usual}.")
            total += qty * product["price"]
        if block:
            return
        if total > s.get("auto_order_limit"):
            ask.append(f"Total {s.money(total)} is above the {s.money(s.get('auto_order_limit'))} automatic limit.")
        if not profile["orders"] and total > s.get("new_customer_limit"):
            ask.append(f"New customer, and {s.money(total)} is a large first order on credit.")
        after = profile["ledger"]["balance"] + total
        if after > customer["credit_limit"]:
            ask.append(f"Balance would be {s.money(after)}, over the {s.money(customer['credit_limit'])} credit limit.")
        if profile["ledger"]["overdue"]:
            days = max(i["overdue_days"] for i in profile["ledger"]["overdue"])
            ask.append(f"They have an unpaid invoice {days} day(s) overdue.")
