"""Local web app: python -m munshi.server  (http://127.0.0.1:8080)

It has no login, so it only listens on this computer.
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agent import Munshi
from .brain import AutoBrain, make_brain
from .demo import seed
from .store import DAY, Store

PAGE = Path(__file__).with_name("app.html")
MAX_BODY = 20_000


def state(agent):
    s = agent.store
    with s.lock:
        customers = []
        for c in s.all("SELECT * FROM customers ORDER BY id"):
            p = agent.memory.profile(c["id"])
            customers.append({
                "id": c["id"], "name": c["name"], "phone": c["phone"], "balance": s.money(p["ledger"]["balance"]),
                "overdue": bool(p["ledger"]["overdue"]), "notes": p["notes"], "orders": p["orders"],
                "paid_on_time": p["ledger"]["paid_on_time"], "settled": p["ledger"]["settled"],
                "messages": s.all("SELECT direction,text,at FROM messages WHERE customer_id=? ORDER BY id DESC LIMIT 60", c["id"])[::-1],
            })
        approvals = s.all("SELECT a.id,a.kind,a.summary,a.reasons,c.name FROM approvals a "
                          "JOIN customers c ON c.id=customer_id WHERE a.status='pending' ORDER BY a.id")
        for a in approvals:
            a["reasons"] = json.loads(a["reasons"])
        return {
            "business": s.get("business_name"), "now": s.now(),
            "brain": "LLM, offline rules as backup" if isinstance(agent.brain, AutoBrain) else "Offline rules (no API key)",
            "customers": customers, "approvals": approvals,
            "products": [{**p, "price": s.money(p["price"])} for p in s.products().values()],
            "audit": s.all("SELECT a.step,a.detail,a.at,c.name FROM audit a LEFT JOIN customers c ON c.id=a.customer_id "
                           "ORDER BY a.id DESC LIMIT 40"),
        }


def make_handler(agent, demo):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _local(self):
            """Refuse DNS-rebinding hosts."""
            return self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local():
                return self._send(403, {"error": "local use only"})
            if self.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html")
            if self.path == "/api/state":
                return self._send(200, {**state(agent), "demo": demo})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            # A JSON content type forces a CORS preflight, so other sites cannot post here.
            if not self._local() or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._send(403, {"error": "refused"})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= MAX_BODY:
                    raise ValueError("bad request size")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("expected an object")
                self._send(200, self._route(body))
            except (ValueError, KeyError, TypeError) as exc:
                self._send(400, {"error": str(exc)})
            except Exception as exc:  # keep the demo alive, but show the failure
                self.log_error("%r", exc)
                self._send(500, {"error": "Something went wrong. See the terminal."})

        def _route(self, body):
            if self.path == "/api/message":
                return agent.handle(str(body["phone"])[:30], str(body["text"]), str(body.get("name") or "")[:60] or None,
                                    body.get("external_id"))
            if self.path == "/api/decide":
                if not isinstance(body["approve"], bool):
                    raise ValueError("approve must be true or false")
                return agent.decide(int(body["id"]), body["approve"], body.get("reply"))
            if self.path == "/api/follow-up":
                return {"results": agent.follow_up()}
            if self.path == "/api/advance" and demo:
                days = min(30, max(1, int(body["days"])))
                agent.store.set("clock_offset", agent.store.get("clock_offset") + days * DAY)
                return {"ok": True}
            raise ValueError("unknown action")

        def log_message(self, fmt, *args):
            pass

        def log_error(self, fmt, *args):
            print("error:", fmt % args)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default="munshi_demo.db")
    ap.add_argument("--brain", choices=["auto", "rules"], default="auto")
    ap.add_argument("--no-demo", action="store_true", help="do not add demo data or the time controls")
    args = ap.parse_args()
    store = Store(args.db)
    if not args.no_demo:
        seed(store)
    agent = Munshi(store, make_brain(args.brain))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(agent, not args.no_demo))
    print(f"Munshi is running at http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
