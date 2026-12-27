"""Measures message understanding: python -m munshi.eval [--brain llm]

The messages were written by the same author as the offline rules, so treat the
offline score as a regression check, not as evidence of real-world accuracy.
"""
import argparse
import json
import time
from pathlib import Path

from .brain import LLMBrain, RuleBrain
from .demo import seed
from .store import Store

CASES = Path(__file__).with_name("eval_cases.json")


def run(brain, delay=0):
    store = Store()
    seed(store)
    products, rows = store.products(), []
    for case in json.loads(CASES.read_text(encoding="utf-8")):
        try:
            got = brain.understand(case["text"], products)
            items = {i["sku"]: i["qty"] for i in got["items"]}
            ok = got["intent"] == case["intent"]
            if "items" in case:
                ok = ok and items == case["items"]
            if "amount" in case:
                ok = ok and got["amount"] == case["amount"]
            found = f"{got['intent']} {items or ''}"
        except Exception as exc:
            ok, found = False, f"error: {exc}"
        rows.append((ok, case, found))
        time.sleep(delay)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--brain", choices=["rules", "llm"], default="rules")
    ap.add_argument("--delay", type=float, default=0, help="seconds between model calls, for rate limits")
    args = ap.parse_args()
    rows = run(LLMBrain() if args.brain == "llm" else RuleBrain(), args.delay)
    for ok, case, found in rows:
        if not ok:
            print(f"MISS  {case['text']!r}\n      expected {case['intent']} {case.get('items', '')}, got {found}")
    print(f"\n{args.brain}: {sum(r[0] for r in rows)}/{len(rows)} correct")


if __name__ == "__main__":
    main()
