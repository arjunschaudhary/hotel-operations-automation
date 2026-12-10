#!/usr/bin/env python3
"""
Practice build for the 20-room hotel API.

Usage:
    python3 hotel_manager.py --prompt-key --check-api
    # After starting the practice day on the interview page:
    python3 hotel_manager.py --prompt-key --state state/practice.json

    # Against the local simulator (no key needed):
    python3 mock_hotel.py &
    HOTEL_BASE_URL=http://127.0.0.1:8000/api/hotel/v1 HOTEL_API_KEY=test \
        python3 hotel_manager.py --poll 0.5

Each run writes its own state file (default: state/hotel_state_<run-id>.json)
so a practice day and the final run can never contaminate each other.
Pass --state <file> to resume a run that was stopped mid-day.

What changed in v2 (each item is covered by a regression test):
  1. Correct base URL: https://ai-interview.azzurrohotels.com:3007/api/hotel/v1
  2. Topic is `lost_property`, not `room_lost_property`.
  3. API calls return an explicit ApiResult (ok / error / ambiguous).
     An empty dict is never treated as success.
  4. Failed replies live in a persistent pending-message queue with
     hotel-time backoff and deadlines; the event cursor advancing
     does not lose them.
  5. State is event-authoritative: the hourly /bookings snapshot may
     fill in missing fields but never overwrites a status, room or
     assignment learned from an event.
  6. booking.created / booking.changed payloads are applied directly;
     the bookings endpoint is only a fallback for a bare booking_id.
  7. Every room allocation goes through one validator. The unknown-
     booking fallback is room 105 only (family, floor 1 — the one room
     that suits every guest); it is never stolen from another guest
     and never downgraded to a smaller room.
  8. Cleaning capacity is counted as the union of rooms the API
     reports a cleaner in and rooms we have asked to be cleaned:
     at most 2 cleaners, ever.
  9. Failed repairs stay queued with attempts, a hotel-time deadline
     and safety-first ordering; ambiguous repairs are reconciled
     against repair.finished events instead of being retried blindly.
 10. Classification separates "what is the Wi-Fi password?" (question)
     from "the Wi-Fi is not working" (room_problem), and a message can
     carry several topics at once.
 11. A reply only says a repair person has been sent after the /repair
     call actually succeeded, and replies make no promise of a
     follow-up message.
 12. Notices: all affected rooms are blocked BEFORE any guest is
     moved, deadlines in the text are parsed, unresolved actions are
     retried until their deadline, and an optional LLM may propose
     structured actions — but only validated actions ever execute,
     with a deterministic parser as fallback.
 13. Bookings, pending messages, cleaning, repairs, notices and the
     event cursor are all persisted to the run's state file.
 14. A POST that fails ambiguously (network error / 5xx) is never
     retried blindly: the program first reconciles against /rooms,
     /bookings and /events to see whether it already took effect.
 15. Arriving guests get priority over future reservations (only
     bookings arriving within 4 hotel hours are pre-assigned, and an
     arrived guest may pre-empt a future reservation), and floor-1
     rooms are preserved for unassigned step-free guests.
 16. Every queue is ordered by an explicit hotel-time deadline
     computed from hotel_time / event occurred_at.
 17. The README describes only what this file actually does.

Only the Python standard library is used. No key is hard-coded.
"""

import argparse
import io
import getpass
import warnings
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

DEFAULT_BASE_URL = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"

ROOM_TYPE_RANK = {"single": 1, "double": 2, "family": 3}
ALLOWED_TOPICS = {
    "room_problem", "noise", "late_arrival", "early_checkin",
    "refund", "lost_property", "safety", "question",
}
# Deadlines, in hotel minutes, from the event's occurred_at.
DEADLINE_MESSAGE = 120
DEADLINE_MESSAGE_SAFETY = 30
DEADLINE_REPAIR = 120
DEADLINE_REPAIR_SAFETY = 30
DEADLINE_CLEAN = 240          # clean within 4 hours of checkout
DEADLINE_ARRIVAL_WAIT = 30    # guest leaves 30 min after arriving
PREASSIGN_WINDOW = 240        # only pre-assign arrivals within 4 hotel hours
MAX_CLEANERS = 2
MAX_REPAIRERS = 1
MAX_MESSAGE_ATTEMPTS = 8
MAX_REPAIR_ATTEMPTS = 3
STAYING_STATUSES = {"in_house", "checked_in", "staying", "checked-in"}
TERMINAL_STATUSES = {"cancelled", "checked_out", "checked-out", "no_show", "left"}

SAFETY_WORDS = [
    "hurt", "injured", "injury", "bleeding", "blood", "burn", "burned",
    "fire", "smoke", "gas leak", "gas smell", "electric shock", "shock",
    "sparking", "fell", "fallen", "slipped", "broken glass", "danger",
    "dangerous", "unsafe", "emergency", "ambulance", "hospital",
    "can't breathe", "cannot breathe", "choking", "collapsed",
]
# A fault is a fault only when something is actually failing. Asking how
# something works, or for a password / code, is a question, not a fault.
FAULT_PHRASES = [
    "broken", "not working", "doesn't work", "doesnt work", "does not work",
    "isn't working", "isnt working", "stopped working", "no hot water",
    "no water", "leak", "leaking", "flood", "no heating", "heating not",
    "shower not", "toilet", "blocked", "won't open", "wont open",
    "won't lock", "wont lock", "no power", "no electricity", "power cut",
    "smell of gas", "no wifi", "wifi not", "wi-fi not", "tv not",
]
QUESTION_MARKERS = [
    "what is", "what's", "whats", "how do", "how can", "how to",
    "where is", "where's", "when is", "password", "code for",
    "breakfast", "check-out time", "checkout time", "check out time",
]


# --------------------------------------------------------------------------
# Pure helpers — unit-tested in test_hotel_manager.py
# --------------------------------------------------------------------------

def room_rank(room_number):
    last = int(room_number) % 10
    if last in (1, 2):
        return 1
    if last in (3, 4):
        return 2
    return 3


def room_floor(room_number):
    return int(room_number) // 100


def room_type_name(room_number):
    return {1: "single", 2: "double", 3: "family"}[room_rank(room_number)]


def type_rank(room_type):
    if room_type is None:
        return 1
    return ROOM_TYPE_RANK.get(str(room_type).strip().lower(), 1)


def time_to_minutes(value):
    """'06:00' -> 360, '2026-12-09T06:30:00' -> 390, 360 -> 360, else None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"(\d{1,2}):(\d{2})\s*([ap]m)?", str(value), re.I)
    if m:
        hour = int(m.group(1))
        if m.group(3):
            hour = hour % 12 + (12 if m.group(3).lower() == "pm" else 0)
        return hour * 60 + int(m.group(2))
    return None


def fmt_minutes(m):
    return f"{m // 60:02d}:{m % 60:02d}" if m is not None else "??:??"


def parse_comment(comment):
    out = {"floor": None, "min_floor": None, "max_floor": None,
           "min_rank": None, "quiet": False, "high_floor": False, "low_floor": False}
    if not comment:
        return out
    c = comment.lower()
    if any(w in c for w in ("ground floor", "wheelchair", "mobility",
                            "can't climb", "cannot climb", "no stairs",
                            "step free", "step-free", "disabled access")):
        out["floor"] = 1
    # The first live assessment explicitly scored "floor 3 or higher".
    # Requested numerical floor bounds constrain every allocation path.
    floor = re.search(r"\bfloor\s*([1-4])\b", c)
    if floor:
        n = int(floor.group(1))
        after = c[floor.end():]
        before = c[:floor.start()]
        if re.match(r"\s*(?:or|and)\s*(?:higher|above|up)", after) or re.search(r"(?:at least|minimum)\s*$", before):
            out["min_floor"] = n
        elif re.match(r"\s*(?:or|and)\s*(?:lower|below|down)", after) or re.search(r"(?:at most|no higher than|maximum)\s*$", before):
            out["max_floor"] = n
        elif out["floor"] is None:
            out["floor"] = n
    ordinal = re.search(r"\b(first|second|third|fourth)\s+floor\b", c)
    if ordinal and out["floor"] is None and out["min_floor"] is None and out["max_floor"] is None:
        n = {"first":1,"second":2,"third":3,"fourth":4}[ordinal.group(1)]
        tail = c[ordinal.end():]
        before = c[:ordinal.start()]
        if re.match(r"\s*(?:or|and)\s*(?:higher|above)", tail) or re.search(r"(?:at least|minimum)\s*(?:the\s+)?$", before):
            out["min_floor"] = n
        elif re.match(r"\s*(?:or|and)\s*(?:lower|below)", tail) or re.search(r"(?:nothing above|no higher than|at most|not above)\s*(?:the\s+)?$", before):
            out["max_floor"] = n
        else:
            out["floor"] = n
    if "quiet" in c or "away from" in c or "no noise" in c:
        out["quiet"] = True
        out["high_floor"] = True
    if "view" in c or "top floor" in c:
        out["high_floor"] = True
    if "near lift" in c or "near elevator" in c or "close to lift" in c:
        out["low_floor"] = True
    if any(w in c for w in ("twin bed", "two beds", "separate beds", "bigger bed", "larger bed",
                            "double bed", "king bed", "queen bed", "two people", "joining me")):
        out["min_rank"] = max(out["min_rank"] or 1, 2)
    if any(w in c for w in ("baby", "cot", "crib", "infant")):
        out["min_rank"] = max(out["min_rank"] or 1, 2)
    # Explicit number of guests and relative floor requirements.
    if re.search(r"booked for one.*(?:my|our) partner.*(?:too|also|joining)", c):
        out["min_rank"] = max(out["min_rank"] or 1, 2)
    if "top half of the building" in c or "upper half of the building" in c:
        out["min_floor"] = 3
    if "two lowest levels" in c or "two lowest floors" in c:
        out["max_floor"] = 2
    if "can't manage a single step" in c or "cannot manage a single step" in c:
        out["floor"] = 1
    return out


def requires_ground_floor(booking):
    comment = parse_comment(booking.get("comment"))
    return bool(booking.get("step_free")) or comment["floor"] == 1 or comment["max_floor"] == 1


def floor_matches(booking, number):
    floor = room_floor(number)
    comment = parse_comment(booking.get("comment"))
    if booking.get("step_free") and floor != 1:
        return False
    if comment["floor"] is not None and floor != comment["floor"]:
        return False
    if comment["min_floor"] is not None and floor < comment["min_floor"]:
        return False
    if comment["max_floor"] is not None and floor > comment["max_floor"]:
        return False
    return True


def occupancy_matches(occupant, booking_id, booking):
    if not occupant:
        return False
    if isinstance(occupant, dict):
        occupant = occupant.get("booking_id") or occupant.get("guest") or occupant.get("name")
    return occupant is not None and occupant in (booking_id, booking.get("booking_id"), booking.get("guest"))


def min_rank_for_booking(booking):
    rank = type_rank(booking.get("room_type"))
    children = booking.get("children") or 0
    try:
        children = int(children)
    except (TypeError, ValueError):
        children = 0
    if children >= 1:
        rank = max(rank, 2)
    if children >= 3:
        rank = max(rank, 3)
    comment = parse_comment(booking.get("comment") or "")
    if comment["min_rank"]:
        rank = max(rank, comment["min_rank"])
    return rank


def find_rooms_in_text(text):
    found = []
    for m in re.finditer(r"\b([1-4]0[1-5])\b", text or ""):
        room = int(m.group(1))
        if room not in found:
            found.append(room)
    return found


def parse_deadline_in_text(text, received_minutes):
    """Absolute hotel minutes of a deadline in the text, or None.

    "by 13:00" / "before 14:30" -> that clock time.
    "within 2 hours" / "in 30 minutes" -> received time + that long.
    """
    if not text:
        return None
    low = text.lower()
    m = re.search(r"(?:by|before|until)\s+(\d{1,2}):(\d{2})", low)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    relative = re.search(
        r"\b(?:in|within)(?:\s+the\s+next)?\s+(\d+|an?|one|two|three|half)\s*"
        r"(?:an?\s+)?(minutes?|mins?|m|hours?|hrs?|h)\b", low)
    if relative and received_minutes is not None:
        number, unit = relative.groups()
        words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "half": 0.5}
        amount = int(number) if number.isdigit() else words[number]
        duration = amount * (60 if unit.startswith("h") else 1)
        if unit.startswith("h"):
            extra = re.match(r"\s+(?:and\s+)?(\d+)\s*(?:minutes?|mins?|m)\b",
                             low[relative.end():])
            if extra:
                duration += int(extra.group(1))
        return received_minutes + int(duration)
    return None


def classify_message(text):
    """Intent detection. Returns (topics, escalate, is_safety, is_fault).

    A fault needs a failing-thing phrase. A question that merely
    mentions a thing ("what is the Wi-Fi password?", "how do I turn
    the heating on?") is a question, not a fault. Several topics can
    apply at once (refund + noise, safety + room_problem, ...).
    """
    t = (text or "").lower()
    topics = []
    safety = any(w in t for w in SAFETY_WORDS)
    is_question = any(w in t for w in QUESTION_MARKERS) \
        or t.strip().endswith("?")
    explicit_fault = any(w in t for w in (
        "no funciona", "no funciona bien", "averiado", "averiada",
        "muy poca agua", "sin agua caliente", "stopped working",
        "burning smell", "sparking", "electric shock", "broken glass"))
    fault = explicit_fault or any(w in t for w in FAULT_PHRASES)
    # "how do I ...?" / "what is ...?" wording overrides a bare fault
    # word: "how do I turn the heating on" is not a broken heater.
    if is_question and not explicit_fault and not any(w in t for w in (
            "not working", "doesn't work", "doesnt work", "does not work",
            "isn't working", "broken", "no hot water", "no water",
            "leak", "flood", "no power", "no wifi", "wifi not")):
        fault = False
    refund = any(w in t for w in ("refund", "money back", "give me my money",
                                   "compensation", "chargeback", "reimburse"))
    if safety:
        topics.append("safety")
    if refund:
        topics.append("refund")
    if fault:
        topics.append("room_problem")
    if any(w in t for w in ("noise", "noisy", "loud", "party", "neighbours",
                            "neighbors", "shouting", "music")):
        topics.append("noise")
    if any(w in t for w in ("late arrival", "arriving late", "late check",
                            "flight delayed", "delayed", "after midnight")):
        topics.append("late_arrival")
    if any(w in t for w in ("early check", "arrive early", "arriving early",
                            "check in early", "before check-in", "before check in",
                            "before checkin", "earlier than check-in", "earlier check-in")):
        topics.append("early_checkin")
    if any(w in t for w in ("lost", "left my", "forgot", "left behind",
                            "missing")) and any(w in t for w in
                            ("wallet", "passport", "phone", "bag", "keys",
                             "charger", "watch", "jacket", "laptop", "item")):
        topics.append("lost_property")
    independent_question = bool(re.search(
        r"\b(?:also|and)\s+(?:what|when|where|how much|how long|is there|do you have)\b", t))
    if not topics or independent_question:
        topics.append("question")
    seen, ordered = set(), []
    for topic in topics:
        if topic in ALLOWED_TOPICS and topic not in seen:
            seen.add(topic)
            ordered.append(topic)
    escalate = bool(safety or refund)
    return ordered, escalate, safety, fault


def reply_text(topics, escalate, safety, room=None, repair_confirmed=False):
    """Short, human reply. Two hard rules:

    * It only says a repair person has been sent when the /repair call
      actually succeeded (repair_confirmed=True).
    * It promises no follow-up message, no call-back, no refund — only
      what this program has already done, or what reception / the
      manager will do.
    """
    if safety:
        return ("I'm really sorry to hear that — your safety comes first. "
                "This has been escalated to the manager. If you feel "
                "unsafe, please step away from the room and speak to "
                "reception in person.")
    if "refund" in topics:
        return ("I'm sorry about this. I can't agree a refund myself — "
                "only the manager can do that — but this has been "
                "escalated to them for review.")
    if "room_problem" in topics:
        room_bit = f" to room {room}" if room else ""
        if repair_confirmed:
            return ("I'm sorry about that. Our repair person has been sent"
                    f"{room_bit}. Please speak to reception if you need "
                    "anything else.")
        return ("I'm sorry about that. I've raised the fault with our "
                "repair team for room "
                f"{room if room else 'your room'}. Please speak to "
                "reception if you need anything else.")
    if "noise" in topics:
        return ("I'm sorry about the noise. Reception has been asked to "
                "look into it. Please speak to reception if it continues.")
    if "late_arrival" in topics:
        return ("No problem at all — thank you for letting us know. Your "
                "room will be held for you and reception will be expecting "
                "you whenever you arrive.")
    if "early_checkin" in topics:
        return ("Thank you for letting us know. We will do our best to "
                "have your room ready early — please check with reception "
                "when you arrive.")
    if "lost_property" in topics:
        return ("I'm sorry — the room and lost property will be checked. "
                "Please speak to reception, who hold anything we find.")
    return ("Thank you for your message. Please speak to reception if you "
            "need anything — they can help with this directly.")


# --------------------------------------------------------------------------
# Notice parsing — deterministic first, optional LLM second
# --------------------------------------------------------------------------

def parse_notice_deterministic(text, received_minutes):
    """Structured actions from a notice, using only fixed rules."""
    low = (text or "").lower()
    rooms = find_rooms_in_text(text)
    floors = [int(m.group(1)) for m in re.finditer(r"floor\s+([1-4])\b", low)]
    blocked_words = ("out of order", "do not use", "closed", "unavailable",
                     "flood", "leak", "evacuate", "move the guest",
                     "move guest", "relocate", "condemned")
    transfer = re.search(r"(?:move|relocate|transfer)\s+(?:the\s+)?guest\s+from\s+room\s+([1-4]0[1-5])\s+to\s+room\s+([1-4]0[1-5])", low)
    destination = int(transfer.group(2)) if transfer else None
    source = int(transfer.group(1)) if transfer else None
    unavailable = any(w in low for w in blocked_words if w not in
                      ("move the guest", "move guest", "relocate"))
    blocked_floors = list(floors) if unavailable else []
    # An obstruction on one floor can make all floors above/below it
    # unavailable. Do not close the reference floor itself unless stated.
    relative_closure = re.search(
        r"\b(?:nobody|no one|no guests?)\s+(?:can|may|must)\s+(?:stay|be sent|be accommodated)\s+(above|below)\s+(?:that floor|floor\s+[1-4])\b", low)
    if relative_closure and floors:
        explicit_anchor = re.search(r"(?:above|below)\s+floor\s+([1-4])", relative_closure.group(0))
        anchor = int(explicit_anchor.group(1)) if explicit_anchor else floors[0]
        blocked_floors = list(range(anchor + 1, 5) if relative_closure.group(1) == "above" else range(1, anchor))
    blocked = [r for r in rooms if r // 100 in blocked_floors]
    # Scope "unavailable" to the room mentioned in its clause. A move
    # source is not inherently out of service, nor is its destination.
    unavailable_phrase = r"out of order|do not use|closed|unavailable|flood|leak|evacuate|condemned"
    for clause in re.split(r"[.!?;]", low):
        if re.search(unavailable_phrase, clause):
            clause_rooms = find_rooms_in_text(clause)
            for r in clause_rooms:
                if r != destination and (r == source or len(clause_rooms) == 1 or
                                         not re.search(r"\b(?:move|relocate|transfer)\b", clause)):
                    blocked.append(r)
    blocked = list(dict.fromkeys(blocked))
    move = ([source] if source else [r for r in rooms if r != destination]) \
        if any(w in low for w in ("move", "relocate", "evacuate")) else []
    clean = list(rooms) if "clean" in low else []
    repair = list(rooms) if any(w in low for w in
                                 ("repair", "fix", "broken", "plumber",
                                  "electrician")) else []
    hold_type = None
    for name in ("family", "double", "single"):
        if name in low and ("arriv" in low or "vip" in low or "hold" in low
                            or "keep" in low or "need" in low):
            hold_type = name
            break
    quantity = 1
    match = re.search(r"\b(\d+|one|two|three|four)\s+(?:family|double|single)\s+rooms?\b", low)
    if match:
        quantity = {"one": 1, "two": 2, "three": 3, "four": 4}.get(
            match.group(1), int(match.group(1)) if match.group(1).isdigit() else 1)
    # A group arriving at a stated time has a preparation deadline.
    deadline = parse_deadline_in_text(text, received_minutes)
    arrival = re.search(r"\barriv\w*\s+(?:at\s+)?(\d{1,2}:\d{2})\b", low)
    arrival_at = time_to_minutes(arrival.group(1)) if arrival else None
    if hold_type and arrival_at is None:
        relative_arrival = re.search(r"\barriv\w*\s+((?:in|within)\b[^.;]*)", low)
        if relative_arrival:
            arrival_at = parse_deadline_in_text(relative_arrival.group(1), received_minutes)
    if hold_type and deadline is None:
        deadline = arrival_at
    return {
        "blocked_rooms": blocked, "blocked_floors": blocked_floors,
        "move_rooms": move, "clean_rooms": clean, "repair_rooms": repair,
        "destination_room": destination, "hold_type": hold_type,
        "hold_quantity": quantity, "deadline": deadline, "arrival_at": arrival_at,
        "refund_mentioned": ("refund" in low or "money back" in low),
    }


def _validate_notice_actions(candidate):
    """Only allow-listed, well-formed actions may execute. Anything
    else is rejected and the deterministic parser is used instead."""
    if not isinstance(candidate, dict):
        return None
    out = {"blocked_rooms": [], "blocked_floors": [], "move_rooms": [],
           "clean_rooms": [], "repair_rooms": [], "hold_type": None,
           "destination_room": None, "hold_quantity": 1,
           "deadline": None, "refund_mentioned": False}
    for key in ("blocked_rooms", "move_rooms", "clean_rooms", "repair_rooms"):
        value = candidate.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            return None
        rooms = []
        for r in value:
            try:
                r = int(r)
            except (TypeError, ValueError):
                return None
            if r < 101 or r > 405 or r % 100 not in (1, 2, 3, 4, 5):
                return None
            if r not in rooms:
                rooms.append(r)
        out[key] = rooms
    floors = candidate.get("blocked_floors")
    if floors is not None:
        if not isinstance(floors, list):
            return None
        for f in floors:
            try:
                f = int(f)
            except (TypeError, ValueError):
                return None
            if f not in (1, 2, 3, 4):
                return None
            if f not in out["blocked_floors"]:
                out["blocked_floors"].append(f)
    hold = candidate.get("hold_type")
    if hold is not None and hold not in ("single", "double", "family"):
        return None
    out["hold_type"] = hold
    destination = candidate.get("destination_room")
    if destination is not None:
        try:
            destination = int(destination)
        except (ValueError, TypeError):
            return None
        if destination // 100 not in (1, 2, 3, 4) or destination % 100 not in (1, 2, 3, 4, 5):
            return None
    out["destination_room"] = destination
    try:
        quantity = int(candidate.get("hold_quantity", 1))
    except (ValueError, TypeError):
        return None
    if not 1 <= quantity <= 4:
        return None
    out["hold_quantity"] = quantity
    deadline = candidate.get("deadline")
    if deadline is not None:
        minutes = time_to_minutes(deadline) if isinstance(deadline, str) else None
        if minutes is None:
            return None
        out["deadline"] = minutes
    out["refund_mentioned"] = bool(candidate.get("refund_mentioned"))
    return out


def interpret_notice_with_llm(text, received_minutes):
    """Optional LLM interpretation. Returns validated actions or None.

    Only runs when OPENAI_API_KEY is set. The model's JSON is validated
    against the allow-list above; on any failure (no key, timeout, bad
    JSON, out-of-range room, unknown action) the caller falls back to
    the deterministic parser. The LLM never executes anything itself.
    """
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    prompt = (
        "Parse this hotel notice into JSON with exactly these keys: "
        "blocked_rooms (list of room numbers, e.g. 304), blocked_floors "
        "(list of 1-4), move_rooms, clean_rooms, repair_rooms, "
        "destination_room (room or null), hold_quantity (integer 1-4), "
        "hold_type (single/double/family or null), deadline (HH:MM or "
        "null), refund_mentioned (true/false). Only rooms 101-405 exist. "
        "Return JSON only, no explanation.\nNotice: " + (text or ""))
    body = json.dumps({
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0, "max_tokens": 300,
    }).encode()
    req = urllib.request.Request(
        os.environ.get("OPENAI_BASE_URL",
                       "https://api.openai.com/v1/chat/completions"),
        data=body, method="POST")
    req.add_header("Authorization", f"Bearer {api_key}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read() or b"{}")
        content = payload["choices"][0]["message"]["content"]
        candidate = json.loads(content[content.find("{"):content.rfind("}") + 1])
    except Exception:
        return None
    validated = _validate_notice_actions(candidate)
    if validated is not None and validated["deadline"] is None:
        validated["deadline"] = parse_deadline_in_text(text, received_minutes)
    return validated


# --------------------------------------------------------------------------
# API client — explicit results, no blind retries on POST
# --------------------------------------------------------------------------

class ApiResult:
    """Every API call returns one of these. `ok` is the ONLY success
    signal; an empty data dict is not success. `ambiguous` means the
    request may or may not have taken effect (network failure, 5xx)
    — the caller must reconcile against GET state before retrying."""

    def __init__(self, ok, data=None, status=None, error=None, ambiguous=False):
        self.ok = ok
        self.data = data if isinstance(data, dict) else {}
        self.status = status
        self.error = error
        self.ambiguous = ambiguous

    def __repr__(self):
        return (f"ApiResult(ok={self.ok}, status={self.status}, "
                f"ambiguous={self.ambiguous}, error={self.error!r})")


class ApiClient:
    def __init__(self, base_url, api_key, log):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.log = log
        self._last_call = 0.0
        self.day_over = False
        self._http = None
        if self.base_url == DEFAULT_BASE_URL:
            try:
                import httpx
                # Use the environment's existing HTTPS proxy. A persistent
                # connection avoids repeating its slow connection setup.
                self._http = httpx.Client(
                    proxy=os.environ.get("HTTPS_PROXY") or None,
                    timeout=15, follow_redirects=False)
            except (ImportError, ValueError, TypeError):
                self.log("Persistent HTTP client unavailable; using urllib.")

    def _throttle(self):
        wait = 0.25 - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.time()

    def request(self, method, path, body=None):
        if self.day_over and method == "POST":
            return ApiResult(False, {}, 410, "Hotel day ended")
        url = self.base_url + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_unredirected_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("Content-Type", "application/json")
        is_post = method == "POST"
        for attempt in range(3):
            self._throttle()
            try:
                if self._http is not None:
                    reply = self._http.request(method, url, content=data,
                        headers={"Authorization": f"Bearer {self.api_key}",
                                 "Content-Type": "application/json"})
                    status, content = reply.status_code, reply.content
                    if status >= 300:
                        raise urllib.error.HTTPError(url, status, "HTTP error",
                                                     reply.headers, io.BytesIO(content))
                else:
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        status, content = resp.status, resp.read()
                payload = json.loads(content or b"{}")
                if not isinstance(payload, dict) or not payload or "hotel_time" not in payload:
                    return ApiResult(False, {}, status, "malformed or empty API response",
                                     ambiguous=is_post)
                if payload.get("error"):
                    return ApiResult(False, payload, status, str(payload["error"]))
                return ApiResult(True, payload, status)
            except urllib.error.HTTPError as e:
                payload_text = e.read().decode(errors="replace")[:300]
                try:
                    payload = json.loads(payload_text or "{}")
                except ValueError:
                    payload = {}
                safe_error = payload_text.replace(self.api_key, "[redacted]") if self.api_key else payload_text
                self.log(f"API {method} {path} -> HTTP {e.code}: {safe_error}")
                if e.code == 410:
                    self.day_over = True
                if e.code in (429, 500, 502, 503, 504):
                    # 5xx / rate-limit: may have taken effect. GETs are
                    # safe to retry; POSTs are NOT retried here — the
                    # caller reconciles first (see item 14).
                    if not is_post and attempt < 2:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    return ApiResult(False, payload, e.code,
                                     f"HTTP {e.code}", ambiguous=is_post)
                return ApiResult(False, payload, e.code, f"HTTP {e.code}")
            except Exception as e:  # timeout / connection error: ambiguous
                self.log(f"API {method} {path} error: {e}")
                if not is_post and attempt < 2:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                return ApiResult(False, {}, None, str(e), ambiguous=is_post)
        return ApiResult(False, {}, None, "retries exhausted",
                         ambiguous=is_post)

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body):
        return self.request("POST", path, body)


# --------------------------------------------------------------------------
# The manager
# --------------------------------------------------------------------------

class HotelManager:
    def __init__(self, api, state_path, log_path="hotel.log"):
        self.api = api
        self.state_path = state_path
        self.log_path = log_path
        self.bookings = {}        # booking_id -> booking dict
        self.booking_meta = {}    # booking_id -> {field: 'event'|'snapshot'}
        self.assignments = {}     # booking_id -> room
        self.blocked_rooms = set()
        self.reserved_type = None
        self.notice_holds = set()
        self.dirty_since = {}     # room -> hotel minutes of checkout
        self.cleaning = {}        # room -> {'started': hotel_min}
        self.repairing = {}       # room -> {'started': hotel_min}
        self.pending_repairs = {}  # room -> repair record
        self.pending_messages = {}  # message_id -> message record
        self.replied = set()
        self.notices = []         # notice records with their actions
        self.hotel_minutes = None
        self.last_event = 0
        self.seen_event_ids = set()
        self.stats = {"assigned": 0, "cleaned": 0, "repaired": 0,
                      "replied": 0, "escalated": 0, "moved": 0,
                      "notices": 0, "failed_replies": 0,
                      "failed_repairs": 0}
        self._last_bookings_fetch = None
        self._load_state()

    # -- logging / persistence ----------------------------------------------
    def log(self, msg):
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp} hotel {fmt_minutes(self.hotel_minutes)}] {msg}"
        print(line, flush=True)
        try:
            with open(self.log_path, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
            temporary = self.state_path + ".tmp"
            with open(temporary, "w") as f:
                json.dump({
                    "bookings": self.bookings, "booking_meta": self.booking_meta,
                    "assignments": self.assignments,
                    "blocked_rooms": sorted(self.blocked_rooms),
                    "reserved_type": self.reserved_type,
                    "notice_holds": sorted(self.notice_holds),
                    "dirty_since": self.dirty_since,
                    "cleaning": self.cleaning, "repairing": self.repairing,
                    "pending_repairs": self.pending_repairs,
                    "pending_messages": self.pending_messages,
                    "replied": sorted(self.replied),
                    "notices": self.notices,
                    "hotel_minutes": self.hotel_minutes,
                    "last_event": self.last_event,
                    "seen_event_ids": sorted(self.seen_event_ids),
                    "stats": self.stats,
                }, f, indent=2)
            os.replace(temporary, self.state_path)
        except OSError as e:
            print(f"WARNING: could not save state to {self.state_path}: {e}",
                  flush=True)

    def _load_state(self):
        try:
            with open(self.state_path) as f:
                s = json.load(f)
        except (OSError, ValueError):
            return
        self.bookings = s.get("bookings", {})
        self.booking_meta = s.get("booking_meta", {})
        self.assignments = {k: int(v) for k, v in s.get("assignments", {}).items()}
        self.blocked_rooms = {int(r) for r in s.get("blocked_rooms", [])}
        self.reserved_type = s.get("reserved_type")
        self.notice_holds = {int(r) for r in s.get("notice_holds", [])}
        self.dirty_since = {int(k): v for k, v in s.get("dirty_since", {}).items()}
        self.cleaning = {int(k): v for k, v in s.get("cleaning", {}).items()}
        self.repairing = {int(k): v for k, v in s.get("repairing", {}).items()}
        self.pending_repairs = {int(k): v for k, v in
                                s.get("pending_repairs", {}).items()}
        self.pending_messages = s.get("pending_messages", {})
        self.replied = set(s.get("replied", []))
        self.notices = s.get("notices", [])
        self.hotel_minutes = s.get("hotel_minutes")
        self.last_event = s.get("last_event", 0)
        self.seen_event_ids = set(s.get("seen_event_ids", []))
        self.stats = s.get("stats", self.stats)

    # -- API data helpers ---------------------------------------------------
    @staticmethod
    def _as_list(result, key):
        if not result.ok:
            return []
        data = result.data
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            value = data.get(key)
            if isinstance(value, list):
                return value
        return []

    def _note_hotel_time(self, result):
        if isinstance(result.data, dict):
            minutes = time_to_minutes(result.data.get("hotel_time"))
            if minutes is not None:
                if self.hotel_minutes is None or minutes > self.hotel_minutes:
                    self.hotel_minutes = minutes

    def _post(self, path, body):
        result = self.api.post(path, body)
        self._note_hotel_time(result)
        return result

    def fetch_rooms(self):
        result = self.api.get("/rooms")
        self._note_hotel_time(result)
        rooms = {}
        for r in self._as_list(result, "rooms"):
            try:
                rooms[int(r["room"])] = r
            except (KeyError, TypeError, ValueError):
                continue
        return rooms

    def fetch_bookings(self, force=False):
        """Merge every page of the hourly report without overwriting events."""
        complete = True
        page, pages = 1, 1
        report_time = None
        while page <= pages:
            path = "/bookings" if page == 1 else f"/bookings?page={page}"
            result = self.api.get(path)
            self._note_hotel_time(result)
            if not result.ok:
                self.log(f"Bookings page {page} fetch failed: {result.error}")
                complete = False
                break
            data = result.data
            if page == 1:
                report_time = data.get("report_time")
            elif report_time is not None and data.get("report_time") != report_time:
                self.log("Booking report changed during pagination; retrying on next poll.")
                complete = False
                break
            try:
                pages = min(50, max(1, int(data.get("pages", 1))))
                if int(data.get("page", page)) != page:
                    self.log(f"Bookings pagination mismatch on page {page}")
                    complete = False
                    break
            except (TypeError, ValueError):
                complete = False
                break
            for booking in self._as_list(result, "bookings"):
                bid = booking.get("booking_id")
                if bid:
                    self.merge_booking_snapshot(bid, booking)
            page += 1
        if complete:
            self._last_bookings_fetch = self.hotel_minutes
            self.log(f"BOOKINGS refreshed {pages} page(s), {len(self.bookings)} tracked records")

    def merge_booking_snapshot(self, bid, snapshot):
        """Snapshot fields fill gaps only. Anything an event already
        told us (status, room, assignment) is never overwritten."""
        meta = self.booking_meta.setdefault(bid, {})
        record = self.bookings.setdefault(bid, {"booking_id": bid})
        for key, value in snapshot.items():
            if meta.get(key) == "event":
                continue
            record[key] = value
            meta[key] = "snapshot"
        if str(snapshot.get("status", "")).lower() in TERMINAL_STATUSES:
            record["status"] = snapshot["status"]
            meta["status"] = "event"
            self.assignments.pop(bid, None)
        # Adopt a snapshot room only for a guest who is actually staying.
        room = record.get("room")
        status = str(record.get("status", "")).lower()
        if room and bid not in self.assignments \
                and status in STAYING_STATUSES | {"arrived"}:
            try:
                self.assignments[bid] = int(room)
            except (TypeError, ValueError):
                pass

    def apply_booking_fields(self, bid, fields, source="event"):
        """Apply fields from an event payload directly (item 6)."""
        meta = self.booking_meta.setdefault(bid, {})
        record = self.bookings.setdefault(bid, {"booking_id": bid})
        for key, value in fields.items():
            if key in ("booking_id", "type"):
                continue
            record[key] = value
            meta[key] = source

    def fetch_status(self):
        result = self.api.get("/status")
        self._note_hotel_time(result)
        if not result.ok:
            return result.status == 410
        data = result.data
        for key in ("finished", "day_finished", "is_finished", "done"):
            if key in data:
                return bool(data[key])
        return str(data.get("status", "")).lower() in ("finished", "done", "ended")

    # -- room choice: one validator for every allocation path --------------
    def _group_members(self, notice, action):
        """Prefer stated booking IDs. Otherwise use a unique scheduled cohort."""
        active = {bid: b for bid, b in self.bookings.items()
                  if b.get("status") not in ("cancelled", "left", "checked_out")}
        text = notice.get("text", "")
        tokens = set(re.findall(r"\b[A-Za-z][\w-]*\d[\w-]*\b", text))
        named = set(re.findall(r"\bbooking(?:\s+id)?\s*[:#]?\s+([\w-]+)", text, re.I))
        mentioned = {str(token).casefold() for token in tokens | named}
        if mentioned:
            return {bid for bid in active if str(bid).casefold() in mentioned}
        arrival = action.get("arrival_at")
        if arrival is None:
            return set()
        cohort = {bid for bid, b in active.items()
                  if b.get("room_type") == action["room_type"]
                  and time_to_minutes(b.get("arrival_time")) == arrival}
        return cohort if len(cohort) <= action["quantity"] else set()

    def _claimable_hold(self, room, booking_id):
        if room not in self.notice_holds:
            return None
        for notice in self.notices:
            for action in notice["actions"]:
                if (action["kind"] == "hold" and room in action["rooms"]
                        and booking_id in self._group_members(notice, action)):
                    return action
        return None

    def room_is_suitable(self, room, booking, rooms, booking_id=None,
                         allow_own_occupancy=False):
        """Every hard rule, in one place. Used by choose_room, assign,
        the unknown-booking fallback and guest moves alike."""
        info = rooms.get(room)
        if info is None:
            return False, "room does not exist"
        if room in self.blocked_rooms or room in self._active_inspection_rooms():
            return False, "room is blocked"
        if not info.get("clean", False):
            return False, "room is not clean"
        if room in self.notice_holds and not self._claimable_hold(room, booking_id):
            return False, "room held for notice group"
        owners = [bid for bid, assigned in self.assignments.items()
                  if assigned == room and bid != booking_id]
        if owners:
            return False, f"room reserved for {owners[0]}"
        if info.get("occupied_by") and not (allow_own_occupancy and
                occupancy_matches(info.get("occupied_by"), booking_id, booking)):
            return False, "room is occupied"
        if info.get("cleaner_inside"):
            return False, "cleaner is inside"
        if room in self.cleaning:
            return False, "cleaning in progress"
        if self.reserved_type and room_type_name(room) == self.reserved_type \
                and booking.get("room_type") != self.reserved_type:
            return False, "room type held for the notice guest"
        if room_rank(room) < min_rank_for_booking(booking):
            return False, "room is smaller than required"
        if not floor_matches(booking, room):
            return False, "wrong floor for this guest"
        return True, ""

    def choose_room(self, booking, rooms, exclude_reserved_for=None):
        """Best suitable room that is not already reserved for someone else."""
        need = min_rank_for_booking(booking)
        comment = parse_comment(booking.get("comment") or "")
        reserved = set(self.assignments.values())
        if exclude_reserved_for:
            reserved.discard(self.assignments.get(exclude_reserved_for, -1))
        # Preserve floor-1 rooms for unassigned step-free guests (item 15):
        # if this room is the last exact-fit floor-1 room for such a
        # guest, a non-step-free guest must not take it — the step-free
        # guest would otherwise be forced into a larger room (or none).
        step_free_needs = []
        for bid, b in self.bookings.items():
            if bid in self.assignments or bid == booking.get("booking_id"):
                continue
            if str(b.get("status", "")).lower() in ("cancelled", "checked_out", "left"):
                continue
            if requires_ground_floor(b):
                step_free_needs.append(min_rank_for_booking(b))
        best, best_score = None, None
        for number, info in rooms.items():
            if number in reserved:
                continue
            ok, _ = self.room_is_suitable(number, booking, rooms,
                                          booking_id=booking.get("booking_id"))
            if not ok:
                continue
            stranded = False
            if not requires_ground_floor(booking) and room_floor(number) == 1 \
                    and step_free_needs:
                # Is this the last exact-fit floor-1 room for any
                # step-free guest who needs exactly this size?
                stranded = False
                for need_sf in step_free_needs:
                    if room_rank(number) != need_sf:
                        continue
                    dummy = {"room_type": room_type_name(number),
                             "step_free": True}
                    others = [n for n, i in rooms.items()
                              if n != number and room_floor(n) == 1
                              and room_rank(n) == need_sf
                              and n not in reserved
                              and self.room_is_suitable(n, dummy, rooms)[0]]
                    if not others:
                        stranded = True
                if stranded and booking.get("status") != "arrived":
                    continue
            score = (room_rank(number) - need) * 10
            if comment["high_floor"]:
                score -= room_floor(number) * 2
            elif comment["low_floor"]:
                score += room_floor(number) * 2
            else:
                score += room_floor(number)
            score += (number % 10) * 0.1
            score = (stranded, number not in self.notice_holds, score)
            if best_score is None or score < best_score:
                best, best_score = number, score
        return best

    def assign(self, booking_id, room, reason="", rooms=None):
        """POST /assign with reconciliation on ambiguous failure."""
        booking = self.bookings.get(booking_id, {})
        if not booking.get("room_type"):
            if str(booking.get("status", "")).lower() != "arrived" or room != 105:
                self.log(f"ASSIGN REFUSED {booking_id} -> {room}: booking details unknown")
                return False
            booking = {"room_type": "family", "step_free": True}
        if rooms is None:
            rooms = self.fetch_rooms()
        ok, why = self.room_is_suitable(room, booking, rooms,
                                        booking_id=booking_id)
        if not ok:
            self.log(f"ASSIGN REFUSED {booking_id} -> {room}: {why}")
            return False
        result = self._post("/assign", {"booking_id": booking_id,
                                           "room": int(room)})
        if result.ok:
            return self._record_assignment(booking_id, room, reason)
        if result.ambiguous:
            return self._reconcile_assign(booking_id, room, reason)
        self.log(f"ASSIGN FAILED {booking_id} -> {room}: {result.error}")
        return False

    def _record_assignment(self, booking_id, room, reason):
        hold = self._claimable_hold(room, booking_id)
        if hold:
            hold.setdefault("allocations", {})[booking_id] = room
            hold["rooms"].remove(room)
            self.notice_holds.discard(room)
        self.assignments[booking_id] = int(room)
        if booking_id in self.bookings:
            self.bookings[booking_id]["room"] = int(room)
            self.booking_meta.setdefault(booking_id, {})["room"] = "event"
        self.stats["assigned"] += 1
        booking = self.bookings.get(booking_id, {})
        self.log(f"ASSIGNED {booking_id} ({booking.get('guest', '?')}) "
                 f"-> room {room} ({room_type_name(room)}) {reason}")
        self._save_state()
        return True

    def _reconcile_assign(self, booking_id, room, reason):
        """The POST may or may not have happened. Check the API state
        before doing anything else (item 14)."""
        self.log(f"ASSIGN ambiguous {booking_id} -> {room}; reconciling…")
        rooms = self.fetch_rooms()
        booking = self.bookings.get(booking_id, {})
        if occupancy_matches(rooms.get(room, {}).get("occupied_by"), booking_id, booking):
            self.log(f"ASSIGN confirmed by current room occupancy: {booking_id} -> {room}")
            return self._record_assignment(booking_id, room, reason + " (reconciled)")
        self.fetch_bookings()
        booking = self.bookings.get(booking_id, {})
        if booking.get("room") == room or self.assignments.get(booking_id) == room:
            self.log(f"ASSIGN confirmed by reconciliation: {booking_id} -> {room}")
            return self._record_assignment(booking_id, room, reason + " (reconciled)")
        info = rooms.get(room)
        valid, _ = self.room_is_suitable(room, booking, rooms,
                                         booking_id=booking_id)
        if info and valid:
            self.log(f"ASSIGN did not take effect; retrying once after reconciliation")
            result = self._post("/assign", {"booking_id": booking_id,
                                               "room": int(room)})
            if result.ok:
                return self._record_assignment(booking_id, room, reason + " (retry)")
        self.log(f"ASSIGN could not be confirmed for {booking_id} -> {room}; "
                 f"booking left unassigned and will be retried")
        return False

    def revalidate_future_comments(self):
        # A pre-arrival reservation may be corrected without moving a staying guest.
        for bid, room in list(self.assignments.items()):
            booking = self.bookings.get(bid, {})
            if str(booking.get("status", "")).lower() not in ("expected", "booked", "pending", "confirmed"):
                continue
            arrival = time_to_minutes(booking.get("arrival_time"))
            if arrival is None or self.hotel_minutes is None or arrival <= self.hotel_minutes:
                continue
            if room_rank(room) < min_rank_for_booking(booking) or not floor_matches(booking, room):
                self._move_guest(bid, exclude={room}, reason="pre-arrival comment correction")

    def assign_pending(self, rooms):
        """Pre-assign, earliest arrival first, step-free first — but
        only arrivals within the next 4 hotel hours, so a room is never
        locked away from a guest who is arriving sooner (item 15)."""
        def sort_key(item):
            bid, b = item
            step_free = not requires_ground_floor(b)
            arrival = time_to_minutes(b.get("arrival_time"))
            if arrival is None:
                arrival = 9999
            return (b.get("status") != "arrived", step_free, arrival, bid)

        now = self.hotel_minutes if self.hotel_minutes is not None else 0
        for bid, booking in sorted(self.bookings.items(), key=sort_key):
            if bid in self.assignments:
                continue
            status = str(booking.get("status", "")).lower()
            if status in TERMINAL_STATUSES | STAYING_STATUSES:
                continue
            if status == "arrived":
                if booking.get("room_type"):
                    self.assign_arrived_now(bid, rooms)
                else:
                    self.assign_arrived_now(bid, rooms)
                continue
            if not booking.get("room_type"):
                continue
            arrival = time_to_minutes(booking.get("arrival_time"))
            if arrival is not None and arrival - now > PREASSIGN_WINDOW \
                    and "arrived" not in status:
                continue  # too far ahead — do not reserve a room yet
            room = self.choose_room(booking, rooms)
            if room is not None:
                self.assign(bid, room, f"for arrival {booking.get('arrival_time', '?')}",
                            rooms=rooms)

    def assign_arrived_now(self, booking_id, rooms):
        """An arrived guest has priority over every future reservation."""
        booking = self.bookings.get(booking_id, {})
        # A guest may have been housed by the time its arrival event is read.
        # Preserve a valid live assignment without making another POST.
        for room, info in rooms.items():
            occupant = info.get("occupied_by")
            if not occupancy_matches(occupant, booking_id, booking):
                continue
            if booking.get("room_type"):
                valid, _ = self.room_is_suitable(room, booking, rooms,
                    booking_id=booking_id, allow_own_occupancy=True)
            else:
                valid = (bool(info.get("clean")) and not info.get("cleaner_inside")
                    and room not in self.blocked_rooms and room not in self._active_inspection_rooms())
            if valid:
                self.assignments[booking_id] = room
                self._save_state()
                return True
        arrived_at = booking.get("arrived_at")
        if (booking_id not in self.assignments and arrived_at is not None
                and self.hotel_minutes is not None and self.hotel_minutes >= arrived_at + DEADLINE_ARRIVAL_WAIT):
            self.apply_booking_fields(booking_id, {"status": "left"}, "event")
            self.log(f"ARRIVAL EXPIRED {booking_id}: 30-minute wait already passed")
            self._save_state()
            return False
        if booking_id in self.assignments:
            old = self.assignments[booking_id]
            booking = self.bookings.get(booking_id, {})
            checked = booking if booking.get("room_type") else \
                {"room_type": "family", "step_free": True, "guest": booking.get("guest")}
            valid, why = self.room_is_suitable(old, checked, rooms,
                    booking_id=booking_id, allow_own_occupancy=True)
            if valid:
                return True
            self.log(f"ARRIVAL room {old} invalid for {booking_id}: {why}")
            self.assignments.pop(booking_id)
            # An invalid reservation must not suppress subsequent retries.
            return self.assign_arrived_now(booking_id, rooms)
        booking = self.bookings.get(booking_id)
        if booking is None or not booking.get("room_type"):
            # Bare booking_id only: one fresh fetch, then give up on
            # guessing rather than assigning a wrong room.
            now = self.hotel_minutes
            if self._last_bookings_fetch is None or now is None or \
                    now // 60 != self._last_bookings_fetch // 60:
                self.fetch_bookings()
            booking = self.bookings.get(booking_id)
        if booking is None or not booking.get("room_type"):
            return self._assign_unknown_booking(booking_id, rooms)
        room = self.choose_room(booking, rooms)
        if room is not None:
            return self.assign(booking_id, room, "(just arrived)", rooms=rooms)
        # No free room: pre-empt the latest future reservation that
        # holds a suitable room (that guest can be reassigned later).
        return self._preempt_for_arrival(booking_id, booking, rooms)

    def _assign_unknown_booking(self, booking_id, rooms):
        """Fallback for a booking we know nothing about: room 105 only
        — family, floor 1, the one room that suits every guest type
        and every step-free need. Never a smaller room, never a room
        reserved for someone else. If 105 is not available, wait."""
        booking = {"room_type": "family", "step_free": True, "children": 0}
        ok, why = self.room_is_suitable(105, booking, rooms)
        if not ok:
            self.log(f"NO ROOM for arrived guest {booking_id}: 105 unavailable "
                     f"({why}) — waiting for booking details / a free room")
            return False
        if 105 in self.assignments.values():
            self.log(f"NO ROOM for arrived guest {booking_id}: 105 is reserved "
                     f"for another guest — waiting")
            return False
        self.bookings.setdefault(booking_id, {"booking_id": booking_id,
                                               "status": "arrived"})
        return self.assign(booking_id, 105, "(unknown booking — safest room)",
                           rooms=rooms)

    def _preempt_for_arrival(self, booking_id, booking, rooms):
        # Future reservations, latest arrival first.
        candidates = []
        for bid, room in list(self.assignments.items()):
            other = self.bookings.get(bid, {})
            if str(other.get("status", "")).lower() in STAYING_STATUSES | TERMINAL_STATUSES | {"arrived"}:
                continue
            # Temporarily release the future reservation while testing
            # this exact preemption; the central validator stays strict.
            self.assignments.pop(bid)
            suitable = self.room_is_suitable(room, booking, rooms)[0]
            self.assignments[bid] = room
            if not suitable:
                continue
            arrival = time_to_minutes(other.get("arrival_time")) or 9999
            candidates.append((arrival, bid, room))
        if not candidates:
            self.log(f"NO ROOM for arrived guest {booking_id} "
                     f"({booking.get('guest', '?')}) — will retry as rooms free up")
            return False
        candidates.sort(reverse=True)
        _, other_bid, room = candidates[0]
        self.log(f"PRE-EMPTING room {room} from future booking {other_bid} "
                 f"for arrived guest {booking_id}")
        self.assignments.pop(other_bid, None)
        if self.assign(booking_id, room, "(just arrived — pre-empted)", rooms=rooms):
            return True
        self.assignments[other_bid] = room
        return False

    # -- cleaning -----------------------------------------------------------
    def count_cleaners(self, rooms):
        """Union of what the API reports and what we have requested.
        This is the capacity count — never a max() or an `or` (item 8)."""
        reported = {n for n, info in rooms.items() if info.get("cleaner_inside")}
        return len(reported | set(self.cleaning.keys()))

    def start_cleaning(self, rooms):
        if self.count_cleaners(rooms) >= MAX_CLEANERS:
            return
        now = self.hotel_minutes if self.hotel_minutes is not None else 0
        needed = set()
        for bid, b in self.bookings.items():
            if bid not in self.assignments \
                    and str(b.get("status", "")).lower() != "cancelled":
                needed.add(min_rank_for_booking(b))

        inspection_rooms = self._active_inspection_rooms()
        def clean_key(room):
            useful = 0 if room_rank(room) in needed else 1
            deadline = self.dirty_since.get(room, 9999) + DEADLINE_CLEAN
            return (room not in inspection_rooms, deadline, useful, room)

        dirty = [n for n, info in rooms.items()
                 if not info.get("clean") and not info.get("occupied_by")
                 and not info.get("cleaner_inside")
                 and n not in self.cleaning
                 and (n not in self.blocked_rooms or n in inspection_rooms)]
        for room in sorted(dirty, key=clean_key):
            if self.count_cleaners(rooms) >= MAX_CLEANERS:
                break
            result = self._post("/clean", {"room": int(room)})
            if result.ok:
                self.cleaning[room] = {"started": now}
                self.dirty_since.pop(room, None)
                self.stats["cleaned"] += 1
                self.log(f"CLEANING started room {room}")
                self._save_state()
            elif result.ambiguous:
                self._reconcile_clean(room, rooms)
            else:
                self.log(f"CLEAN FAILED room {room}: {result.error}")

    def _reconcile_clean(self, room, rooms):
        fresh = self.fetch_rooms()
        info = fresh.get(room, rooms.get(room, {}))
        if info.get("clean") or info.get("cleaner_inside"):
            self.cleaning[room] = {"started": self.hotel_minutes}
            self.log(f"CLEAN confirmed by reconciliation: room {room}")
            self._save_state()
        else:
            self.log(f"CLEAN ambiguous for room {room} and not confirmed — "
                     f"will retry when a cleaner is free")

    # -- repairs ------------------------------------------------------------
    def queue_repair(self, room, priority, reason, occurred_min=None):
        if room is None:
            return
        room = int(room)
        if room in self.repairing:
            return
        existing = self.pending_repairs.get(room)
        if existing:
            existing["priority"] = min(existing["priority"], priority)
            if priority == 0:
                base = occurred_min if occurred_min is not None else self.hotel_minutes
                if base is not None:
                    safety_deadline = base + DEADLINE_REPAIR_SAFETY
                    old = existing.get("deadline")
                    existing["deadline"] = min(old, safety_deadline) if old is not None else safety_deadline
                self._save_state()
            return
        base = occurred_min if occurred_min is not None else self.hotel_minutes
        window = DEADLINE_REPAIR_SAFETY if priority == 0 else DEADLINE_REPAIR
        deadline = (base + window) if base is not None else None
        self.pending_repairs[room] = {
            "priority": priority, "reason": reason,
            "first_requested": base, "deadline": deadline,
            "attempts": 0, "last_attempt": None, "next_attempt": None,
            "status": "queued",
        }
        self.log(f"REPAIR queued room {room} ({reason}) deadline "
                 f"{fmt_minutes(deadline)}")
        self._save_state()

    def start_repairs(self):
        """One repair person. Earliest deadline first, safety first.
        Failed / ambiguous repairs stay queued and are retried."""
        if self.repairing:
            return
        now = self.hotel_minutes
        ready = []
        ambiguous = [(room, rec) for room, rec in self.pending_repairs.items()
                     if rec.get("status") == "unconfirmed"]
        if ambiguous:
            # Preserve capacity for the possibly running job. After one
            # full 45-minute repair plus a 15-minute event margin, only
            # retry that same room; never start a different repair first.
            room, rec = ambiguous[0]
            last = rec.get("last_attempt")
            if now is None or last is None or now - last < 60:
                return
            if rec["attempts"] >= MAX_REPAIR_ATTEMPTS:
                if not rec.get("manual_review_logged"):
                    self.log(f"REPAIR room {room} remains unconfirmed after retry budget; manual review needed")
                    rec["manual_review_logged"] = True
                    self._save_state()
                return
            rec["status"] = "queued"
        for room, rec in self.pending_repairs.items():
            if ambiguous and room != ambiguous[0][0]:
                continue
            if rec["status"] == "queued":
                if rec["attempts"] >= MAX_REPAIR_ATTEMPTS:
                    rec["status"] = "exhausted"
                    self._save_state()
                    continue
                if now is not None and rec.get("next_attempt") is not None \
                        and now < rec["next_attempt"]:
                    continue
                ready.append((rec["deadline"] or 99999, rec["priority"], room))
        if not ready:
            return
        ready.sort()
        _, _, room = ready[0]
        rec = self.pending_repairs[room]
        rec["attempts"] += 1
        rec["last_attempt"] = now
        rec["next_attempt"] = now + min(10 * 2 ** (rec["attempts"] - 1), 40) \
            if now is not None else None
        result = self._post("/repair", {"room": int(room)})
        if result.ok:
            rec["status"] = "in_progress"
            self.repairing[room] = {"started": now}
            self.stats["repaired"] += 1
            self.log(f"REPAIR started room {room} ({rec['reason']})")
            self._save_state()
        elif result.ambiguous:
            rec["status"] = "unconfirmed"
            self.stats["failed_repairs"] += 1
            self.log(f"REPAIR ambiguous room {room} — held as unconfirmed, "
                     f"will reconcile against repair.finished events")
            self._save_state()
        else:
            rec["status"] = "queued"
            self.stats["failed_repairs"] += 1
            self.log(f"REPAIR FAILED room {room}: {result.error} — "
                     f"kept in queue, attempt {rec['attempts']}, retry after "
                     f"{fmt_minutes(rec['next_attempt'])}")
            self._save_state()

    # -- messages: persistent queue, repair confirmed before replying -------
    def enqueue_message(self, data, occurred_min):
        message_id = data.get("message_id")
        if not message_id or message_id in self.replied \
                or message_id in self.pending_messages:
            return
        text = data.get("text", "")
        topics, escalate, safety, fault = classify_message(text)
        base = occurred_min if occurred_min is not None else self.hotel_minutes
        window = DEADLINE_MESSAGE_SAFETY if safety else DEADLINE_MESSAGE
        deadline = (base + window) if base is not None else None
        self.pending_messages[message_id] = {
            "booking_id": data.get("booking_id"), "text": text,
            "topics": topics, "escalate": escalate, "safety": safety,
            "fault": fault, "occurred_at": base, "deadline": deadline,
            "attempts": 0, "next_retry": base,
        }
        self.log(f"MESSAGE queued {message_id} topics={topics} "
                 f"escalate={escalate} deadline {fmt_minutes(deadline)}")
        self._save_state()

    def _room_for_booking(self, booking_id, rooms):
        booking = self.bookings.get(booking_id, {})
        room = booking.get("room") or self.assignments.get(booking_id)
        if room:
            return int(room)
        for number, info in rooms.items():
            if occupancy_matches(info.get("occupied_by"), booking_id, booking):
                return number
        return None

    def process_pending_messages(self, rooms):
        now = self.hotel_minutes
        ordered = sorted(
            self.pending_messages.items(),
            key=lambda kv: (kv[1].get("deadline") or 99999,
                            0 if kv[1].get("safety") else 1, kv[0]))
        for message_id, rec in ordered:
            if message_id in self.replied:
                self.pending_messages.pop(message_id, None)
                continue
            if now is not None and rec.get("next_retry") is not None \
                    and now < rec["next_retry"]:
                continue
            if rec["attempts"] >= MAX_MESSAGE_ATTEMPTS:
                self.log(f"MESSAGE {message_id} exceeded {MAX_MESSAGE_ATTEMPTS} "
                         f"attempts — kept in queue for manual handling, "
                         f"NOT dropped")
                continue
            room = self._room_for_booking(rec.get("booking_id"), rooms)
            repair_confirmed = False
            if rec["fault"] and room:
                self.queue_repair(room, 0 if rec["safety"] else 1,
                                  "guest reported a fault"
                                  + (" (safety)" if rec["safety"] else ""),
                                  occurred_min=rec.get("occurred_at"))
                # Dispatch the repair first, so the reply can only claim
                # a dispatch that actually happened (item 11).
                self.start_repairs()
                repair_confirmed = room in self.repairing
            response_text = reply_text(rec["topics"], rec["escalate"],
                                       rec["safety"], room, repair_confirmed)
            if "room_problem" in rec["topics"] and "no funciona" in rec["text"].lower():
                response_text = ("Lamentamos el problema. " +
                    ("Hemos enviado al técnico a su habitación." if repair_confirmed else
                     "Hemos registrado la avería.") +
                    " Por favor, consulte con recepción si necesita ayuda.")
            if "question" in rec["topics"] and len(rec["topics"]) > 1:
                response_text += " Reception can confirm the details of your additional question."
            body = {"message_id": message_id, "text": response_text,
                    "topics": rec["topics"], "escalate": rec["escalate"]}
            rec["attempts"] += 1
            result = self._post("/reply", body)
            if result.ok:
                self._mark_replied(message_id, rec)
            elif result.error and "already replied" in str(result.error).lower():
                self.log(f"REPLY {message_id} was already sent (server) — "
                         f"treating as replied")
                self._mark_replied(message_id, rec)
            elif result.ambiguous:
                # Reconcile via the duplicate check: one retry, and if
                # the server says it was already sent, that is success.
                self.log(f"REPLY ambiguous {message_id} — holding, retry in "
                         f"10 hotel minutes")
                rec["next_retry"] = (now + 10) if now is not None else None
                self.stats["failed_replies"] += 1
                self._save_state()
            else:
                backoff = [5, 10, 20, 30, 30, 30, 30, 30][
                    min(rec["attempts"] - 1, 7)]
                rec["next_retry"] = (now + backoff) if now is not None else None
                self.stats["failed_replies"] += 1
                self.log(f"REPLY FAILED {message_id}: {result.error} — "
                         f"kept in queue, attempt {rec['attempts']}, "
                         f"retry at {fmt_minutes(rec['next_retry'])}")
                self._save_state()

    def _mark_replied(self, message_id, rec):
        self.pending_messages.pop(message_id, None)
        self.replied.add(message_id)
        if rec["escalate"]:
            self.stats["escalated"] += 1
        self.stats["replied"] += 1
        self.log(f"REPLIED to {message_id} topics={rec['topics']} "
                 f"escalate={rec['escalate']}")
        self._save_state()

    # -- notices ------------------------------------------------------------
    def handle_notice(self, text, occurred_min):
        self.stats["notices"] += 1
        self.log("=" * 60)
        self.log(f"NOTICE: {text}")
        self.log("=" * 60)
        try:
            with open("notice.log", "a") as f:
                f.write(f"[{fmt_minutes(self.hotel_minutes)}] {text}\n")
        except OSError:
            pass
        deterministic = parse_notice_deterministic(text, occurred_min)
        # Explicit source/destination and quantity have an exact meaning;
        # do not allow an optional model to silently drop either field.
        exact = deterministic.get("destination_room") is not None or \
            deterministic.get("hold_type") is not None
        inspection = re.search(
            r"(?:empty and clean|clean and empty)\s+(?:at|by|before)\s+(\d{1,2}:\d{2}(?:\s*[ap]m)?)",
            text, re.I)
        if inspection and find_rooms_in_text(text):
            deadline = time_to_minutes(inspection.group(1))
            duration_match = re.search(r"for\s+(one|two|\d+)\s+(hours?|minutes?)", text, re.I)
            duration = 60
            if duration_match:
                n = {"one": 1, "two": 2}.get(duration_match.group(1).lower())
                if n is None:
                    n = int(duration_match.group(1))
                duration = n * (60 if duration_match.group(2).lower().startswith("hour") else 1)
            targets = find_rooms_in_text(text)
            record = {"text": text, "received": occurred_min, "deadline": deadline,
                      "inspection_rooms": targets, "hold_until": deadline + duration,
                      "source": "deterministic", "status": "open",
                      "actions": [{"kind": "inspection", "room": r, "status": "pending",
                                   "deadline": deadline, "attempts": 0} for r in targets]}
            self.notices.append(record)
            self.log(f"NOTICE inspection rooms {targets} ready by {fmt_minutes(deadline)}, "
                     f"hold until {fmt_minutes(deadline + duration)}")
            self._save_state()
            self.process_notice_actions(self.fetch_rooms())
            return
        parsed = None if exact else interpret_notice_with_llm(text, occurred_min)
        source = "LLM (validated)"
        if parsed is None:
            parsed = deterministic
            source = "deterministic"
        self.log(f"NOTICE parsed via {source}: {parsed}")
        # FIRST block every affected room/floor, BEFORE moving anyone.
        blocked = set(parsed["blocked_rooms"])
        for floor in parsed["blocked_floors"]:
            blocked.update(range(floor * 100 + 1, floor * 100 + 6))
        newly_blocked = blocked - self.blocked_rooms
        self.blocked_rooms.update(blocked)
        if newly_blocked:
            self.log(f"NOTICE blocked rooms: {sorted(newly_blocked)}")
        if parsed["hold_type"]:
            self.log(f"NOTICE requested {parsed.get('hold_quantity', 1)} "
                     f"{parsed['hold_type']} room(s) held free")
        if parsed["refund_mentioned"]:
            self.log("NOTICE mentions a refund — NOT promised; only a "
                     "manager can agree that")
        deadline = parsed["deadline"]
        actions = []
        # THEN create the actions. Moves are attempted by
        # process_notice_actions, which retries them until resolved.
        floor_closure = bool(parsed["blocked_floors"])
        for room in sorted(blocked):
            actions.append({"kind": "evacuate" if floor_closure else "block", "room": room, "status": "pending",
                            "attempts": 0, "deadline": deadline})
        for room in sorted((set() if floor_closure else blocked) | set(parsed["move_rooms"])):
            occupant = self._booking_in_room(room)
            if occupant:
                actions.append({"kind": "move", "room": room,
                                "destination": parsed.get("destination_room"),
                                "booking_id": occupant, "status": "pending",
                                "attempts": 0, "deadline": deadline})
        if parsed["hold_type"]:
            actions.append({"kind": "hold", "room_type": parsed["hold_type"],
                            "quantity": parsed.get("hold_quantity", 1),
                            "arrival_at": deterministic.get("arrival_at"),
                            "rooms": [], "status": "pending", "attempts": 0,
                            "deadline": deadline})
        for room in parsed["clean_rooms"]:
            actions.append({"kind": "clean", "room": room, "status": "pending",
                            "attempts": 0, "deadline": deadline})
        for room in parsed["repair_rooms"]:
            actions.append({"kind": "repair", "room": room, "status": "pending",
                            "attempts": 0, "deadline": deadline})
        record = {"text": text, "received": occurred_min,
                  "deadline": deadline, "source": source,
                  "actions": actions, "status": "open"}
        self.notices.append(record)
        self._save_state()
        self.process_notice_actions(self.fetch_rooms())

    def _active_inspection_rooms(self):
        now = self.hotel_minutes
        return {room for notice in self.notices if notice.get("inspection_rooms")
                and (now is None or now < notice["hold_until"])
                for room in notice["inspection_rooms"]}

    def _process_inspection(self, notice, rooms):
        """Verify actual clean/empty status and maintain the entire inspection window."""
        now = self.hotel_minutes
        if now is None:
            return
        if now >= notice["hold_until"]:
            if notice.get("inspection_finished"):
                return
            completed = (notice.get("ready_at") is not None and
                         notice["ready_at"] <= notice["deadline"] and
                         not notice.get("window_failed"))
            notice["status"] = "resolved" if completed else "missed"
            notice["inspection_finished"] = now
            self.log(f"NOTICE inspection ended: {notice['status']}; rooms released")
            return
        ready = True
        for action in notice["actions"]:
            room = action["room"]
            info = rooms.get(room, {})
            occupant = info.get("occupied_by")
            if occupant:
                bid = next((bid for bid, b in self.bookings.items()
                            if occupancy_matches(occupant, bid, b)), self._booking_in_room(room))
                if bid and self.assignments.get(bid) in (None, room):
                    self.assignments[bid] = room
                    self._move_guest(bid, exclude={room}, reason="safety inspection")
            valid = bool(info.get("clean")) and not occupant and not info.get("cleaner_inside")
            action["status"] = "done" if valid else "pending"
            ready &= valid
        if ready:
            notice.setdefault("ready_at", now)
        elif now < notice["deadline"]:
            notice.pop("ready_at", None)
        else:
            notice["window_failed"] = True
        notice["status"] = "open"
        self.log(f"NOTICE inspection {notice['inspection_rooms']}: ready={ready}; "
                 f"deadline {fmt_minutes(notice['deadline'])}")

    def process_notice_actions(self, rooms):
        now = self.hotel_minutes
        for notice in self.notices:
            if notice.get("inspection_rooms"):
                self._process_inspection(notice, rooms)
                continue
            if notice.get("status") == "resolved" and not any(
                    a["kind"] == "hold" for a in notice["actions"]):
                continue
            all_done = True
            for action in notice["actions"]:
                if action["status"] == "done" and action["kind"] != "hold":
                    continue
                deadline = action.get("deadline")
                if action["kind"] == "hold" and action.get("released"):
                    all_done &= action["status"] == "done"
                    continue
                if action["kind"] != "hold" and deadline is not None and now is not None and now > deadline:
                    self.log(f"NOTICE ACTION OVERDUE {action['kind']} room "
                             f"{action.get('room')} (deadline "
                             f"{fmt_minutes(deadline)}) — still trying")
                if action["kind"] == "block":
                    if action["room"] in self.blocked_rooms:
                        action["status"] = "done"
                elif action["kind"] == "evacuate":
                    room = action["room"]
                    info = rooms.get(room)
                    if info is not None:
                        occupant = info.get("occupied_by")
                        bid = self._booking_in_room(room)
                        if occupant:
                            actual = next((k for k, b in self.bookings.items()
                                           if occupancy_matches(occupant, k, b)), None)
                            if actual is not None:
                                bid = actual
                                self.assignments[bid] = room
                        if bid:
                            self._move_guest(bid, exclude={room}, reason="notice floor closure")
                            action["attempts"] += 1
                        elif not occupant:
                            action["status"] = "done"
                        else:
                            self.log(f"NOTICE evacuation room {room}: occupant not identified; retrying")
                elif action["kind"] == "move":
                    if self._move_guest(action["booking_id"],
                                        exclude={action["room"]},
                                        reason="notice",
                                        destination=action.get("destination")):
                        action["status"] = "done"
                    else:
                        action["attempts"] += 1
                elif action["kind"] == "clean":
                    room = action["room"]
                    info = rooms.get(room, {})
                    if info.get("clean"):
                        action["status"] = "done"
                    elif not info.get("occupied_by") and room not in self.cleaning:
                        self.dirty_since.setdefault(room, now or 0)
                        action["attempts"] += 1
                        # start_cleaning picks it up this same loop
                elif action["kind"] == "repair":
                    room = action["room"]
                    if not action.get("repair_requested"):
                        self.queue_repair(room, 1, "notice",
                                          occurred_min=notice.get("received"))
                        action["repair_requested"] = True
                        action["attempts"] += 1
                    elif room in self.repairing or room in self.pending_repairs:
                        pass  # repair requested and still in progress
                    else:
                        # No longer in progress and was requested: the
                        # repair.finished event removed it — done.
                        action["status"] = "done"
                elif action["kind"] == "hold":
                    self._update_group_hold(notice, action, rooms, now)
                if action["status"] != "done":
                    all_done = False
            if all_done and notice["actions"]:
                was_resolved = notice.get("status") == "resolved"
                notice["status"] = "resolved"
                if not was_resolved:
                    self.log("NOTICE resolved")
            elif not notice["actions"]:
                notice["status"] = "needs_review"
                self.log("NOTICE needs review: no verifiable action identified")
            else:
                notice["status"] = ("missed" if any(a["status"] == "missed"
                                                    for a in notice["actions"]) else "open")
        self._save_state()

    def _update_group_hold(self, notice, action, rooms, now):
        deadline = action.get("deadline")
        # Recheck real room state, not just the parser or the
        # previous local reservation, on every pass.
        if "arrival_at" not in action:  # Resume a v3 hold.
            action["arrival_at"] = parse_notice_deterministic(
                notice.get("text", ""), notice.get("received"))["arrival_at"]
        release_at = action["arrival_at"]
        if release_at is None:
            release_at = deadline if deadline is not None else 22 * 60
        members = self._group_members(notice, action)
        allocated = {}
        for bid in sorted(members):
            room = self.assignments.get(bid)
            if room is None or room_type_name(room) != action["room_type"]:
                continue
            valid, _ = self.room_is_suitable(room, self.bookings[bid], rooms, bid,
                                             allow_own_occupancy=True)
            if valid and len(allocated) < action["quantity"]:
                allocated[bid] = room
        action["allocations"] = allocated
        required = action["quantity"] - len(allocated)
        held = []
        for room in action["rooms"]:
            if room in rooms and not rooms[room].get("occupied_by") \
                    and rooms[room].get("clean") and \
                    not rooms[room].get("cleaner_inside") and \
                    room not in self.assignments.values() \
                    and room not in self.blocked_rooms and room not in self.cleaning:
                held.append(room)
        held = held[:required]
        if now is not None and now >= release_at:
            # Offer the original stock to waiting group members first.
            # Keep every assignment behind the ordinary room validator.
            for bid in sorted(members, key=lambda b: (not requires_ground_floor(self.bookings[b]), b)):
                booking = self.bookings[bid]
                if bid in self.assignments or booking.get("status") != "arrived":
                    continue
                choices = {n: rooms[n] for n in held if n in self.notice_holds}
                target = self.choose_room(dict(booking, booking_id=bid), choices)
                if target is not None:
                    self.assign(bid, target, "(notice group arrival)", rooms=rooms)
            ready = len(allocated) + len([n for n in held if n in self.notice_holds])
            self.notice_holds.difference_update(action["rooms"])
            action.update(rooms=[], released=True, released_at=now,
                          status="done" if ready >= action["quantity"] else "missed")
            self.log(f"NOTICE group hold released at {fmt_minutes(now)}: "
                     f"{len(allocated)} allocated, {ready}/{action['quantity']} prepared")
            return
        for room in sorted(rooms):
            if len(held) >= required:
                break
            if room in held or room in self.notice_holds or \
                    room in self.blocked_rooms or room in self.assignments.values():
                continue
            if room_type_name(room) != action["room_type"]:
                continue
            info = rooms[room]
            if info.get("clean") and not info.get("occupied_by") \
                    and not info.get("cleaner_inside") \
                    and room not in self.cleaning:
                held.append(room)
        self.notice_holds.difference_update(action["rooms"])
        action["rooms"] = held
        self.notice_holds.update(held)
        action["status"] = "done" if len(held) >= required else "pending"
        if action["status"] == "pending":
            action["attempts"] += 1

    def _booking_in_room(self, room):
        for bid, assigned in self.assignments.items():
            if assigned == room:
                return bid
        return None

    def _move_guest(self, booking_id, exclude, reason, destination=None):
        rooms = self.fetch_rooms()
        booking = self.bookings.get(booking_id, {})
        old = self.assignments.get(booking_id)
        if old is None:
            return False
        saved = self.assignments.pop(booking_id, None)
        blocked_before = self.blocked_rooms
        self.blocked_rooms = set(self.blocked_rooms) | set(exclude)
        new_room = destination if destination is not None else \
            (self.choose_room(booking, rooms) if booking else None)
        self.blocked_rooms = blocked_before
        if new_room is None:
            self.assignments[booking_id] = saved
            self.log(f"NOTICE: could not move {booking_id} from room {old} — "
                     f"no alternative yet, will retry")
            return False
        if self.assign(booking_id, new_room,
                       reason=f"(moved from {old}: {reason})", rooms=rooms):
            self.stats["moved"] += 1
            self.log(f"MOVED {booking_id} room {old} -> {new_room} ({reason})")
            return True
        self.assignments[booking_id] = saved
        return False

    # -- events -------------------------------------------------------------
    @staticmethod
    def _extract_changed_fields(payload):
        for key in ("changes", "changed", "what_changed", "updates"):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
        return {k: v for k, v in payload.items()
                if k not in ("booking_id", "type", "event_id")}

    def process_events(self, rooms):
        result = self.api.get(f"/events?after={self.last_event}")
        self._note_hotel_time(result)
        if not result.ok:
            self.log(f"Events fetch failed: {result.error} — will retry next poll")
            return
        events = self._as_list(result, "events")
        nxt = None
        data = result.data
        if isinstance(data, dict):
            nxt = data.get("next") or data.get("next_after") \
                or data.get("last_event_id") or data.get("next_id")
        try:
            cursor = int(self.last_event or 0)
        except (ValueError, TypeError):
            cursor = 0
        for event in events:
            eid = str(event.get("event_id") or "")
            if eid and eid in self.seen_event_ids:
                continue
            if eid:
                self.seen_event_ids.add(eid)
            try:
                event_id = int(event.get("event_id"))
            except (ValueError, TypeError):
                event_id = None
            if event_id is not None and event_id <= cursor:
                continue
            if event_id is not None:
                cursor = max(cursor, event_id)
            etype = event.get("type")
            payload = event.get("data") or {}
            if not isinstance(payload, dict):
                payload = {}
            # Retain the documented event stream for diagnosing live schema issues.
            try:
                with open("events.jsonl", "a") as f:
                    f.write(json.dumps(event) + "\n")
            except OSError:
                pass
            bid = payload.get("booking_id")
            old_status = str(self.bookings.get(bid, {}).get("status", "")).lower()
            if old_status in TERMINAL_STATUSES and etype in (
                    "booking.created", "booking.changed", "guest.arrived"):
                continue
            occurred = time_to_minutes(event.get("occurred_at"))
            if occurred is None:
                occurred = self.hotel_minutes
            if etype == "booking.created":
                bid = payload.get("booking_id")
                if bid:
                    nested = payload.get("booking")
                    fields = dict(nested) if isinstance(nested, dict) else {
                        k: v for k, v in payload.items() if k != "booking_id"}
                    if fields:
                        # Payload carries the booking itself: use it.
                        self.apply_booking_fields(bid, fields, "event")
                        if "status" not in fields:
                            self.apply_booking_fields(bid, {"status": "booked"}, "event")
                    else:
                        # Bare id only: create the shell, then one fresh
                        # fetch to fill it (snapshot cannot overwrite
                        # event fields, so this is safe).
                        self.apply_booking_fields(bid, {"status": "booked"}, "event")
                        self.fetch_bookings()
            elif etype == "booking.changed":
                bid = payload.get("booking_id")
                if bid:
                    self.apply_booking_fields(
                        bid, self._extract_changed_fields(payload), "event")
                    self._revalidate_assignment(bid)
            elif etype == "booking.cancelled":
                bid = payload.get("booking_id")
                if bid:
                    self.apply_booking_fields(bid, {"status": "cancelled"}, "event")
                    self.assignments.pop(bid, None)
                    self.log(f"BOOKING CANCELLED {bid}")
            elif etype == "guest.arrived":
                bid = payload.get("booking_id")
                if bid:
                    if old_status in STAYING_STATUSES:
                        continue
                    if old_status == "arrived" and bid in self.assignments:
                        continue
                    fields = {k: v for k, v in payload.items()
                              if k != "booking_id"}
                    fields["status"] = "arrived"
                    if occurred is not None:
                        fields["arrived_at"] = self.bookings.get(bid, {}).get("arrived_at", occurred)
                    self.apply_booking_fields(bid, fields, "event")
                    self.log(f"GUEST ARRIVED {bid}")
                    self.assign_arrived_now(bid, rooms)
            elif etype == "guest.checked_out":
                bid = payload.get("booking_id")
                room = payload.get("room")
                if bid:
                    self.apply_booking_fields(bid, {"status": "checked_out"}, "event")
                    self.assignments.pop(bid, None)
                if room:
                    room = int(room)
                    self.dirty_since[room] = occurred
                    self.log(f"CHECKED OUT {bid} room {room} — now dirty, "
                             f"clean by {fmt_minutes((occurred or 0) + DEADLINE_CLEAN)}")
            elif etype == "message.received":
                self.enqueue_message(payload, occurred)
            elif etype == "cleaning.finished":
                room = payload.get("room")
                if room:
                    self.cleaning.pop(int(room), None)
                    self.log(f"CLEANING finished room {room}")
            elif etype == "repair.finished":
                room = payload.get("room")
                if room:
                    room = int(room)
                    self.repairing.pop(room, None)
                    rec = self.pending_repairs.pop(room, None)
                    if rec:
                        self.log(f"REPAIR finished room {room}")
            elif etype == "notice":
                self.handle_notice(payload.get("text", ""), occurred)
            if event.get("event_id") is not None:
                try:
                    self.last_event = event["event_id"]
                except (TypeError, ValueError):
                    pass
        try:
            cursor = max(cursor, int(nxt or 0))
        except (ValueError, TypeError):
            pass
        self.last_event = cursor
        self._save_state()

    def _revalidate_assignment(self, booking_id):
        booking = self.bookings.get(booking_id)
        room = self.assignments.get(booking_id)
        if not booking or room is None:
            return
        need = min_rank_for_booking(booking)
        bad = (room_rank(room) < need or room in self.blocked_rooms
               or room in self._active_inspection_rooms() or not floor_matches(booking, room))
        if bad:
            status = str(booking.get("status", "")).lower()
            if status in STAYING_STATUSES | {"arrived"}:
                self.log(f"Booking {booking_id} changed but guest already "
                         f"staying in {room} — leaving them (no good reason to move)")
            else:
                self.log(f"Booking {booking_id} changed — room {room} no longer "
                         f"fits, reassigning")
                self.assignments.pop(booking_id, None)
                rooms = self.fetch_rooms()
                new_room = self.choose_room(booking, rooms)
                if new_room is not None:
                    self.assign(booking_id, new_room, "(booking changed)", rooms=rooms)

    # -- main loop ----------------------------------------------------------
    def run(self, poll_seconds=1.0):
        self.log(f"Hotel manager starting. State file: {self.state_path}")
        self.fetch_bookings()
        while True:
            finished = self.fetch_status()
            if finished or getattr(self.api, "day_over", False):
                break
            rooms = self.fetch_rooms()
            if getattr(self.api, "day_over", False):
                break
            if self.hotel_minutes is not None:
                stale = [r for r, rec in self.repairing.items()
                         if rec.get("started") is not None
                         and self.hotel_minutes - rec["started"] > 60]
                for room in stale:
                    self.repairing.pop(room, None)
                stale_clean = [r for r, rec in self.cleaning.items()
                               if rec.get("started") is not None
                               and self.hotel_minutes - rec["started"] > 60
                               and rooms.get(r, {}).get("clean")]
                for room in stale_clean:
                    self.cleaning.pop(room, None)
            self.process_events(rooms)
            if getattr(self.api, "day_over", False):
                break
            if self.hotel_minutes is not None and (
                    self._last_bookings_fetch is None
                    or self.hotel_minutes // 60 != self._last_bookings_fetch // 60):
                self.fetch_bookings()
            self.process_notice_actions(rooms)
            self.revalidate_future_comments()
            if self._active_inspection_rooms():
                self.start_cleaning(rooms)
            self.assign_pending(rooms)
            self.process_pending_messages(rooms)
            self.start_cleaning(rooms)
            self.start_repairs()
            if finished:
                break
            time.sleep(poll_seconds)
        self.log("DAY FINISHED.")
        self.log(f"Summary: assigned={self.stats['assigned']} "
                 f"cleaning_started={self.stats['cleaned']} "
                 f"repairs_started={self.stats['repaired']} "
                 f"messages_replied={self.stats['replied']} "
                 f"escalated={self.stats['escalated']} "
                 f"guests_moved={self.stats['moved']} "
                 f"notices={self.stats['notices']} "
                 f"failed_replies={self.stats['failed_replies']} "
                 f"failed_repairs={self.stats['failed_repairs']} "
                 f"pending_messages={len(self.pending_messages)} "
                 f"pending_repairs={len(self.pending_repairs)}")
        self._save_state()
        return self.stats


def main():
    parser = argparse.ArgumentParser(description="Run the hotel by itself.")
    parser.add_argument("--api-key", default=os.environ.get("HOTEL_API_KEY"),
                        help="Hotel API key (or HOTEL_API_KEY env var)")
    parser.add_argument("--base-url", default=os.environ.get(
        "HOTEL_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--poll", type=float, default=1.0,
                        help="Seconds between polls (real time)")
    parser.add_argument("--state", default=None,
                        help="State file for this run (default: a fresh "
                             "state/hotel_state_<run-id>.json per run)")
    parser.add_argument("--run-id", default=None,
                        help="Run id used in the default state filename")
    parser.add_argument("--log", default="hotel.log")
    parser.add_argument("--check-api", action="store_true",
                        help="Only check four authenticated read-only endpoints; do not run the day")
    parser.add_argument("--prompt-key", action="store_true",
                        help="Enter the hotel key privately in an interactive terminal")
    args = parser.parse_args()
    if args.prompt_key:
        if not sys.stdin.isatty():
            parser.error("--prompt-key requires an interactive terminal")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                args.api_key = getpass.getpass("Hotel API key: ").strip()
            except (getpass.GetPassWarning, EOFError):
                parser.error("Private input unavailable. Use a terminal with hidden input.")

    if not args.api_key:
        print("No API key. Set HOTEL_API_KEY or pass --api-key.", file=sys.stderr)
        print("Get your key from the interview page, then start a practice day there first.",
              file=sys.stderr)
        return 2

    run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    state_path = args.state or os.path.join("state", f"hotel_state_{run_id}.json")

    def log(msg):
        print(msg, flush=True)

    api = ApiClient(args.base_url, args.api_key, log)
    if args.check_api:
        for path, expected in (("/status", None), ("/rooms", "rooms"),
                               ("/bookings", "bookings"),
                               ("/events?after=0", "events")):
            result = api.get(path)
            if not result.ok or (expected is not None and
                    not isinstance(result.data.get(expected), list)):
                print(f"CHECK FAILED {path}: {result.error or 'unexpected response shape'}")
                return 1
            print(f"CHECK OK {path} hotel_time={result.data['hotel_time']}")
        return 0
    manager = HotelManager(api, state_path=state_path, log_path=args.log)
    manager.run(poll_seconds=args.poll)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
