"""The conversation agent (dp-14): talks with a logged-in driver; every decision is made by the earlier blocks."""

import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from dockpilot import trace
from dockpilot.allocation import request_slot
from dockpilot.auth import IN_PROGRESS, LIVE, choose_shipment, get_session
from dockpilot.bookings import convert_hold
from dockpilot.clock import to_iso
from dockpilot.escalations import SHORT, create_escalation, deliver, escalate_if_no_options
from dockpilot.feasibility import check_feasibility, latest_eta
from dockpilot.holds import expire_holds, get_hold
from dockpilot.lifecycle import _booked_slots
from dockpilot.llm_reader import read_message_ai
from dockpilot.reader import DELAY, _next_occurrence
from dockpilot.settings import SETTINGS

BOOKING_INTENTS = ("REPORT_DELAY", "ASK_SLOT_OPTIONS", "EARLY_ARRIVAL")
"""Intents that lead to slot options."""

THREAD_INTENTS = BOOKING_INTENTS + ("CHECK_STATUS", "GENERAL_QUESTION")
"""Intents the client's chat_threads table accepts (others are stored as UNKNOWN)."""

SAFETY = re.compile(r"accident|injur|hurt|fire|emergency|unsafe|robbed|police")
"""Words that go straight to a coordinator."""

BARE_TIME = re.compile(r"^\s*(?:around|about|approx\.?|maybe|by|at|reach(?:ing)? (?:by|at)?)?\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*\.?\s*$")
"""A reply that is just a time, like "11:15" or "around 11:15"."""

STATUS = {"SHIPMENT": "WAITING_FOR_DRIVER", "ETA": "WAITING_FOR_DRIVER", "CHOICE": "WAITING_FOR_DRIVER",
          "WAREHOUSE": "WAITING_FOR_WAREHOUSE", "NOTHING": "OPEN"}
"""Thread status for what the agent waits for."""

FIXED = {"OVER_WEIGHT_LIMIT", "WRONG_DOCK_TYPE", "NEEDS_REEFER", "NEEDS_HEAVY_DOCK", "UNLOAD_TOO_LONG", "WRONG_FACILITY"}
"""Slot-check reasons that never change with time: a booking failing one of these could never have worked (dp-21)."""

GENERAL = "I can help with delays, arrival times and dock slots. When do you expect to arrive?"
CLOSE_TEXT = ("I haven't heard back, so I've closed this chat. Your current booking is unchanged. "
              "Message me any time to start again.")


@dataclass(frozen=True)
class Reply:
    """What the agent says, plus what happened: thread, state, options, hold, booking, escalation."""

    ok: bool
    text: str
    thread_id: str | None = None
    state: str | None = None
    options: tuple = ()
    hold_group: str | None = None
    appointment_id: str | None = None
    escalation_id: str | None = None


def _id(prefix):
    """A fresh unique id such as "DPT-3f9a1c2b7d4e"."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _hm(ts):
    """HH:MM of a datetime or ISO text."""
    return (datetime.fromisoformat(ts) if isinstance(ts, str) else ts).strftime("%H:%M")


def _post(conn, thread, sender, ref, text, clock, reading=None, external=None, intent=None, duplicate=False):
    """Save one message in the client's chat_messages table (duplicate=True marks a recognised resend, DA-12)."""
    conn.execute(
        """INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, message_ts,
               external_message_id, is_duplicate, parsed_intent, extracted_eta_ts, requires_human_review)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (mid := _id("DPM"), thread, sender, ref, text, to_iso(clock.now()), external, int(duplicate),
         reading.intent if reading else intent, to_iso(reading.eta) if reading and reading.eta else None,
         int(bool(reading and reading.needs_clarification))))
    return mid


@trace.traced("same message again?", "decision", show_out=lambda r: "yes → send the earlier reply" if r else "no")
def _resend(conn, thread, text, clock):
    """B2 (dp-16, DA-12): the same report (4+ words) again within 2 minutes, already answered and nothing since:
    the earlier reply, or None. Short replies like "1" are not treated as resends."""
    last = conn.execute("SELECT sender_type, message_text, message_ts FROM chat_messages WHERE thread_id = ? "
                        "ORDER BY rowid DESC LIMIT 2", (thread,)).fetchall()
    if (len(text.split()) >= 4 and len(last) == 2 and last[0][0] == "AGENT" and last[1][0] == "DRIVER"
            and last[1][1].strip().lower() == text.strip().lower()
            and clock.now() - datetime.fromisoformat(last[1][2]) <= timedelta(minutes=2)):
        return last[0][1]
    return None


def _state(conn, thread):
    """(what the agent waits for, its note) for a thread."""
    row = conn.execute("SELECT awaiting, note FROM conversation_state WHERE thread_id = ?", (thread,)).fetchone()
    return (row["awaiting"], json.loads(row["note"])) if row else ("NOTHING", {})


def _set_state(conn, thread, awaiting, note, clock):
    """Remember what the agent waits for; every new question restarts the silence timer."""
    now = to_iso(clock.now())
    conn.execute(
        """INSERT INTO conversation_state (thread_id, awaiting, note, times_asked, asked_at, updated_at)
           VALUES (?, ?, ?, 1, ?, ?)
           ON CONFLICT(thread_id) DO UPDATE SET note = excluded.note, asked_at = excluded.asked_at, nudged_at = NULL,
               times_asked = CASE WHEN awaiting = excluded.awaiting THEN times_asked + 1 ELSE 1 END,
               awaiting = excluded.awaiting, updated_at = excluded.updated_at""",
        (thread, awaiting, json.dumps(note), now, now))


def _finish(conn, thread, reply, clock, external=None, status=None):
    """Save the agent's reply and set the thread status."""
    trace.tag(thread)
    _post(conn, thread, "AGENT", "dockpilot", reply.text, clock, external=external, intent=reply.state)
    status = status or ("ESCALATED" if reply.escalation_id else STATUS[reply.state])
    conn.execute("UPDATE chat_threads SET thread_status = ? WHERE thread_id = ?", (status, thread))
    return replace(reply, thread_id=thread)


def _plan(conn, shipment):
    """The shipment's planned arrival."""
    return datetime.fromisoformat(conn.execute(
        "SELECT original_eta_ts FROM shipments WHERE shipment_id = ?", (shipment,)).fetchone()[0])


def _bare_time(text, now):
    """(time, confidence) when the whole message is a time like "around 11:15"; else None."""
    m = BARE_TIME.match(text.lower())
    if not m or not (m.group(2) or m.group(3)) or int(m.group(1)) > 23:
        return None
    sure = "MEDIUM" if re.match(r"\s*(around|about|approx|maybe)", text.lower()) else "HIGH"
    return _next_occurrence(int(m.group(1)), int(m.group(2) or 0), m.group(3), now), sure


def _save_eta(conn, shipment, eta, confidence, reason, text, clock):
    """Record the driver's arrival time in the client's eta_updates table (DRIVER_DECLARED)."""
    # "ETA_DP-" sorts after the client's "ETA0…" ids, so ours wins a same-second tie in latest_eta.
    conn.execute(
        """INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, reported_by_driver_id, declared_eta_ts,
               confidence_code, delay_reason_code, note, created_at)
           SELECT ?, shipment_id, 'DRIVER_DECLARED', driver_id, ?, ?, ?, ?, ? FROM shipments WHERE shipment_id = ?""",
        (_id("ETA_DP"), to_iso(eta), confidence or "MEDIUM", reason, text[:200], to_iso(clock.now()), shipment))


def _why_not(checked):
    """The three most common reasons the checked slots failed, in plain words."""
    counts = {}
    for f in checked:
        for r in f.reasons:
            counts[r.code] = counts.get(r.code, 0) + 1
    return ", ".join(SHORT.get(c, c) for c, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:3]) or "no slots left today"


@trace.traced("offer options", "decision", show_out=lambda r: r.state)
def _offer(conn, shipment, thread, key, clock, settings, intro=""):
    """Find options: hold the best and list up to 3, or escalate and tell the driver why nothing fits (D11)."""
    search, esc = escalate_if_no_options(conn, shipment, clock, settings, thread_id=thread)
    if esc:
        _set_state(conn, thread, "NOTHING", {}, clock)
        eta = latest_eta(conn, shipment, clock)[0]
        return Reply(True, f"{intro}No slot fits an arrival at {eta:%H:%M}: {_why_not(search.checked)}. "
                           "I've passed this to the coordinator; they'll call you.",
                     state="NOTHING", escalation_id=esc.escalation_id)
    own = _own_booking(conn, shipment)
    if own and search.options[0].slot_ids == own[1] and not _booking_problems(conn, own[0], clock):  # dp-19, dp-21
        o, eta = search.options[0], latest_eta(conn, shipment, clock)[0]
        fits = f"{intro}Good news: your booking {o.dock_code} {o.start:%H:%M}–{o.end:%H:%M} still works for {eta:%H:%M}."
        if own[2] != "PENDING_CONFIRMATION":
            _set_state(conn, thread, "NOTHING", {}, clock)
            return Reply(True, f"{fits} It's confirmed.", state="NOTHING")
        _set_state(conn, thread, "WAREHOUSE", {"appointment": own[0], "slot": f"{o.dock_code} {o.start:%H:%M}"}, clock)
        return Reply(True, f"{fits} It's waiting for the warehouse to confirm; I'll tell you as soon as they do.",
                     state="WAREHOUSE", appointment_id=own[0])
    opts = [{"slots": o.slot_ids, "dock": o.dock_code, "start": to_iso(o.start), "end": to_iso(o.end)}
            for o in search.options if not own or o.slot_ids != own[1]]
    return _hold_and_list(conn, shipment, thread, opts, 0, key, clock, settings, intro)


@trace.traced("is the booking record sound?", "decision", show_out=lambda p: " ".join(p) or "yes")
def _booking_problems(conn, appointment_id, clock):
    """dp-21: why a truck's own booking record can't be true (fixed slot rules fail, another truck on the same slot,
    two current bookings), in plain words; [] when it's sound. Reads only."""
    a = conn.execute("SELECT shipment_id FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
    if not a:
        return []
    slots, shipment = _booked_slots(conn, appointment_id), a[0]
    problems = [r.message for r in check_feasibility(conn, shipment, slots, clock).reasons if r.code in FIXED]
    problems += [f"Another truck ({r[0]}, booking {r[1]}) is booked on the same slot." for r in conn.execute(
        f"SELECT DISTINCT shipment_id, appointment_id FROM appointments WHERE slot_id IN ({','.join('?' * len(slots))}) "
        f"AND shipment_id <> ? AND appointment_status IN {LIVE}", (*slots, shipment))]
    if conn.execute(f"SELECT COUNT(*) FROM appointments WHERE shipment_id = ? AND is_current = 1 "
                    f"AND appointment_status IN {LIVE}", (shipment,)).fetchone()[0] > 1:
        problems.append("The truck has two current bookings at once.")
    return problems


def _flag(conn, shipment, thread, summary, clock):
    """dp-21: one CONTRADICTORY_DATA hand-off per truck (an open one is reused); the coordinator decides."""
    esc = create_escalation(conn, "CONTRADICTORY_DATA", shipment, clock, thread_id=thread, summary=summary[:500])
    return esc if esc.delivery_status == "DELIVERED" else deliver(conn, esc, clock)


def _warning(problems):
    """What the driver hears about a booking that can't be true."""
    return (f", but it can't work as booked. {' '.join(problems)} I've asked a coordinator to check it. "
            "Send me your arrival time and I'll find you a slot that fits.")


def _own_booking(conn, shipment):
    """The truck's live booking as (appointment id, its slot ids in time order, status), or None (dp-19)."""
    a = conn.execute(f"SELECT appointment_id, slot_id, appointment_status FROM appointments WHERE shipment_id = ? "
                     f"AND appointment_status IN {LIVE} ORDER BY is_current DESC, booked_at DESC LIMIT 1",
                     (shipment,)).fetchone()
    if not a:
        return None
    slots = {a["slot_id"]} | {r[0] for r in conn.execute("SELECT slot_id FROM slot_holds WHERE appointment_id = ?",
                                                          (a["appointment_id"],))}
    ordered = [r[0] for r in conn.execute(f"SELECT slot_id FROM appointment_slots WHERE slot_id IN "
                                          f"({','.join('?' * len(slots))}) ORDER BY slot_start_ts", tuple(slots))]
    return a["appointment_id"], ordered, a["appointment_status"]


@trace.traced("still waiting for the warehouse", "decision", show_out=lambda r: r.state)
def _waiting(conn, shipment, thread, note, clock):
    """Any message while the warehouse decides: "I'm still checking …" (dp-19); the status if they already answered."""
    a = conn.execute("SELECT appointment_status FROM appointments WHERE appointment_id = ?",
                     (note.get("appointment"),)).fetchone()
    if not a or a[0] != "PENDING_CONFIRMATION":
        _set_state(conn, thread, "NOTHING", {}, clock)
        return _status(conn, shipment, clock, "NOTHING", thread)
    problems = _booking_problems(conn, note.get("appointment"), clock)
    if problems:
        esc = _flag(conn, shipment, thread, f"Pending booking {note.get('appointment')} can't be true: {' '.join(problems)}",
                    clock)
        return Reply(True, f"I'm still waiting for the warehouse about {note.get('slot', 'your slot')}"
                           f"{_warning(problems)}", state="WAREHOUSE", escalation_id=esc.escalation_id)
    on_it = "; a coordinator is on it" if note.get("escalated") else ""
    return Reply(True, f"I'm still checking {note.get('slot', 'your slot')} with the warehouse{on_it}. "
                       "I'll get back to you as soon as they answer.", state="WAREHOUSE")


def _thread_for(conn, appointment_id):
    """The chat a booking came from: via its hold, or a chat waiting on it."""
    row = conn.execute("SELECT thread_id FROM slot_holds WHERE appointment_id = ? AND thread_id IS NOT NULL LIMIT 1",
                       (appointment_id,)).fetchone() or conn.execute(
        "SELECT thread_id FROM conversation_state WHERE json_extract(note, '$.appointment') = ? "
        "ORDER BY updated_at DESC LIMIT 1", (appointment_id,)).fetchone()
    return row and row[0]


def _hold_and_list(conn, shipment, thread, opts, pick, key, clock, settings, intro=""):
    """Ask for option `pick` (or the next free one if it was just taken) through the D7 policy (dp-10), then list the
    others; in a rush the driver waits for the collection window instead."""
    for j in [pick] + [k for k in range(len(opts)) if k != pick]:
        res = request_slot(conn, shipment, opts[j]["slots"], f"{key}:{j}", clock, settings, thread_id=thread)
        if res.status in ("HELD", "WAITING"):
            break
    else:
        _set_state(conn, thread, "NOTHING", {}, clock)
        return Reply(True, f"{intro}Those slots were just taken by other drivers. Please send your arrival time again.",
                     state="NOTHING")
    if res.status == "WAITING":
        o = opts[j]
        _set_state(conn, thread, "CHOICE", {"options": opts, "held": j, "hold": None, "request": res.request_id}, clock)
        return Reply(True, f"{intro}It's busy right now: I'm checking who gets {o['dock']} {_hm(o['start'])} and will "
                           "tell you within a minute.", state="CHOICE", options=tuple(opts))
    extra = " I've also asked a coordinator whether an earlier slot can be freed for you." if res.alert else ""
    return _held_reply(conn, thread, opts, j, res.hold, clock, intro, extra)


def _held_reply(conn, thread, opts, j, hold, clock, intro="", extra=""):
    """Remember the held option and tell the driver: "You can make D2 12:00–13:00 (held …). Reply 1 to book it…"."""
    o = opts[j]
    others = "".join(f", {k + 1} for {p['dock']} {_hm(p['start'])}" for k, p in enumerate(opts) if k != j)
    _set_state(conn, thread, "CHOICE", {"options": opts, "held": j, "hold": hold.group_id}, clock)
    return Reply(True, f"{intro}You can make {o['dock']} {_hm(o['start'])}–{_hm(o['end'])} (held for you until "
                       f"{hold.expires_at:%H:%M}). Reply {j + 1} to book it{others}.{extra}",
                 state="CHOICE", options=tuple(opts), hold_group=hold.group_id)


@trace.traced("ask for the arrival time (R7)", "decision", show_out=lambda r: "asked, nothing held")
def _ask_eta(conn, shipment, thread, r, clock):
    """One clarifying question for a vague arrival (R7, DA-03); no hold yet."""
    now, plan = clock.now(), _plan(conn, shipment)
    guess = max(now, plan + timedelta(minutes=r.delay_minutes)) if r.delay_minutes is not None else None
    example = (guess or now + timedelta(hours=1)) + timedelta(minutes=15)
    example = _hm(example - timedelta(minutes=example.minute % 5))
    ask = f"Thanks. Your plan was {plan:%H:%M}. Will you reach around {guess:%H:%M}? " if guess else \
        "Thanks. When do you expect to arrive? "
    _set_state(conn, thread, "ETA", {"guess": guess and to_iso(guess), "reason": r.delay_reason, "example": example}, clock)
    return Reply(True, f"{ask}Reply with your arrival time, like {example}.", state="ETA")


@trace.traced("booking status", "step")
def _status(conn, shipment, clock, awaiting, thread=None):
    """The current booking and the latest arrival time, never shown as exact (D3); a booking that can't be true is
    reported with the reason and handed to a coordinator (dp-21)."""
    a = conn.execute(
        f"""SELECT a.appointment_id, a.appointment_status, sl.slot_start_ts, d.dock_code FROM appointments a
            JOIN appointment_slots sl ON sl.slot_id = a.slot_id JOIN docks d ON d.dock_id = sl.dock_id
            WHERE a.shipment_id = ? AND a.appointment_status IN {LIVE}
            ORDER BY a.is_current, a.booked_at DESC LIMIT 1""", (shipment,)).fetchone()
    eta, source, _ = latest_eta(conn, shipment, clock)
    words = {"PENDING_CONFIRMATION": "waiting for the warehouse to confirm", "CONFIRMED": "confirmed",
             "IN_PROGRESS": "unloading now"}
    problems = _booking_problems(conn, a["appointment_id"], clock) if a else []
    if problems:
        esc = _flag(conn, shipment, thread, f"Booking {a['appointment_id']} ({a['dock_code']} {_hm(a['slot_start_ts'])}) "
                                            f"can't be true: {' '.join(problems)}", clock)
        return Reply(True, f"Your booking: {a['dock_code']} at {_hm(a['slot_start_ts'])}, "
                           f"{words[a['appointment_status']]}{_warning(problems)}", state=awaiting,
                     escalation_id=esc.escalation_id)
    booking = (f"Your booking: {a['dock_code']} at {_hm(a['slot_start_ts'])}, {words[a['appointment_status']]}. "
               if a else "You have no booking right now. ")
    origin = "from you" if source == "DRIVER_DECLARED" else "from the plan"
    return Reply(True, f"{booking}The arrival time we have for you is about {eta:%H:%M} ({origin}).", state=awaiting)


@trace.traced("act on the message", "decision", show_out=lambda r: r.state)
def _fresh(conn, shipment, thread, text, r, key, clock, settings):
    """A message with nothing pending: act on its intent."""
    now = clock.now()
    eta, conf = r.eta, r.eta_confidence
    if eta is None and (bare := _bare_time(text, now)):
        eta, conf = bare
    if r.intent == "EARLY_ARRIVAL" and eta is None:
        eta, conf = now, "HIGH"
    if r.intent == "CHECK_STATUS":
        _set_state(conn, thread, "NOTHING", {}, clock)
        return _status(conn, shipment, clock, "NOTHING", thread)
    if eta is not None and conf != "LOW":
        _save_eta(conn, shipment, eta, conf, r.delay_reason, text, clock)
        return _offer(conn, shipment, thread, key, clock, settings)
    if r.intent == "ASK_SLOT_OPTIONS" and r.delay_minutes is None:
        stale = latest_eta(conn, shipment, clock)[0] < now and not conn.execute(  # dp-27 (break 8b): never build on a
            "SELECT 1 FROM facility_checkins WHERE shipment_id = ? AND gate_in_ts <= ?",  # past time: ask for a new one
            (shipment, to_iso(now))).fetchone()
        return _ask_eta(conn, shipment, thread, r, clock) if stale else _offer(conn, shipment, thread, key, clock, settings)
    if r.intent in BOOKING_INTENTS or eta is not None:
        return _ask_eta(conn, shipment, thread, r, clock)
    _set_state(conn, thread, "NOTHING", {}, clock)
    return Reply(True, GENERAL, state="NOTHING")


@trace.traced("answer to the time question", "decision", show_out=lambda r: r.state)
def _answer_eta(conn, shipment, thread, text, r, note, key, clock, settings):
    """Answer to "what time?": a time, "yes" to our guess, or still vague -> best guess as LOW (R7)."""
    now = clock.now()
    eta, conf = (r.eta, r.eta_confidence) if r.eta and r.eta_confidence != "LOW" else (_bare_time(text, now) or (None, None))
    guess = datetime.fromisoformat(note["guess"]) if note.get("guess") else None
    if eta is None and r.intent == "CONFIRM" and guess:
        eta, conf = guess, "MEDIUM"
    if eta is None:
        if r.delay_minutes is not None:
            guess = max(now, _plan(conn, shipment) + timedelta(minutes=r.delay_minutes))
        eta, conf = guess or latest_eta(conn, shipment, clock)[0], "LOW"
    _save_eta(conn, shipment, eta, conf, r.delay_reason or note.get("reason"), text, clock)
    return _offer(conn, shipment, thread, key, clock, settings)


@trace.traced("answer to the options", "decision", show_out=lambda r: r.state)
def _answer_choice(conn, shipment, thread, text, r, note, key, clock, settings):
    """Answer to the options: 1/yes books the held slot, 2/3 holds another, no lets the hold run out."""
    opts, held = note["options"], note["held"]
    if note.get("hold") is None:
        _set_state(conn, thread, "CHOICE", note, clock)
        return Reply(True, "Still deciding between the trucks that asked, one moment.", state="CHOICE")
    m = re.fullmatch(r"\s*(?:option\s*)?(\d)\s*\.?\s*", text.lower())
    n = int(m.group(1)) - 1 if m and 1 <= int(m.group(1)) <= len(opts) else (held if r.intent == "CONFIRM" else None)
    if n == held:
        res = convert_hold(conn, note["hold"], clock, settings)
        if not res.ok:
            return _offer(conn, shipment, thread, key, clock, settings, intro=f"{res.reasons[0].message} Here are fresh options. ")
        slot = f"{opts[held]['dock']} {_hm(opts[held]['start'])}"
        _set_state(conn, thread, "WAREHOUSE", {"appointment": res.appointment_id, "slot": slot}, clock)
        return Reply(True, f"Great, I'm confirming {slot} with the warehouse now. "
                           "I'll get back to you as soon as they answer.", state="WAREHOUSE", appointment_id=res.appointment_id)
    if n is not None:
        return _hold_and_list(conn, shipment, thread, opts, n, key, clock, settings)
    if r.intent == "DECLINE":
        _set_state(conn, thread, "NOTHING", {}, clock)
        return Reply(True, f"OK, I won't book it. The hold ends at {get_hold(conn, note['hold']).expires_at:%H:%M}. "
                           "Message me if you change your mind.", state="NOTHING")
    if r.eta or r.intent in BOOKING_INTENTS or _bare_time(text, clock.now()):
        return _fresh(conn, shipment, thread, text, r, key, clock, settings)
    _set_state(conn, thread, "CHOICE", note, clock)
    return Reply(True, f"Please reply with a number from 1 to {len(opts)} to pick a slot, or no.", state="CHOICE")


def _trip_label(t):
    """A trip in a few words, for "which one?"."""
    return {"WAITING": "now at the warehouse", "IN_DOCK": "now at the warehouse", "AT_GATE": "at the gate",
            "IN_TRANSIT": f"on the road, due {_hm(t.planned_eta)}"}.get(t.status, f"due {_hm(t.planned_eta)}")


@trace.traced("which trip?", "decision", show_out=lambda r: r or "not named")
def _match_trip(trips, text, asked):
    """Which trip the message names: shipment id, order number or its last digits, vehicle, "in the yard" (the one
    trip at the warehouse), or first/second."""
    up, flat = text.upper(), re.sub(r"\W", "", text.upper())
    for t in trips:
        if t.shipment_id in up or t.order_reference in up or re.sub(r"\W", "", t.vehicle_reg) in flat:
            return t.shipment_id
    rest = re.sub(r"\d{1,2}[:.]\d{2}", " ", DELAY.sub(" ", text.lower()))
    for n in re.findall(r"\b\d{2,4}\b", rest):
        for t in trips:
            if int(n) in (int(t.order_reference[-3:]), int(t.shipment_id[-4:])):
                return t.shipment_id
    here = [t for t in trips if t.status in ("AT_GATE", "WAITING", "IN_DOCK")]
    if len(here) == 1 and re.search(r"\b(yard|gate|reached|arrived|here|at the warehouse)\b", text.lower()):
        return here[0].shipment_id  # B3 (dp-16): "I'm in the yard" means the trip that is at the warehouse
    if asked:
        words = {"1": 0, "first": 0, "2": 1, "second": 1, "3": 2, "third": 2}
        m = re.search(r"\b(first|second|third)\b", text.lower()) or re.fullmatch(r"\s*([123])\s*", text)
        if m and words[m.group(1)] < len(trips):
            return trips[words[m.group(1)]].shipment_id
    return None


def _pick_shipment(conn, s, thread, text, r, awaiting, note, key, clock, settings, reader):
    """Two trips and none chosen (D2): find it in the message, or ask which one; then handle the parked message."""
    pick = _match_trip(s.trips, text, awaiting == "SHIPMENT")
    moving = [t for t in s.trips if t.status in IN_PROGRESS]
    if len({t.vehicle_reg for t in moving}) > 1:  # dp-21, DA-11: one driver can't drive two trucks at once
        _flag(conn, moving[0].shipment_id, thread, f"{s.driver_id} is on two moving trucks at once: "
              + ", ".join(f"{t.shipment_id} {t.vehicle_reg}" for t in moving) + ".", clock)
    if pick is None:
        names = [f"{t.order_reference} ({_trip_label(t)})" for t in s.trips]
        keep = text if r.intent in BOOKING_INTENTS + ("CHECK_STATUS",) else note.get("parked") or text  # B1: latest
        _set_state(conn, thread, "SHIPMENT", {"parked": keep}, clock)
        return Reply(True, f"You have {len(names)} trips today: {', '.join(names[:-1])} or {names[-1]}. "
                           "Which one is this about?", state="SHIPMENT")
    choose_shipment(conn, s.session_id, pick, clock)
    conn.execute("UPDATE chat_threads SET shipment_id = ? WHERE thread_id = ?", (pick, thread))
    _set_state(conn, thread, "NOTHING", {}, clock)
    parked = note.get("parked") if awaiting == "SHIPMENT" else None
    if parked and not r.eta:
        text, r = parked, _read(reader, parked, clock)
    return _fresh(conn, pick, thread, text, r, key, clock, settings)


@trace.traced("safety words → coordinator", "decision")
def _safety(conn, s, thread, text, clock):
    """Safety words: a SAFETY escalation now."""
    esc = create_escalation(conn, "SAFETY", s.shipment_id or s.trips[0].shipment_id, clock, thread_id=thread,
                            summary=f"Driver reported a safety issue: {text[:200]}")
    if esc.delivery_status != "DELIVERED":
        esc = deliver(conn, esc, clock)
    _set_state(conn, thread, "NOTHING", {}, clock)
    return Reply(True, "I've alerted the coordinator now. If anyone is hurt, call 112 first.", state="NOTHING",
                 escalation_id=esc.escalation_id)


def _open_thread(conn, s):
    """The session's chat thread, unless it was closed."""
    row = s.thread_id and conn.execute(
        "SELECT thread_status FROM chat_threads WHERE thread_id = ?", (s.thread_id,)).fetchone()
    return s.thread_id if row and row["thread_status"] != "CLOSED" else None


def _new_thread(conn, s, r, clock):
    """Open a chat thread in the client's chat_threads table and tie it to the session."""
    thread = _id("DPT")
    conn.execute(
        "INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, thread_intent) "
        "VALUES (?, ?, ?, ?, 'OPEN', ?)",
        (thread, s.driver_id, s.shipment_id, to_iso(clock.now()), r.intent if r.intent in THREAD_INTENTS else "UNKNOWN"))
    conn.execute("UPDATE driver_sessions SET thread_id = ? WHERE session_id = ?", (thread, s.session_id))
    return thread


def _read(reader, text, clock):
    """Read a message (AI or rules) as one traced step; the AI step and any fallback reason are recorded inside."""
    with trace.span("read the message", "step", text) as sp:
        r = reader(text, clock.now())
        sp.out = (f"{r.read_by}: {r.intent}" + (f", ETA {r.eta:%H:%M} {r.eta_confidence}" if r.eta else
                  f", no clock time ({r.eta_confidence or '-'})") + (", ask first" if r.needs_clarification else ""))
        return r


def handle_message(conn, session_id, text, clock, settings=SETTINGS, reader=read_message_ai, message_ref=None):
    """One driver turn: check login, save, read, decide what to ask or do, save the reply. A resent message_ref
    gets the same reply again. With tracing on, the whole turn is recorded (dp-20)."""
    with trace.turn(conn, "driver message", text) as root:
        reply = _handle_message(conn, session_id, text, clock, settings, reader, message_ref)
        if root:
            root.out = f"[{reply.state}] {reply.text}"
        return reply


def _handle_message(conn, session_id, text, clock, settings, reader, message_ref):
    """The body of handle_message."""
    s = get_session(conn, session_id, clock)
    if s is None:
        return Reply(False, "Please log in again.")
    thread = _open_thread(conn, s)
    if thread and (again := _resend(conn, thread, text, clock)):
        _post(conn, thread, "DRIVER", s.driver_id, text, clock, external=message_ref, duplicate=True)
        return Reply(True, again, thread, _state(conn, thread)[0])
    if message_ref and thread:
        old = conn.execute("SELECT message_text FROM chat_messages WHERE thread_id = ? AND external_message_id = ?",
                           (thread, f"re:{message_ref}")).fetchone()
        if old:
            return Reply(True, old["message_text"], thread, _state(conn, thread)[0])
    r = _read(reader, text, clock)
    thread = thread or _new_thread(conn, s, r, clock)
    key = f"{thread}:{_post(conn, thread, 'DRIVER', s.driver_id, text, clock, r, message_ref)}"
    awaiting, note = _state(conn, thread)
    if SAFETY.search(text.lower()):
        reply = _safety(conn, s, thread, text, clock)
    elif s.shipment_id is None or awaiting == "SHIPMENT" or (  # B4 (dp-16): two trips, new topic -> ask again
            len(s.trips) > 1 and awaiting == "NOTHING" and r.intent in BOOKING_INTENTS + ("CHECK_STATUS",)
            and _match_trip(s.trips, text, False) != s.shipment_id):
        reply = _pick_shipment(conn, s, thread, text, r, awaiting, note, key, clock, settings, reader)
    elif awaiting == "ETA":
        reply = _answer_eta(conn, s.shipment_id, thread, text, r, note, key, clock, settings)
    elif awaiting == "CHOICE":
        reply = _answer_choice(conn, s.shipment_id, thread, text, r, note, key, clock, settings)
    elif awaiting == "WAREHOUSE":
        reply = _waiting(conn, s.shipment_id, thread, note, clock)
    else:
        reply = _fresh(conn, s.shipment_id, thread, text, r, key, clock, settings)
    return _finish(conn, thread, reply, clock, external=f"re:{message_ref}" if message_ref else None)


@trace.traced("tell the driver the warehouse's answer", "step", show_out=lambda r: r.text if r.ok else "")
def notify_booking_result(conn, appointment_id, clock, settings=SETTINGS):
    """Tell the driver the warehouse's answer in their chat; after a rejection, show fresh options (R5)."""
    a = conn.execute(
        """SELECT a.*, d.dock_code, sl.slot_start_ts FROM appointments a JOIN appointment_slots sl ON sl.slot_id = a.slot_id
           JOIN docks d ON d.dock_id = sl.dock_id WHERE a.appointment_id = ?""", (appointment_id,)).fetchone()
    thread = a and _thread_for(conn, appointment_id)
    if not thread:
        return Reply(False, "No chat to tell.")
    where = f"{a['dock_code']} at {_hm(a['slot_start_ts'])}"
    if a["appointment_status"] == "CONFIRMED":
        _set_state(conn, thread, "NOTHING", {}, clock)
        ref = f", ref {a['warehouse_confirmation_ref']}" if a["warehouse_confirmation_ref"] else ""
        return _finish(conn, thread, Reply(True, f"Confirmed: {where}{ref}.", state="NOTHING",
                                           appointment_id=appointment_id), clock, status="RESOLVED")
    if a["appointment_status"] == "REJECTED":
        reply = _offer(conn, a["shipment_id"], thread, f"{thread}:{appointment_id}", clock, settings,
                       intro=f"The warehouse couldn't take {where}: {a['cancellation_reason']}. ")
        return _finish(conn, thread, replace(reply, appointment_id=appointment_id), clock)
    return Reply(False, "The warehouse hasn't answered yet.", thread)


@trace.traced("silent drivers (nudge / close)", "timer", show_out=lambda d: ", ".join(x["action"] for x in d))
def check_silent_drivers(conn, clock, settings=SETTINGS, out=None):
    """No reply to the time or options question: nudge once after 5 min, close the chat 5 min later.
    Closing while waiting for the arrival time also opens an ETA_UNRESOLVED escalation. Returns what it did."""
    expire_holds(conn, clock)
    now, done = clock.now(), []
    rows = conn.execute(
        """SELECT cs.*, t.shipment_id FROM conversation_state cs JOIN chat_threads t USING (thread_id)
           WHERE cs.awaiting IN ('ETA', 'CHOICE') AND t.thread_status <> 'CLOSED'""").fetchall()
    for row in rows:
        thread, note, asked = row["thread_id"], json.loads(row["note"]), datetime.fromisoformat(row["asked_at"])
        if row["awaiting"] == "CHOICE" and note.get("hold") is None:
            continue  # still in a collection window (dp-10)
        if row["nudged_at"] is None and now >= asked + timedelta(minutes=settings.nudge_after_minutes):
            if row["awaiting"] == "CHOICE":
                o = note["options"][note["held"]]
                text = (f"Are you still there? {o['dock']} {_hm(o['start'])} is held for you until "
                        f"{get_hold(conn, note['hold']).expires_at:%H:%M}. Reply {note['held'] + 1} to book it.")
            else:
                text = f"Still there? Please reply with your arrival time, like {note['example']}."
            _post(conn, thread, "AGENT", "dockpilot", text, clock, intent="NUDGE")
            conn.execute("UPDATE conversation_state SET nudged_at = ? WHERE thread_id = ?", (to_iso(now), thread))
            done.append({"thread_id": thread, "action": "NUDGED", "escalation_id": None})
        elif row["nudged_at"] and now >= asked + timedelta(
                minutes=settings.nudge_after_minutes + settings.close_after_minutes):
            esc = None
            if row["awaiting"] == "ETA":
                guess = f" Best guess {_hm(note['guess'])}." if note.get("guess") else ""
                esc = create_escalation(conn, "ETA_UNRESOLVED", row["shipment_id"], clock, thread_id=thread,
                                        summary=f"Driver went silent after being asked for an arrival time.{guess}")
                if esc.delivery_status != "DELIVERED":
                    esc = deliver(conn, esc, clock, out)
            _post(conn, thread, "AGENT", "dockpilot", CLOSE_TEXT, clock, intent="CLOSED")
            conn.execute("UPDATE chat_threads SET thread_status = 'CLOSED', closed_at = ? WHERE thread_id = ?",
                         (to_iso(now), thread))
            conn.execute("UPDATE conversation_state SET awaiting = 'NOTHING', updated_at = ? WHERE thread_id = ?",
                         (to_iso(now), thread))
            done.append({"thread_id": thread, "action": "CLOSED", "escalation_id": esc and esc.escalation_id})
    return done


@trace.traced("tell rush-hour drivers who won", "timer", show_out=lambda out: f"{len(out)} driver(s) told" if out else "")
def notify_allocation(conn, decisions, clock, settings=SETTINGS):
    """Tell each driver how a collection window ended (dp-10): the winner gets the held slot, a loser the reason and
    fresh options (R5). Returns the replies posted."""
    out = []
    for d in decisions:
        _, note = _state(conn, d.thread_id) if d.thread_id else (None, {})
        if note.get("request") != d.request_id:
            continue  # no chat, or the driver has moved on
        if d.status in ("WON", "NEAR_TIE"):
            extra = (" Another truck asked at almost the same time, so a coordinator may still change this."
                     if d.status == "NEAR_TIE" else "")
            reply = _held_reply(conn, d.thread_id, note["options"], note["held"], d.hold, clock, extra=extra)
        else:
            reply = _offer(conn, d.shipment_id, d.thread_id, f"{d.thread_id}:{d.request_id}", clock, settings,
                           intro=f"{d.reason} ")
        out.append(_finish(conn, d.thread_id, reply, clock))
    return out


@trace.traced("tell drivers: warehouse too slow", "timer", show_out=lambda out: f"{len(out)} driver(s) told" if out else "")
def notify_warehouse_timeout(conn, escalations, clock):
    """The warehouse didn't answer in time (dp-08 escalated it): tell the waiting driver once (dp-19)."""
    out = []
    for esc in escalations:
        thread = esc.appointment_id and _thread_for(conn, esc.appointment_id)
        awaiting, note = _state(conn, thread) if thread else (None, {})
        if awaiting != "WAREHOUSE" or note.get("appointment") != esc.appointment_id or note.get("escalated"):
            continue
        _set_state(conn, thread, "WAREHOUSE", {**note, "escalated": esc.escalation_id}, clock)
        slot = note.get("slot", "your slot")
        out.append(_finish(conn, thread, Reply(
            True, f"The warehouse hasn't answered about {slot} yet, so I've passed your request to a coordinator with "
                  "all the details. Someone will be in touch soon. Keep heading to the warehouse; your request is "
                  "still in place.", state="WAREHOUSE", escalation_id=esc.escalation_id), clock))
    return out


def _slot_label(conn, appointment_id):
    """A booking as "D3 09:00", with its start time."""
    r = conn.execute("SELECT d.dock_code, sl.slot_start_ts FROM appointments a JOIN appointment_slots sl ON "
                     "sl.slot_id = a.slot_id JOIN docks d ON d.dock_id = sl.dock_id WHERE a.appointment_id = ?",
                     (appointment_id,)).fetchone()
    return f"{r[0]} {_hm(r[1])}", datetime.fromisoformat(r[1])


@trace.traced("tell drivers about drift", "timer", show_out=lambda out: f"{len(out)} driver(s) told" if out else "")
def notify_drift(conn, items, clock, settings=SETTINGS):
    """dp-22: tell a driver who has a chat open about this trip what changed (dock problem, no-show, new arrival
    time) and what happens now; offers options the usual way. No open chat of ours, or a conversation already in
    progress: nothing is sent (the work itself is already done). Returns the replies."""
    out = []
    for d in items:
        row = conn.execute("SELECT thread_id FROM chat_threads WHERE shipment_id = ? AND thread_status <> 'CLOSED' "
                           "AND thread_id LIKE 'DPT-%' ORDER BY opened_at DESC LIMIT 1",  # our chats only, never the client's
                           (d.shipment_id,)).fetchone()
        if not row or _state(conn, row[0])[0] != "NOTHING":
            continue  # no chat of ours, or the driver is mid-conversation (already being helped): don't interrupt
        thread, (old, start) = row[0], _slot_label(conn, d.appointment_id)
        key = f"{thread}:drift:{d.kind}:{d.appointment_id}"
        if d.kind == "DOCK_EVENT" and d.review.new_appointment_id:
            new = _slot_label(conn, d.review.new_appointment_id)[0]
            _set_state(conn, thread, "WAREHOUSE", {"appointment": d.review.new_appointment_id, "slot": new}, clock)
            reply = Reply(True, f"{d.detail}, so your {old} booking can't go ahead. I've asked the warehouse for {new} "
                                "instead; I'll tell you when they confirm.", state="WAREHOUSE",
                          appointment_id=d.review.new_appointment_id)
        elif d.kind == "DOCK_EVENT":
            _set_state(conn, thread, "NOTHING", {}, clock)
            told = d.review.escalation and d.review.escalation.delivery_status == "DELIVERED"  # dp-27: never promise a call no one got
            reply = Reply(True, f"{d.detail}, so your {old} booking can't go ahead, and I couldn't move it to another "
                                + ("slot. I've passed this to a coordinator; they'll call you." if told else
                                   "slot. Please call your dispatcher."), state="NOTHING",
                          escalation_id=d.review.escalation and d.review.escalation.escalation_id)
        elif d.kind == "NO_SHOW":
            reply = _offer(conn, d.shipment_id, thread, key, clock, settings,
                           intro=f"You missed {old} (no check-in within the grace time). ")
        else:
            reply = _offer(conn, d.shipment_id, thread, key, clock, settings,
                           intro=f"Your new arrival time ({d.detail}) doesn't fit your {old} booking. ")
        out.append(_finish(conn, thread, reply, clock))
    return out
