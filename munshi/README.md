# Munshi

An agent that handles orders, invoices and payment follow-ups for small businesses.
It reads customer messages, remembers each customer, does the routine work, and asks the owner before anything risky.

**Status: prototype.** The chat is simulated and the demo data is invented. No WhatsApp, email or bank is connected.

## Run it

```bash
pip install -r antahkarana_kernel/requirements.txt
python -m munshi.server
```

Open http://127.0.0.1:8080. For a scripted run in the terminal, use `python -m munshi.demo`.

To use a language model, copy `.env.example` to `.env`, set `ANTAHKARANA_LLM_PROVIDER=groq` and `GROQ_API_KEY`,
and remove the `ANTAHKARANA_LLM_BASE_URL`, `ANTAHKARANA_LLM_MODEL` and `ANTAHKARANA_LLM_API_KEY_ENV` lines.
Without a key, a simple keyword parser is used. The page header shows which one is active.

## How it works

1. **Understand** (`brain.py`): the model turns a message into a fixed structure. Unknown products and bad values are refused.
2. **Recall** (`memory.py`): past orders, notes and payment habits, using the kernel's Chitta memory, saved in SQLite.
3. **Check** (`observer.py`): the kernel's Turiya observer, extended to review each action before it runs.
4. **Act or ask** (`agent.py`): routine work runs; the rest waits for the owner. Every step is logged.

The model never sets a price, changes a balance or approves anything. It receives the message text and the product list,
not the customer's name, phone number or balance as separate fields. Whatever a customer types in the message is sent.

| Runs by itself | Waits for the owner |
|---|---|
| Normal orders within limits | Large, unusual or over-credit orders |
| Repeat orders | Orders from customers with overdue invoices |
| Price and balance questions | Payment claims, cancellations, complaints |
| First two payment reminders | Third reminder onwards |
| | Messages that try to instruct the agent |

## Tests and measurement

```bash
python -m pytest munshi/tests -q
```

```bash
python -m munshi.eval
```

The offline parser gets 25 of 32 messages right. It fails on Arabic and Devanagari text and on indirect phrasing.
The same author wrote the parser and the messages, so this is a regression check, not proof of real-world accuracy.
`python -m munshi.eval --brain llm` measures a real model; **that has not been run yet**.

## Not built yet

- A real messaging channel and a bank feed
- Login and more than one shop (the server only listens on your own computer)
- A schedule for follow-ups: `Munshi.follow_up()` has to be called daily
- Refunds, partial cancellations and tax
