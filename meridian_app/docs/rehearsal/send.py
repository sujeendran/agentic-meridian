"""Rehearsal replies, sent at once (never waits for the copilot):
  python send.py <project_id> say "text"     a chat message
  python send.py <project_id> ok|no ["note"] answer the pending approval card
Base URL: MERIDIAN_REHEARSAL_URL (default http://127.0.0.1:8093).
"""
import os
import sys

import httpx

PID, cmd = sys.argv[1], sys.argv[2]
BASE = f"{os.environ.get('MERIDIAN_REHEARSAL_URL', 'http://127.0.0.1:8093')}/api/projects/{PID}"
http = httpx.Client(timeout=30)
if cmd == "say":
    http.post(f"{BASE}/chat", json={"text": sys.argv[3]}).raise_for_status()
    print("sent")
else:
    card = http.get(f"{BASE}/chat/status").json().get("pending_confirmation")
    if not card:
        sys.exit("no pending card")
    body = {"confirmed": cmd == "ok", **({"comment": sys.argv[3]} if len(sys.argv) > 3 else {})}
    http.post(f"{BASE}/chat/confirmations/{card.get('function_call_id') or card.get('id')}", json=body).raise_for_status()
    print(f"{cmd}: {card.get('tool')}")
