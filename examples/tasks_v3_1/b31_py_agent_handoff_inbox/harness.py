"""One contestant process per context. Only public port values cross this adapter."""

import json
import os
import sys
from pathlib import Path

wire = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
sys.path.insert(0, str(Path(__file__).resolve().parent))


def send(**data):
    print(json.dumps(data, allow_nan=False), file=wire, flush=True)


try:
    from contract import Ask, Reply, Presence, Card
    from solution import Inbox
    if not all(callable(getattr(Inbox, name, None)) for name in ("receive", "click", "screen", "report", "save")):
        raise TypeError("Inbox must implement the Workbench ports")
except Exception as exc:
    send(ok=False, error_kind="INTERFACE_ERROR", error=f"{type(exc).__name__}: {exc}"[:400])
    sys.exit(0)


def invoke(message):
    global inbox
    op, args = message["op"], message["args"]
    if op == "start":
        inbox = Inbox(*args)
    elif op == "screens":
        return {agent: invoke({"op": "screen", "args": [agent]}) for agent in args[0]}
    elif op == "screen":
        cards = inbox.screen(*args)
        if not isinstance(cards, dict) or not all(
            isinstance(key, str) and isinstance(value, Card) for key, value in cards.items()
        ):
            raise TypeError("expected dict[str, Card]")
        return {key: [value.text, value.button] for key, value in cards.items()}
    elif op == "report":
        answer = inbox.report(*args)
        if answer is not None and not (isinstance(answer, dict) and all(
            isinstance(k, str) and isinstance(v, str) for k, v in answer.items()
        )):
            raise TypeError("expected dict[str, str] or None")
        return answer
    elif op == "click":
        return inbox.click(*args)
    elif op == "save":
        return inbox.save()
    else:
        inbox.receive({"ask": Ask, "reply": Reply, "presence": Presence}[op](*args))


for line in sys.stdin:
    try:
        send(ok=True, value=invoke(json.loads(line)))
    except Exception as exc:
        send(ok=False, error=f"{type(exc).__name__}: {exc}"[:400])
