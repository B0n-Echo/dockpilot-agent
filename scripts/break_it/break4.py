"""Break 4: Kailash books, the warehouse never answers, "+10 min" x4. OPENROUTER_API_KEY= uv run python scripts/break_it/break4.py"""
import tempfile
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.conversation import handle_message
from dockpilot.webapp import App
path = db.init_work_db(Path(tempfile.mkdtemp()) / "break4.db")
app = App(db_path=path)
conn = db.connect(path)
phone = "+91-9000010013"
s = verify_code(conn, phone, request_code(conn, phone, app.clock, app.settings).code, app.clock, app.settings).session
seen = 0
def show(label):
    global seen
    s2 = conn.execute("SELECT thread_id FROM driver_sessions WHERE session_id=?", (s.session_id,)).fetchone()[0]
    rows = conn.execute("SELECT sender_type, message_text, message_ts FROM chat_messages WHERE thread_id=? ORDER BY rowid", (s2,)).fetchall()
    print(f"--- {label} · clock {app.clock.now():%H:%M}")
    for r in rows[seen:]:
        print(f"   [{r[2][11:16]}] {r[0]}: {r[1]}")
    seen = len(rows)
    for e in conn.execute("SELECT escalation_id, reason_code, shipment_id, appointment_id, delivery_status, status FROM escalations ORDER BY created_at"):
        print(f"   ESCALATION {tuple(e)}")
    for a in conn.execute("SELECT appointment_id, shipment_id, slot_id, appointment_status, booked_at FROM appointments WHERE appointment_status='PENDING_CONFIRMATION' ORDER BY booked_at"):
        print(f"   PENDING {tuple(a)}")
handle_message(conn, s.session_id, "Stuck in traffic, reaching 11:15", app.clock, app.settings, app.reader)
handle_message(conn, s.session_id, "1", app.clock, app.settings, app.reader)
show("after booking")
for i in range(4):
    app.clock.advance(minutes=10); app.tick(); show(f"+10 min x{i+1}")
print("LOG:", app.log.getvalue()[-600:])
print(path)
