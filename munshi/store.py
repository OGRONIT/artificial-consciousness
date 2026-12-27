"""SQLite ledger. Money is stored as integers in minor units (fils, paise, cents)."""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

DAY = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS products(
  sku TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL,
  price INTEGER NOT NULL CHECK(price > 0), stock INTEGER NOT NULL CHECK(stock >= 0),
  aliases TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY, phone TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  credit_limit INTEGER NOT NULL, promise_until REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  text TEXT NOT NULL, at REAL NOT NULL, UNIQUE(customer_id, text));
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  total INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed',
  created_at REAL NOT NULL, due_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS order_items(
  order_id INTEGER NOT NULL REFERENCES orders(id), sku TEXT NOT NULL REFERENCES products(sku),
  qty INTEGER NOT NULL CHECK(qty > 0), price INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  amount INTEGER NOT NULL CHECK(amount > 0), reference TEXT, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  stage INTEGER NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  direction TEXT NOT NULL, text TEXT NOT NULL, external_id TEXT UNIQUE, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  kind TEXT NOT NULL, params TEXT NOT NULL, reasons TEXT NOT NULL, summary TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', at REAL NOT NULL, decided_at REAL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, customer_id INTEGER, step TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS episodes(
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, kind TEXT NOT NULL,
  outcome TEXT NOT NULL, content TEXT NOT NULL, at REAL NOT NULL);
"""

DEFAULTS = {
    "business_name": "My Shop",
    "currency": "AED",
    "payment_terms_days": 7,
    "auto_order_limit": 100000,        # 1,000.00: larger orders need the owner
    "new_customer_limit": 30000,       # 300.00: first order on credit
    "default_credit_limit": 200000,
    "unusual_quantity_factor": 3,
    "reminder_gap_days": 3,
    "auto_reminders": 2,               # after this many, the owner decides
    "clock_offset": 0,                 # seconds, moved only by the demo
}


class Store:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._depth = 0
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        for key, value in DEFAULTS.items():
            self.db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (key, json.dumps(value)))

    @contextmanager
    def tx(self):
        """All-or-nothing block; nested blocks join the outer one."""
        with self.lock:
            outer = self._depth == 0
            if outer:
                self.db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer:
                    self.db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outer:
                self.db.execute("COMMIT")

    def all(self, sql, *args):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql, *args):
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args)

    def get(self, key):
        return json.loads(self.one("SELECT value FROM settings WHERE key=?", key)["value"])

    def set(self, key, value):
        self.run("INSERT OR REPLACE INTO settings VALUES(?,?)", key, json.dumps(value))

    def now(self):
        return time.time() + self.get("clock_offset")

    def money(self, minor):
        return f"{self.get('currency')} {minor / 100:,.2f}"

    def log(self, customer_id, step, detail):
        self.run("INSERT INTO audit(customer_id,step,detail,at) VALUES(?,?,?,?)",
                 customer_id, step, detail, self.now())

    def customer(self, phone, name=None):
        row = self.one("SELECT * FROM customers WHERE phone=?", phone)
        if row is None:
            self.run("INSERT INTO customers(phone,name,credit_limit,created_at) VALUES(?,?,?,?)",
                     phone, name or phone, self.get("default_credit_limit"), self.now())
            row = self.one("SELECT * FROM customers WHERE phone=?", phone)
        return row

    def products(self):
        return {p["sku"]: p for p in self.all("SELECT * FROM products ORDER BY name")}

    def order_items(self, order_id):
        return self.all("SELECT i.sku, i.qty, i.price, p.name, p.unit FROM order_items i "
                        "JOIN products p USING(sku) WHERE order_id=?", order_id)

    def last_order(self, customer_id):
        return self.one("SELECT * FROM orders WHERE customer_id=? AND status='confirmed' "
                        "ORDER BY id DESC LIMIT 1", customer_id)

    def ledger(self, customer_id):
        """Balance and per-invoice state, paying off the oldest invoice first."""
        now = self.now()
        payments = self.all("SELECT * FROM payments WHERE customer_id=? ORDER BY at, id", customer_id)
        orders = self.all("SELECT * FROM orders WHERE customer_id=? AND status='confirmed' ORDER BY id", customer_id)
        paid = sum(p["amount"] for p in payments)
        invoices, before = [], 0
        for order in orders:
            after = before + order["total"]
            remaining = min(order["total"], max(0, after - paid))
            settled_at = None
            if remaining == 0:
                running = 0
                for p in payments:
                    running += p["amount"]
                    if running >= after:
                        settled_at = p["at"]
                        break
            invoices.append({"id": order["id"], "total": order["total"], "remaining": remaining,
                             "due_at": order["due_at"], "settled_at": settled_at,
                             "overdue_days": int((now - order["due_at"]) // DAY)
                             if remaining and now > order["due_at"] else 0})
            before = after
        settled = [i for i in invoices if i["settled_at"]]
        return {
            "balance": before - paid,
            "invoices": invoices,
            "overdue": [i for i in invoices if i["remaining"] and now > i["due_at"]],
            "settled": len(settled),
            "paid_on_time": sum(i["settled_at"] <= i["due_at"] for i in settled),
        }
