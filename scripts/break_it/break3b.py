"""Break 3 in a chat: the fake AI reads 11:15 as FAKE_ETA. uv run python scripts/break_it/break3b.py 09:50 "Stuck in traffic, reaching 11:15""""
import json, sys, tempfile
from functools import partial
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.clock import DemoClock
from dockpilot.conversation import handle_message
from dockpilot.llm_reader import read_message_ai
from dockpilot.settings import SETTINGS
fake_eta = sys.argv[1]
raw = json.dumps({"intent": "REPORT_DELAY", "eta": fake_eta, "eta_confidence": "HIGH", "delay_minutes": None,
                  "delay_reason": "TRAFFIC", "not_before": None, "leave_by": None, "urgent": False, "shipment_ref": None})
reader = partial(read_message_ai, call=lambda m: raw)
path = db.init_work_db(Path(tempfile.mkdtemp()) / "break3.db")
conn, clock = db.connect(path), DemoClock()
phone = "+91-9000010013"
s = verify_code(conn, phone, request_code(conn, phone, clock, SETTINGS).code, clock, SETTINGS).session
for text in sys.argv[2:]:
    r = handle_message(conn, s.session_id, text, clock, SETTINGS, reader)
    print(f"DRIVER: {text}\nDOCKPILOT: {r.text}\n")
print(path)
