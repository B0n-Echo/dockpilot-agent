"""Break 8: the client's bad data and planted changes, cases A-G. OPENROUTER_API_KEY= uv run python scripts/break_it/break8.py"""
import tempfile
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.conversation import handle_message
from dockpilot.webapp import App
def case(title, phone, plant, msgs):
    print(f"\n##### {title}")
    path = db.init_work_db(Path(tempfile.mkdtemp()) / "b8.db")
    app, conn = App(db_path=path), db.connect(path)
    if plant:
        conn.executescript(plant); print(f"   PLANTED: {plant.strip()}")
    r0 = request_code(conn, phone, app.clock, app.settings)
    if not r0.ok:
        print(f"   LOGIN REFUSED: {r0.reason}"); return
    sid = verify_code(conn, phone, r0.code, app.clock, app.settings).session.session_id
    for m in msgs:
        if title.startswith("G") and m != msgs[0]: pass
        if m == "SUSPEND":
            conn.execute("UPDATE drivers SET driver_status='SUSPENDED' WHERE driver_id='DRV013'"); print("   (dispatcher suspends DRV013)"); continue
        r = handle_message(conn, sid, m, app.clock, app.settings, app.reader)
        print(f"   driver: {m}\n      → {r.text}")
    for e in conn.execute("SELECT reason_code, shipment_id, summary FROM escalations"):
        print("   ESCALATION", tuple(e))
    n = conn.execute("SELECT COUNT(*) FROM appointments WHERE appointment_id LIKE 'APT-%'").fetchone()[0]
    print(f"   client records changed? new bookings={n}")
case("A. Client's impossible booking: Pradeep, APT1014A (21 t on a 20 t dock)", "+91-9000010014", None,
     ["What is my booking?"])
case("B. Client's on-the-road truck with no booking: Arjun, SHP1012 (DA-10)", "+91-9000010012", None,
     ["Is my booking ok?"])
case("C. Planted: Kailash's load becomes 40 t (heavier than every dock)", "+91-9000010013",
     "UPDATE shipments SET load_weight_kg = 40000 WHERE shipment_id='SHP1013';",
     ["Stuck in traffic, reaching 11:15"])
case("D. Planted: Kailash's arrival time on record is yesterday", "+91-9000010013",
     "UPDATE shipments SET latest_eta_ts='2026-08-03T11:00:00+05:30' WHERE shipment_id='SHP1013'; DELETE FROM eta_updates WHERE shipment_id='SHP1013';",
     ["Any slots for me?"])
case("E. Planted: Kailash's truck is a reefer job but no reefer dock exists any more", "+91-9000010013",
     "UPDATE shipments SET required_dock_type='REEFER' WHERE shipment_id='SHP1013'; UPDATE docks SET dock_status='INACTIVE' WHERE dock_type='REEFER';",
     ["Stuck in traffic, reaching 11:15"])
case("F. Planted: Kailash's driver record suspended (mid-day)", "+91-9000010013",
     "UPDATE drivers SET driver_status='SUSPENDED' WHERE driver_id='DRV013';", ["hi"])
case("A2. Pradeep asks in other words", "+91-9000010014", None, ["Booking status?", "Is my slot confirmed?"])
case("G. Suspended mid-chat (suspended after the first message)", "+91-9000010013", None, ["Stuck in traffic, reaching 11:15", "SUSPEND", "1"])
