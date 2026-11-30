"""Break 6: many drivers on one throwaway DB. OPENROUTER_API_KEY= [SPIKE=1] uv run python scripts/break_it/multichat.py scripts/break_it/break6_rush.txt
 Script lines: '+SECONDS' moves the clock and runs the timer;
'NAME: text' sends a message. Each driver's new chat lines are printed after every step."""
import sys, tempfile
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.conversation import handle_message
from dockpilot.webapp import App
PHONES = {"Kailash": "+91-9000010013", "Arjun": "+91-9000010012", "Manoj": "+91-9000010006",
          "Vikram": "+91-9000010009", "Pradeep": "+91-9000010014", "Nitin": "+91-9000010007"}
path = db.init_work_db(Path(tempfile.mkdtemp()) / "multi.db")
import os
from dataclasses import replace
from dockpilot.settings import SETTINGS
st = replace(SETTINGS, spike_request_count=int(os.environ["SPIKE"])) if os.environ.get("SPIKE") else SETTINGS
app, conn = App(db_path=path, settings=st), db.connect(path)
sess, seen = {}, {}  # seen: lines shown, per thread
def login(name):
    if name not in sess:
        p = PHONES[name]
        sess[name] = verify_code(conn, p, request_code(conn, p, app.clock, app.settings).code, app.clock, app.settings).session.session_id
def flush():
    for name, sid in sess.items():
        th = conn.execute("SELECT thread_id FROM driver_sessions WHERE session_id=?", (sid,)).fetchone()[0]
        rows = conn.execute("SELECT sender_type, message_text, message_ts FROM chat_messages WHERE thread_id=? ORDER BY rowid", (th or "",)).fetchall()
        for r in rows[seen.get(th, 0):]:
            if r[0] != "DRIVER":
                print(f"      [{r[2][11:19]}] → {name}: {r[1]}")
        seen[th] = len(rows)
for line in open(sys.argv[1]).read().splitlines():
    if not line.strip() or line.startswith("#"):
        if line.startswith("#"): print(line)
        continue
    if line.startswith("+"):
        app.clock.advance(seconds=int(line[1:])); app.tick(); print(f"   (clock → {app.clock.now():%H:%M:%S}, timer ran)")
    else:
        name, text = line.split(":", 1); login(name)
        print(f"   [{app.clock.now():%H:%M:%S}] {name}: {text.strip()}")
        rep = handle_message(conn, sess[name], text.strip(), app.clock, app.settings, app.reader); print(f"      (returned ok={rep.ok} state={rep.state}: {rep.text!r})")
    flush()
print("FINAL live bookings / holds on D2 and D4 12:00:")
for r in conn.execute("""SELECT 'booking', a.shipment_id, d.dock_code, substr(sl.slot_start_ts,12,5), a.appointment_status FROM appointments a
     JOIN appointment_slots sl USING(slot_id) JOIN docks d ON d.dock_id=sl.dock_id WHERE a.appointment_id LIKE 'APT-%'
     UNION ALL SELECT 'hold', h.shipment_id, d.dock_code, substr(sl.slot_start_ts,12,5), h.hold_status FROM slot_holds h
     JOIN appointment_slots sl USING(slot_id) JOIN docks d ON d.dock_id=sl.dock_id"""):
    print("  ", tuple(r))
for r in conn.execute("SELECT shipment_id, status, reason FROM slot_requests ORDER BY requested_at, rowid"):
    print("   REQUEST", tuple(r))
for e in conn.execute("SELECT reason_code, shipment_id, summary FROM escalations WHERE created_at > '2026-08-04T09:40'"):
    print("   ESCALATION", tuple(e))
