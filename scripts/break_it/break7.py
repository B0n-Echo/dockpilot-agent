"""Break 7: the same message twice, cases A-G. OPENROUTER_API_KEY= uv run python scripts/break_it/break7.py"""
import tempfile
from pathlib import Path
from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.conversation import handle_message
from dockpilot.webapp import App
def case(title, steps):
    print(f"\n##### {title}")
    path = db.init_work_db(Path(tempfile.mkdtemp()) / "b7.db")
    app, conn = App(db_path=path), db.connect(path)
    p = "+91-9000010013"
    sid = verify_code(conn, p, request_code(conn, p, app.clock, app.settings).code, app.clock, app.settings).session.session_id
    for st in steps:
        if isinstance(st, int):
            app.clock.advance(seconds=st); app.tick(); print(f"   (+{st}s → {app.clock.now():%H:%M:%S})"); continue
        text, ref = st
        r = handle_message(conn, sid, text, app.clock, app.settings, app.reader, message_ref=ref)
        print(f"   Kailash [{ref}]: {text}\n      → {r.text}")
    holds = conn.execute("SELECT hold_status, COUNT(*) FROM slot_holds WHERE shipment_id='SHP1013' GROUP BY 1").fetchall()
    bk = conn.execute("SELECT COUNT(*) FROM appointments WHERE shipment_id='SHP1013' AND appointment_id LIKE 'APT-%'").fetchone()[0]
    dup = conn.execute("SELECT COUNT(*) FROM chat_messages WHERE sender_type='DRIVER' AND is_duplicate=1").fetchone()[0]
    print(f"   RESULT holds={dict(map(tuple, holds))} new bookings={bk} messages marked duplicate={dup}")
M = "Stuck in traffic, reaching 11:15"
case("A. Phone retries the same message (same ref)", [(M, "r1"), (M, "r1")])
case("B. Driver types the same report twice, 30 s apart", [(M, "r1"), 30, (M, "r2")])
case("C. Double-tap on 1", [(M, "r1"), ("1", "r2"), ("1", "r3")])
case("D. Phone retries the '1' (same ref) after the warehouse step began", [(M, "r1"), ("1", "r2"), 60, ("1", "r2")])
case("E. Server answered but the page showed an error; driver resends 3 min later", [(M, "r1"), 180, (M, "r2")])
case("F. Same report again after 3 min, with a different time", [(M, "r1"), 180, ("Stuck in traffic, reaching 11:40", "r2")])
case("G. Driver resends every 9 minutes for an hour, never books", [(M, "g0")] + sum([[540, (M, f"g{i}")] for i in range(1, 7)], []))
