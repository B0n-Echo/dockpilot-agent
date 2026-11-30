"""dp-27: the break-it bugs, replayed end to end as Kailash (SHP1013) through the web app's timer (docs/11_break_it.md)."""

import io

import pytest

from dockpilot import db
from dockpilot.auth import request_code, verify_code
from dockpilot.bookings import confirm_booking
from dockpilot.holds import HoldResult
from dockpilot.conversation import handle_message, notify_booking_result
from dockpilot.reader import read_message
from dockpilot.webapp import App

KAILASH = "+91-9000010013"


@pytest.fixture
def app(tmp_path):
    """The web app on a fresh working copy, rules reader, coordinator hand-offs printed to a buffer."""
    a = App(db_path=db.init_work_db(tmp_path / "work.db"), reader=read_message)
    a.log = io.StringIO()
    return a


def _chat(app):
    """Log in as Kailash; returns (conn, say) where say(text) sends one message and returns the reply."""
    conn = db.connect(app.db_path)
    sid = verify_code(conn, KAILASH, request_code(conn, KAILASH, app.clock, app.settings).code, app.clock,
                      app.settings).session.session_id
    return conn, lambda text: handle_message(conn, sid, text, app.clock, app.settings, app.reader)


def _agent_lines(conn):
    """Everything DockPilot has said in Kailash's chats, oldest first."""
    return [r[0] for r in conn.execute("SELECT message_text FROM chat_messages WHERE sender_type = 'AGENT' AND thread_id IN "
                                       "(SELECT thread_id FROM chat_threads WHERE shipment_id = 'SHP1013') ORDER BY rowid")]


def _booking(conn):
    """Kailash's newest booking from our chat."""
    return conn.execute("SELECT appointment_id FROM appointments WHERE shipment_id = 'SHP1013' "
                        "AND appointment_id LIKE 'APT-%' ORDER BY booked_at DESC LIMIT 1").fetchone()[0]


def test_break4_driver_is_told_when_the_warehouse_is_silent(app):
    """Kailash replaces APT1013A, the warehouse never answers: after 30 min a case names his request and he is told."""
    conn, say = _chat(app)
    say("Stuck in traffic, reaching 11:15")
    say("1")
    for _ in range(4):
        app.clock.advance(minutes=10)
        app.tick()
    cases = conn.execute("SELECT appointment_id FROM escalations WHERE shipment_id = 'SHP1013' "
                         "AND reason_code = 'WAREHOUSE_TIMEOUT'").fetchall()
    assert [c[0] for c in cases] == [_booking(conn)]
    assert "The warehouse hasn't answered about D2 12:00 yet" in _agent_lines(conn)[-1]


def _confirmed_on_d2(app):
    """Kailash books D2 12:00 and the warehouse confirms; returns conn."""
    conn, say = _chat(app)
    say("Stuck in traffic, reaching 11:15")
    say("1")
    app.clock.advance(minutes=5)
    confirm_booking(conn, _booking(conn), app.clock, ref="WH-0001")
    notify_booking_result(conn, _booking(conn), app.clock, app.settings)
    app.tick()
    return conn


def _dock_event(conn, app, kind):
    """A new dock event on D2, 11:30-14:00, recorded now; then one timer tick."""
    app.clock.advance(minutes=5)
    conn.execute("INSERT INTO dock_status_events VALUES ('DEVT-T', 'DOCK-JAI-D2', ?, '2026-08-04T11:30:00+05:30', "
                 "'2026-08-04T14:00:00+05:30', 'Leveller failed', ?)", (kind, app.clock.now().isoformat()))
    app.clock.advance(minutes=1)
    app.tick()


def test_break5_a_reopened_dock_changes_nothing(app):
    """REOPENED is good news: no message, no new booking, no hand-off."""
    conn = _confirmed_on_d2(app)
    said, booking = len(_agent_lines(conn)), _booking(conn)
    _dock_event(conn, app, "REOPENED")
    assert len(_agent_lines(conn)) == said and _booking(conn) == booking
    assert conn.execute("SELECT COUNT(*) FROM escalations WHERE shipment_id = 'SHP1013'").fetchone()[0] == 0


def test_break5_a_failed_move_always_reaches_a_coordinator(app, monkeypatch):
    """A breakdown where options exist but the move fails: a delivered hand-off exists before 'they'll call you'."""
    conn = _confirmed_on_d2(app)
    monkeypatch.setattr("dockpilot.lifecycle.place_hold", lambda *a, **k: HoldResult(False, None, False, []))
    _dock_event(conn, app, "BREAKDOWN")
    esc = conn.execute("SELECT delivery_status FROM escalations WHERE shipment_id = 'SHP1013'").fetchall()
    assert [e[0] for e in esc] == ["DELIVERED"]
    assert _agent_lines(conn)[-1].endswith("I've passed this to a coordinator; they'll call you.")


def test_break8c_a_driver_suspended_mid_chat_cannot_book(app):
    """Suspended after the offer: the next '1' is refused, the hold is released, nothing is booked."""
    conn, say = _chat(app)
    say("Stuck in traffic, reaching 11:15")
    conn.execute("UPDATE drivers SET driver_status = 'SUSPENDED' WHERE driver_id = 'DRV013'")
    r = say("1")
    assert not r.ok and r.text == "Please log in again."
    assert conn.execute("SELECT COUNT(*) FROM slot_holds WHERE shipment_id = 'SHP1013' AND hold_status = 'ACTIVE'"
                        ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM appointments WHERE appointment_id LIKE 'APT-%'").fetchone()[0] == 0
    assert "isn't active" in request_code(conn, KAILASH, app.clock, app.settings).reason


def test_break8b_an_arrival_time_in_the_past_is_not_trusted(app):
    """Yesterday's arrival time on record and no gate check-in: 'any slots?' gets a time question, nothing is held."""
    conn, say = _chat(app)
    conn.execute("UPDATE shipments SET latest_eta_ts = '2026-08-03T11:00:00+05:30' WHERE shipment_id = 'SHP1013'")
    conn.execute("DELETE FROM eta_updates WHERE shipment_id = 'SHP1013'")
    r = say("Any slots for me?")
    assert r.state == "ETA" and "When do you expect to arrive?" in r.text
    assert conn.execute("SELECT COUNT(*) FROM slot_holds WHERE shipment_id = 'SHP1013'").fetchone()[0] == 0
