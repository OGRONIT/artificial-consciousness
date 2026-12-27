"""The agent loop: understand, recall, plan, check, then act or ask the owner."""
import json

from .brain import INJECTION, make_brain
from .memory import CustomerMemory
from .observer import ActionObserver
from .store import DAY, Store


class Munshi:
    def __init__(self, store=None, brain=None):
        self.store = store or Store()
        self.brain = brain or make_brain()
        self.memory = CustomerMemory(self.store)
        self.observer = ActionObserver(self.store)

    # ---- incoming messages -------------------------------------------------

    def handle(self, phone, text, name=None, external_id=None):
        """Process one customer message and return what happened."""
        s, text = self.store, (text or "").strip()[:2000]
        if not text:
            raise ValueError("empty message")
        with s.lock:
            if external_id and s.one("SELECT 1 FROM messages WHERE external_id=?", external_id):
                return {"status": "duplicate", "reply": None, "reasons": []}
            customer = s.customer(phone, name)
            s.run("INSERT INTO messages(customer_id,direction,text,external_id,at) VALUES(?,'in',?,?,?)",
                  customer["id"], text, external_id, s.now())
        # The model call can take seconds, so it runs outside the lock.
        meaning = self.brain.understand(text, s.products())
        with s.tx():
            customer = s.customer(phone)
            detail = f"{meaning['intent']} (read by {meaning['source']}, confidence {meaning['confidence']:.2f})"
            if meaning.get("fallback_reason"):
                detail += f"; model unavailable: {meaning['fallback_reason']}"
            s.log(customer["id"], "understood", detail)
            result = self._plan(customer, text, meaning, bool(INJECTION.search(text)))
            self._say(customer["id"], result["reply"])
        result["intent"] = meaning["intent"]
        return result

    def _plan(self, customer, text, m, suspicious):
        s, cid, intent = self.store, customer["id"], m["intent"]
        profile = self.memory.profile(cid)
        if suspicious and intent not in ("order", "repeat_order", "payment_claim", "cancel"):
            return self._propose(customer, "escalate", {"text": text}, m, True)
        if m["note"]:
            s.run("INSERT OR IGNORE INTO notes(customer_id,text,at) VALUES(?,?,?)", cid, m["note"], s.now())
            s.log(cid, "remembered", m["note"])

        if intent in ("order", "repeat_order"):
            items = self._merge(m["items"])
            if intent == "repeat_order" and not items:
                last = s.last_order(cid)
                if not last:
                    return self._ask(cid, "I can't find an earlier order from you. What would you like to order?")
                items = [{"sku": i["sku"], "qty": i["qty"]} for i in s.order_items(last["id"])]
                s.log(cid, "recalled", f"Order #{last['id']}: {self._describe(items)}")
            if not items:
                return self._ask(cid, "What would you like to order, and how many?")
            missing = [s.products()[i["sku"]]["name"] for i in items if i["qty"] is None]
            if missing:
                return self._ask(cid, f"How many {' and '.join(missing)} would you like? Whole units only, please.")
            return self._propose(customer, "create_order", {"items": items}, m, suspicious)

        if intent == "payment_claim":
            if not m["amount"] or m["amount"] <= 0:
                return self._ask(cid, "Thank you. How much did you send, and what is the payment reference?")
            return self._propose(customer, "record_payment",
                                 {"amount": m["amount"], "reference": m["reference"]}, m, suspicious)

        if intent == "cancel":
            order = s.last_order(cid) if m["order_id"] is None else s.one(
                "SELECT * FROM orders WHERE id=? AND customer_id=? AND status='confirmed'", m["order_id"], cid)
            if not order:
                return self._ask(cid, "I can't find that order on your account. Which order number is it?")
            return self._propose(customer, "cancel_order", {"order_id": order["id"]}, m, suspicious)

        if intent == "promise_to_pay":
            if profile["ledger"]["balance"] <= 0:
                return self._done(cid, intent, "You have nothing to pay right now. Thank you!")
            if customer["promise_until"]:  # one promise per unpaid balance, or reminders never restart
                return self._propose(customer, "escalate", {"text": text}, m, suspicious)
            days = min(7, max(1, m["days"] or 1))
            s.run("UPDATE customers SET promise_until=? WHERE id=?", s.now() + days * DAY, cid)
            return self._done(cid, intent, f"Thank you. I've noted that you'll pay {s.money(profile['ledger']['balance'])} "
                                           f"within {days} day{'s' * (days > 1)}.")

        if intent == "balance":
            open_ = [i for i in profile["ledger"]["invoices"] if i["remaining"]]
            if not open_:
                return self._done(cid, intent, "You have no unpaid invoices. Thank you!")
            lines = ", ".join(f"INV-{i['id']} {s.money(i['remaining'])}"
                              + (f" ({i['overdue_days']} days overdue)" if i["overdue_days"] else "") for i in open_)
            return self._done(cid, intent, f"Your balance is {s.money(profile['ledger']['balance'])}: {lines}.")

        if intent == "price":
            wanted = [i["sku"] for i in self._merge(m["items"])] or list(s.products())
            return self._done(cid, intent, "Prices: " + ", ".join(
                f"{p['name']} {s.money(p['price'])} per {p['unit']}"
                for sku, p in s.products().items() if sku in wanted) + ".")

        if intent == "preference" and m["note"]:
            return self._done(cid, intent, "Noted. I'll remember that for your future orders.")
        return self._propose(customer, "escalate", {"text": text}, m, suspicious)

    # ---- check, then act or queue --------------------------------------------

    def _propose(self, customer, kind, params, meaning=None, suspicious=False):
        s, cid = self.store, customer["id"]
        verdict = self.observer.review(kind, params, self.memory.profile(cid), customer, suspicious,
                                       meaning["confidence"] if meaning else 1.0)
        summary = self._summary(kind, params)
        s.log(cid, "checked", f"{summary}: {verdict.decision}" + "".join(f" | {r}" for r in verdict.reasons))
        if verdict.decision == "block":
            self.memory.remember(cid, kind, "blocked", summary)
            return {"status": "blocked", "reasons": verdict.reasons,
                    "reply": "I can't place that order. " + " ".join(verdict.reasons)}
        if verdict.decision == "approve":
            s.run("INSERT INTO approvals(customer_id,kind,params,reasons,summary,at) VALUES(?,?,?,?,?,?)",
                  cid, kind, json.dumps(params), json.dumps(verdict.reasons), summary, s.now())
            self.memory.remember(cid, kind, "queued", summary)
            reply = {"create_order": f"Thanks! I have your order ({self._describe(params.get('items', []))}). "
                                     "The owner will confirm it shortly.",
                     "record_payment": "Thank you. We'll check the payment and confirm it.",
                     "cancel_order": f"I've asked the owner to cancel order #{params.get('order_id')}. We'll confirm soon.",
                     "send_reminder": None}.get(kind, "Thank you. I've passed this to the owner, who will reply soon.")
            return {"status": "needs_approval", "reasons": verdict.reasons, "reply": reply}
        reply = self._execute(cid, kind, params)
        return {"status": "done", "reasons": [], "reply": reply}

    def _execute(self, cid, kind, params):
        """The only place that changes orders, stock, payments or reminders."""
        s = self.store
        with s.tx():
            if kind == "create_order":
                products = s.products()
                total = sum(i["qty"] * products[i["sku"]]["price"] for i in params["items"])
                due = s.now() + s.get("payment_terms_days") * DAY
                order_id = s.run("INSERT INTO orders(customer_id,total,created_at,due_at) VALUES(?,?,?,?)",
                                 cid, total, s.now(), due).lastrowid
                for i in params["items"]:
                    s.run("INSERT INTO order_items VALUES(?,?,?,?)", order_id, i["sku"], i["qty"], products[i["sku"]]["price"])
                    s.run("UPDATE products SET stock=stock-? WHERE sku=?", i["qty"], i["sku"])
                notes = self.memory.profile(cid)["notes"]
                reply = (f"Order #{order_id} confirmed: {self._describe(params['items'])}. "
                         f"Invoice INV-{order_id}, {s.money(total)}, due in {s.get('payment_terms_days')} days."
                         + (f" Your note: {notes[-1]}" if notes else ""))
            elif kind == "record_payment":
                s.run("INSERT INTO payments(customer_id,amount,reference,at) VALUES(?,?,?,?)",
                      cid, params["amount"], params["reference"], s.now())
                s.run("UPDATE customers SET promise_until=0 WHERE id=?", cid)
                balance = s.ledger(cid)["balance"]
                reply = f"We received your payment of {s.money(params['amount'])}. " + (
                    f"Remaining balance: {s.money(balance)}." if balance > 0 else
                    f"You have {s.money(-balance)} in credit." if balance < 0 else "Your account is clear. Thank you!")
            elif kind == "cancel_order":
                changed = s.run("UPDATE orders SET status='cancelled' WHERE id=? AND customer_id=? AND status='confirmed'",
                                params["order_id"], cid).rowcount
                if not changed:
                    raise ValueError("That order is already cancelled.")
                for i in s.order_items(params["order_id"]):
                    s.run("UPDATE products SET stock=stock+? WHERE sku=?", i["qty"], i["sku"])
                reply = f"Order #{params['order_id']} is cancelled and INV-{params['order_id']} is no longer due."
            elif kind == "send_reminder":
                s.run("INSERT INTO reminders(customer_id,stage,at) VALUES(?,?,?)", cid, params["stage"], s.now())
                reply = params["text"]
            elif kind == "escalate":
                reply = None  # the owner answers in person
            else:
                raise ValueError(f"unknown action {kind}")
            s.log(cid, "acted", self._summary(kind, params))
            self.memory.remember(cid, kind, "done", self._summary(kind, params))
        return reply

    def decide(self, approval_id, approve, reply=None):
        """Owner's decision. Safe to call twice: only the first call counts."""
        s = self.store
        with s.tx():
            row = s.one("SELECT * FROM approvals WHERE id=?", approval_id)
            if row is None:
                raise ValueError("No such approval.")
            if row["status"] != "pending":
                raise ValueError(f"Already {row['status']}.")
            cid, kind, params = row["customer_id"], row["kind"], json.loads(row["params"])
            customer = s.one("SELECT * FROM customers WHERE id=?", cid)
            if approve:
                # Stock or balance may have changed while this waited.
                verdict = self.observer.review(kind, params, self.memory.profile(cid), customer)
                if verdict.decision == "block":
                    raise ValueError(" ".join(verdict.reasons))
                if kind == "send_reminder":
                    if not s.ledger(cid)["overdue"]:
                        raise ValueError("Nothing is overdue any more. Reject this reminder.")
                    params["text"] = self._reminder_text(customer, params["stage"])
                message = self._execute(cid, kind, params)
            else:
                self.memory.remember(cid, kind, "rejected", row["summary"])
                message = {"create_order": "Sorry, we can't take this order right now. Please call us.",
                           "record_payment": "We couldn't find that payment yet. Please share the bank receipt.",
                           "cancel_order": "Sorry, this order can't be cancelled now. Please call us."}.get(kind)
            s.run("UPDATE approvals SET status=?, decided_at=? WHERE id=?",
                  "approved" if approve else "rejected", s.now(), approval_id)
            s.log(cid, "owner", f"{'approved' if approve else 'rejected'}: {row['summary']}")
            message = (reply or "").strip()[:1000] or message
            self._say(cid, message)
        return {"status": "approved" if approve else "rejected", "reply": message}

    # ---- work the agent starts by itself ---------------------------------------

    def follow_up(self):
        """Chase overdue invoices. Meant to run on a schedule, e.g. daily."""
        s, results = self.store, []
        with s.tx():
            for customer in s.all("SELECT * FROM customers ORDER BY id"):
                cid, now = customer["id"], s.now()
                overdue = s.ledger(cid)["overdue"]
                if not overdue:
                    continue
                if customer["promise_until"] > now:
                    s.log(cid, "waited", "Customer promised to pay; no reminder sent.")
                    continue
                if s.one("SELECT 1 FROM approvals WHERE customer_id=? AND status='pending' "
                         "AND kind IN ('record_payment','send_reminder')", cid):
                    continue
                sent = s.all("SELECT at FROM reminders WHERE customer_id=? AND at>=? ORDER BY at",
                             cid, min(i["due_at"] for i in overdue))
                if sent and now - sent[-1]["at"] < s.get("reminder_gap_days") * DAY:
                    continue
                stage = len(sent) + 1
                result = self._propose(customer, "send_reminder",
                                       {"stage": stage, "text": self._reminder_text(customer, stage)})
                self._say(cid, result["reply"])
                results.append({"customer": customer["name"], **result})
        return results

    def _reminder_text(self, customer, stage):
        s, ledger = self.store, self.store.ledger(customer["id"])
        amount = s.money(sum(i["remaining"] for i in ledger["overdue"]))
        ids = ", ".join(f"INV-{i['id']}" for i in ledger["overdue"])
        good = ledger["settled"] >= 2 and ledger["paid_on_time"] / ledger["settled"] >= 0.8
        if stage == 1 and good:
            return f"Hi {customer['name']}, you usually pay on time, so this may have slipped by: {amount} ({ids}) is past due."
        if stage == 1:
            return f"Hi {customer['name']}, a reminder that {amount} ({ids}) is past due. When can we expect it?"
        return f"Hi {customer['name']}, {amount} ({ids}) is still unpaid. Please pay or tell us the date you will."

    # ---- helpers -----------------------------------------------------------------

    @staticmethod
    def _merge(items):
        merged = {}
        for i in items:
            old = merged.get(i["sku"], 0)
            merged[i["sku"]] = None if old is None or i["qty"] is None else old + i["qty"]
        return [{"sku": sku, "qty": qty} for sku, qty in merged.items()]

    def _describe(self, items):
        products = self.store.products()
        return ", ".join(f"{i['qty']} x {products[i['sku']]['name']} ({products[i['sku']]['unit']})" for i in items)

    def _summary(self, kind, params):
        if kind == "create_order":
            products = self.store.products()
            total = sum(i["qty"] * products[i["sku"]]["price"] for i in params["items"])
            return f"Order {self._describe(params['items'])}, {self.store.money(total)}"
        if kind == "record_payment":
            return f"Payment {self.store.money(params['amount'])}, ref {params['reference'] or 'not given'}"
        if kind == "cancel_order":
            return f"Cancel order #{params['order_id']}"
        if kind == "send_reminder":
            return f"Payment reminder {params['stage']}"
        return f"Customer needs a person: {params.get('text', '')[:200]}"

    def _say(self, cid, text):
        """Outgoing messages are only recorded; no real channel is connected yet."""
        if text:
            self.store.run("INSERT INTO messages(customer_id,direction,text,at) VALUES(?,'out',?,?)",
                           cid, text, self.store.now())

    def _ask(self, cid, question):
        self.memory.remember(cid, "clarify", "asked", question)
        self.store.log(cid, "asked", question)
        return {"status": "asked", "reply": question, "reasons": []}

    def _done(self, cid, kind, reply):
        self.memory.remember(cid, kind, "done", reply)
        self.store.log(cid, "answered", kind)
        return {"status": "done", "reply": reply, "reasons": []}
