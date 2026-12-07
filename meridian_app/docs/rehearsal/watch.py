"""Rehearsal watcher: one stdout line per new copilot message or approval card.

Run it under a background monitor (or in a terminal) so every message and card is seen as it
appears:  python -u watch.py <project_id> [base_url]
"""
import json
import sys
import time

import httpx

PID = sys.argv[1]
BASE = f"{sys.argv[2] if len(sys.argv) > 2 else 'http://127.0.0.1:8093'}/api/projects/{PID}"
http = httpx.Client(timeout=30)
seen = len(http.get(f"{BASE}/chat/history").json())
if http.get(f"{BASE}/chat/status").json().get("busy"):
    seen = max(0, seen - 1)  # the copilot's current entry is unfinished: report it when it ends
cards: set[str] = set()


def one_line(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


while True:
    try:
        status = http.get(f"{BASE}/chat/status").json()
        h = http.get(f"{BASE}/chat/history").json()
        # While the copilot is busy its last entry is still being written (tool calls first, text
        # appended later), so hold it back until the turn ends.
        done = len(h) if not status.get("busy") else max(seen, len(h) - 1)
        for e in h[seen:done]:
            if e.get("role") in ("confirmation", "user"):
                continue  # cards are reported from the status below, once each
            text = e.get("text") or "(tools: " + ", ".join(c.get("name", "?") for c in e.get("tool_calls") or []) + ")"
            print(f"[{e.get('role', '?')}] {one_line(text, 900)}", flush=True)
        seen = done
        card = status.get("pending_confirmation")
        if card and (fid := card.get("function_call_id") or card.get("id")) not in cards:
            cards.add(fid)
            print(f"[CARD {fid}] {card.get('tool')}: {one_line(json.dumps(card.get('args', {}), default=str), 400)}",
                  flush=True)
    except Exception as e:  # noqa: BLE001 - keep watching through a server restart
        print(f"[watch error] {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    time.sleep(3)
