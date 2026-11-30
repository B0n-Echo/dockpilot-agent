"""Breaks 2 and 2b: chat as Kailash on a throwaway DB. OPENROUTER_API_KEY=sk-or-broken uv run python scripts/break_it/break2.py "msg" ..."""
import sys, tempfile
from pathlib import Path
from dockpilot import db, trace
from dockpilot.auth import request_code, verify_code
from dockpilot.clock import DemoClock
from dockpilot.conversation import handle_message
from dockpilot.settings import SETTINGS
path = db.init_work_db(Path(tempfile.mkdtemp()) / "break2.db")
conn, clock = db.connect(path), DemoClock()
phone = "+91-9000010013"
code = request_code(conn, phone, clock, SETTINGS).code
s = verify_code(conn, phone, code, clock, SETTINGS).session
for text in sys.argv[1:]:
    r = handle_message(conn, s.session_id, text, clock, SETTINGS)
    print(f"\nDRIVER: {text}\nDOCKPILOT: {r.text}\n")
print(path)
