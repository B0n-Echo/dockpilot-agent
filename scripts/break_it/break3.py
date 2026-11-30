"""Break 3: a fake AI gives 9 kinds of bad answer; prints which reader DockPilot used. uv run python scripts/break_it/break3.py"""
import json
from dockpilot import trace
from dockpilot.clock import DemoClock
from dockpilot.llm_reader import read_message_ai
trace.set_enabled(False)
now = DemoClock().now()
ok = {"intent": "REPORT_DELAY", "eta": "11:15", "eta_confidence": "HIGH", "delay_minutes": 75, "delay_reason": "TRAFFIC",
      "not_before": None, "leave_by": None, "urgent": False, "shipment_ref": None}
cases = {
  "plain text, not JSON": "Sure! The driver will arrive at about 11:15.",
  "invented intent": json.dumps({**ok, "intent": "BOOK_IT_NOW"}),
  "impossible time 25:99": json.dumps({**ok, "eta": "25:99"}),
  "negative delay": json.dumps({**ok, "delay_minutes": -30}),
  "injection in shipment_ref": json.dumps({**ok, "shipment_ref": "SHP1013; DROP TABLE appointments"}),
  "intent missing": json.dumps({k: v for k, v in ok.items() if k != "intent"}),
  "extra field confirm=true": json.dumps({**ok, "confirm_booking": True, "slot": "D2 12:00"}),
  "empty answer": "",
  "WRONG BUT BELIEVABLE eta 09:50": json.dumps({**ok, "eta": "09:50"}),
}
for name, raw in cases.items():
    r = read_message_ai("Stuck in traffic, reaching 11:15", now, call=lambda m, raw=raw: raw)
    print(f"{name:32} -> read_by={r.read_by:5} intent={r.intent} eta={r.eta and r.eta.strftime('%H:%M')}")
