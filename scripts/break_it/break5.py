"""Break 5: Kailash confirmed on D2 12:00, then a dock event on D2. OPENROUTER_API_KEY= uv run python scripts/break_it/break5.py BREAKDOWN|REOPENED"""
import sys, tempfile
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.bookings import confirm_booking
from dockpilot.conversation import handle_message, notify_booking_result
from dockpilot.webapp import App
kind = sys.argv[1]
path = db.init_work_db(Path(tempfile.mkdtemp()) / "break5.db")
app, conn = App(db_path=path), db.connect(path)
phone = "+91-9000010013"
s = verify_code(conn, phone, request_code(conn, phone, app.clock, app.settings).code, app.clock, app.settings).session
handle_message(conn, s.session_id, "Stuck in traffic, reaching 11:15", app.clock, app.settings, app.reader)
handle_message(conn, s.session_id, "1", app.clock, app.settings, app.reader)
appt = conn.execute("SELECT appointment_id FROM appointments WHERE shipment_id='SHP1013' AND appointment_id LIKE 'APT-%'").fetchone()[0]
app.clock.advance(minutes=5)
confirm_booking(conn, appt, app.clock, ref="WH-0001"); notify_booking_result(conn, appt, app.clock, app.settings)
app.tick()
seen = len(conn.execute("SELECT 1 FROM chat_messages m JOIN driver_sessions d ON d.thread_id=m.thread_id WHERE d.session_id=?", (s.session_id,)).fetchall())
def state(label):
    print(f"--- {label} · clock {app.clock.now():%H:%M}")
    for r in conn.execute("""SELECT a.appointment_id, a.shipment_id, d.dock_code, substr(sl.slot_start_ts,12,5), a.appointment_status, a.is_current
                             FROM appointments a JOIN appointment_slots sl USING(slot_id) JOIN docks d ON d.dock_id=sl.dock_id
                             WHERE d.dock_code='D2' AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
                                OR a.shipment_id='SHP1013' ORDER BY a.shipment_id, a.booked_at"""):
        print("   BOOKING", tuple(r))
state("before the event")
app.clock.advance(minutes=5)
now = app.clock.now().isoformat()
conn.execute("INSERT INTO dock_status_events VALUES ('DEVT-BREAK5','DOCK-JAI-D2',?, '2026-08-04T11:30:00+05:30','2026-08-04T14:00:00+05:30','Break-it test: leveller failed',?)", (kind, now))
app.clock.advance(minutes=1); app.tick()
state(f"after a {kind} on D2, 11:30–14:00")
th = conn.execute("SELECT thread_id FROM driver_sessions WHERE session_id=?", (s.session_id,)).fetchone()[0]
for r in conn.execute("SELECT sender_type, message_text, message_ts FROM chat_messages WHERE thread_id=? ORDER BY rowid", (th,)).fetchall():
    print(f"   [{r[2][11:16]}] {r[0]}: {r[1]}")
for e in conn.execute("SELECT reason_code, shipment_id, appointment_id, summary FROM escalations ORDER BY created_at"):
    print("   ESCALATION", tuple(e))
print(path)
