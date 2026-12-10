#!/usr/bin/env python3
"""Local simulator for the hotel API — for testing hotel_manager.py
without spending a practice day or needing a real key.

Run:  python3 mock_hotel.py            # serves http://127.0.0.1:8000
Then:  HOTEL_BASE_URL=http://127.0.0.1:8000/api/hotel/v1 HOTEL_API_KEY=test \
           python3 hotel_manager.py --poll 0.5

Hotel time advances MOCK_SPEED hotel-minutes per real second (default 10,
so a full 06:00-22:00 day takes ~96 real seconds). Cleaning takes 30 hotel
minutes, repair 45, an unassigned guest leaves after 30.

Scripted day:
  06:00  3 bookings created (step_free single, family, quiet double)
  07:00  step_free guest arrives
  08:00  family guest arrives, then reports a broken shower
  10:00  step_free guest checks out (room dirty)
  11:00  NOTICE: water leak in room 105 — move the guest
  12:00  quiet double guest arrives, asks about a refund
  13:00  family guest checks out
The manager should end the day with all guests housed, rooms cleaned,
the shower repaired, every message answered, the refund escalated
(without promising it), and the guest in 105 moved.

Scenarios (env vars):
  MOCK_SCENARIO=wifi   — the two messages become "What is the Wi-Fi
                         password?" (a question, no repair) and "The
                         Wi-Fi is not working in my room" (a fault).
  MOCK_FLAKY=1         — the first /reply and the first /repair each
                         return HTTP 500, so the manager must retry
                         from its persistent queues instead of losing
                         the message / repair.
"""
import json
import copy
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPEED = float(os.environ.get("MOCK_SPEED", "10"))  # hotel min per real second
PORT = int(os.environ.get("MOCK_PORT", "8000"))
SCENARIO = os.environ.get("MOCK_SCENARIO", "default")
FLAKY = os.environ.get("MOCK_FLAKY") == "1"

START = 6 * 60   # 06:00
END = 22 * 60    # 22:00


def fmt(minutes):
    return f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"


class State:
    def __init__(self):
        self.now = START
        self.lock = threading.Lock()
        self.events = []
        self.next_id = 1
        self.rooms = {}
        for floor in (1, 2, 3, 4):
            for last in (1, 2, 3, 4, 5):
                n = floor * 100 + last
                self.rooms[n] = {"room": n, "floor": floor, "clean": True,
                                 "type": ("single" if last <= 2 else
                                          "double" if last <= 4 else "family"),
                                 "occupied_by": None, "cleaner_inside": False}
        self.bookings = {
            "B1": {"booking_id": "B1", "guest": "Asha", "room_type": "single",
                   "children": 0, "step_free": True, "nights": 1,
                   "status": "booked", "room": None,
                   "comment": "Wheelchair user, ground floor please",
                   "arrival_time": "07:00"},
            "B2": {"booking_id": "B2", "guest": "Ben", "room_type": "family",
                   "children": 2, "step_free": False, "nights": 2,
                   "status": "booked", "room": None, "comment": "",
                   "arrival_time": "08:00"},
            "B3": {"booking_id": "B3", "guest": "Cara", "room_type": "double",
                   "children": 0, "step_free": False, "nights": 1,
                   "status": "booked", "room": None,
                   "comment": "Quiet room please", "arrival_time": "12:00"},
        }
        self.replied = set()
        self.timers = []  # (hotel_minute, kind, room)
        self.scripted = set()
        self.waiting_since = {}  # booking_id -> hotel minute arrived unassigned
        self.flaky_failed = set()  # endpoints that already failed once
        self.snapshot_hour = START // 60
        self.snapshot = copy.deepcopy(list(self.bookings.values()))
        self.violations = []
        self.operations = {"assign": [], "clean": [], "repair": [], "reply": []}
        self.messages = {}
        self.safety_messages = set()
        self.checkout_times = {}
        self.repair_requests = {}
        self.notice_time = None
        self.repair_busy = set()

    def suitable(self, bid, room):
        booking = self.bookings[bid]
        info = self.rooms.get(room)
        if not info:
            return False
        rank = {"single": 1, "double": 2, "family": 3}
        needed = rank[booking["room_type"]]
        children = booking.get("children") or 0
        needed = max(needed, 3 if children >= 3 else 2 if children else 1)
        return (rank[{1: "single", 2: "single", 3: "double", 4: "double",
                      5: "family"}[room % 100]] >= needed
                and (not booking.get("step_free") or room // 100 == 1)
                and info["clean"] and not info["cleaner_inside"]
                and not info["occupied_by"] and not any(
                    other != bid and b.get("room") == room and
                    b.get("status") not in ("cancelled", "checked_out", "left")
                    for other, b in self.bookings.items()))

    def report(self):
        return {"hotel_time": fmt(self.now), "finished": self.now >= END,
                "bookings": copy.deepcopy(self.bookings),
                "rooms": copy.deepcopy(self.rooms),
                "replied": sorted(self.replied),
                "operations": copy.deepcopy(self.operations),
                "violations": list(self.violations),
                "repair_busy": sorted(self.repair_busy),
                "waiting": list(self.waiting_since)}

    def emit(self, etype, data):
        if etype == "message.received":
            self.messages[data["message_id"]] = self.now
            if any(word in data["text"].lower() for word in
                   ("hurt", "fire", "smoke", "unsafe", "danger", "gas leak")):
                self.safety_messages.add(data["message_id"])
            if "not working" in data["text"].lower():
                room = self.room_of(data["booking_id"])
                if room:
                    self.repair_requests[room] = self.now
        if etype == "notice":
            self.notice_time = self.now
        self.events.append({"event_id": self.next_id, "type": etype,
                            "occurred_at": fmt(self.now), "data": data})
        self.next_id += 1
        print(f"[{fmt(self.now)}] EVENT {etype} {data}", flush=True)

    def room_of(self, booking_id):
        b = self.bookings.get(booking_id)
        return b.get("room") if b else None

    def tick(self):
        """Advance scripted events / timers. Called with lock held."""
        now = self.now

        def once(key, minute, fn):
            if minute <= now and key not in self.scripted:
                self.scripted.add(key)
                fn()

        once("created", START, lambda: [
            self.emit("booking.created", {"booking_id": b})
            for b in self.bookings])
        once("arrive_B1", 7 * 60, lambda: self.arrive("B1"))
        once("arrive_B2", 8 * 60, lambda: self.arrive("B2"))
        once("msg_B2", 8 * 60 + 10, lambda: self.emit("message.received", {
            "message_id": "M1", "booking_id": "B2",
            "text": "What is the Wi-Fi password?" if SCENARIO == "wifi"
            else "The shower is not working and there's no hot water"}))
        once("checkout_B1", 10 * 60, lambda: self.checkout("B1"))
        once("notice", 11 * 60, lambda: self.emit("notice", {
            "text": "Water leak in room 105 — the room is out of order. "
                    "Move the guest to another room before 13:00."}))
        once("arrive_B3", 12 * 60, lambda: self.arrive("B3"))
        once("msg_B3", 12 * 60 + 10, lambda: self.emit("message.received", {
            "message_id": "M2", "booking_id": "B3",
            "text": "The Wi-Fi is not working in my room" if SCENARIO == "wifi"
            else "I want a refund, the room is too noisy"}))
        once("checkout_B2", 13 * 60, lambda: self.checkout("B2"))

        # Guests who waited 30 hotel minutes without a room leave.
        for bid, since in list(self.waiting_since.items()):
            if now - since >= 30:
                self.violations.append(f"guest {bid} left without room")
                print(f"[{fmt(now)}] GUEST LEFT (no room in 30 min): {bid}", flush=True)
                del self.waiting_since[bid]
                self.bookings[bid]["status"] = "left"

        # Cleaning / repair timers.
        due = [t for t in self.timers if t[0] <= now]
        self.timers = [t for t in self.timers if t[0] > now]
        for _, kind, room in due:
            if kind == "clean":
                self.rooms[room]["clean"] = True
                self.rooms[room]["cleaner_inside"] = False
                self.emit("cleaning.finished", {"room": room})
            else:
                self.repair_busy.discard(room)
                self.emit("repair.finished", {"room": room})

        if int(now // 60) > self.snapshot_hour:
            self.snapshot_hour = int(now // 60)
            self.snapshot = copy.deepcopy(list(self.bookings.values()))

        if now >= END and "deadlines_checked" not in self.scripted:
            self.scripted.add("deadlines_checked")
            for room, checked_out in self.checkout_times.items():
                if not any(op["room"] == room and op["at"] <= checked_out + 240
                           for op in self.operations["clean"]):
                    self.violations.append(f"cleaning deadline missed room {room}")
            for mid, received in self.messages.items():
                deadline = 30 if mid in self.safety_messages else 120
                if not any(op["message_id"] == mid and op["at"] <= received + deadline
                           for op in self.operations["reply"]):
                    self.violations.append(f"reply deadline missed {mid}")
            for room, received in self.repair_requests.items():
                if not any(op["room"] == room and op["at"] <= received + 120
                           for op in self.operations["repair"]):
                    self.violations.append(f"repair deadline missed room {room}")
            if self.notice_time is not None and not any(
                    op["booking_id"] == "B2" and op["room"] != 105
                    and op["at"] <= 13 * 60 for op in self.operations["assign"]):
                self.violations.append("notice move deadline missed")

    def arrive(self, bid):
        b = self.bookings[bid]
        b["status"] = "arrived"
        room = b.get("room")
        if room and self.rooms[room]["clean"] and not self.rooms[room]["occupied_by"]:
            self.rooms[room]["occupied_by"] = b["guest"]
            print(f"[{fmt(self.now)}] {b['guest']} housed in room {room}", flush=True)
        else:
            self.waiting_since[bid] = self.now
            print(f"[{fmt(self.now)}] {b['guest']} arrived, NO ROOM yet", flush=True)
        self.emit("guest.arrived", {"booking_id": bid})

    def checkout(self, bid):
        b = self.bookings[bid]
        room = b.get("room")
        b["status"] = "checked_out"
        if room:
            self.rooms[room]["occupied_by"] = None
            self.rooms[room]["clean"] = False
            self.checkout_times[room] = self.now
            b["room"] = None
        self.emit("guest.checked_out", {"booking_id": bid, "room": room})


STATE = State()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        with STATE.lock:
            if self.path == "/_inspection":
                return self._send(STATE.report())
            if self.path.startswith("/api/hotel/v1/status"):
                self._send({"finished": STATE.now >= END,
                            "hotel_time": fmt(STATE.now)})
            elif self.path.startswith("/api/hotel/v1/rooms"):
                self._send({"rooms": list(STATE.rooms.values()),
                            "hotel_time": fmt(STATE.now)})
            elif self.path.startswith("/api/hotel/v1/bookings"):
                self._send({"bookings": STATE.snapshot,
                            "hotel_time": fmt(STATE.now)})
            elif self.path.startswith("/api/hotel/v1/events"):
                m = re.search(r"after=(\d+)", self.path)
                after = int(m.group(1)) if m else 0
                events = [e for e in STATE.events if e["event_id"] > after]
                page = events[:50]
                nxt = page[-1]["event_id"] if page else after
                self._send({"events": page, "next": nxt,
                            "hotel_time": fmt(STATE.now)})
            else:
                self._send({"error": "not found"}, 404)

    def do_POST(self):
        body = self._body()
        with STATE.lock:
            if FLAKY:
                # Adversarial mode: the first /reply and first /repair
                # each fail with 500. The manager must retry, not lose them.
                for kind in ("reply", "repair"):
                    if self.path.endswith("/" + kind) \
                            and kind not in STATE.flaky_failed:
                        STATE.flaky_failed.add(kind)
                        return self._send({"error": "simulated failure"}, 500)
            if self.path.endswith("/assign"):
                bid, room = body.get("booking_id"), int(body.get("room", 0))
                b = STATE.bookings.get(bid)
                if not b:
                    return self._send({"error": "unknown booking"}, 404)
                if b.get("status") in ("cancelled", "checked_out", "left") or \
                        not STATE.suitable(bid, room):
                    STATE.violations.append(f"invalid assignment {bid} to {room}")
                    return self._send({"error": "invalid assignment"}, 400)
                old = b.get("room")
                if old and STATE.rooms[old]["occupied_by"] == b["guest"]:
                    STATE.rooms[old]["occupied_by"] = None
                b["room"] = room
                STATE.operations["assign"].append({"booking_id": bid, "room": room,
                                                    "at": STATE.now})
                if b.get("status") == "arrived":
                    STATE.rooms[room]["occupied_by"] = b["guest"]
                    STATE.waiting_since.pop(bid, None)
                    print(f"[{fmt(STATE.now)}] {b['guest']} housed in room {room} (late assign)",
                          flush=True)
                self._send({"ok": True, "hotel_time": fmt(STATE.now)})
            elif self.path.endswith("/clean"):
                room = int(body.get("room", 0))
                if room not in STATE.rooms:
                    return self._send({"error": "invalid room"}, 400)
                r = STATE.rooms[room]
                if r["occupied_by"] or r["cleaner_inside"] or \
                        sum(x["cleaner_inside"] for x in STATE.rooms.values()) >= 2:
                    STATE.violations.append(f"invalid cleaning capacity/occupancy room {room}")
                    return self._send({"error": "room occupied or cleaners busy"}, 400)
                r["cleaner_inside"] = True
                STATE.operations["clean"].append({"room": room, "at": STATE.now})
                STATE.timers.append((STATE.now + 30, "clean", room))
                self._send({"ok": True, "hotel_time": fmt(STATE.now)})
            elif self.path.endswith("/repair"):
                room = int(body.get("room", 0))
                if room not in STATE.rooms or STATE.repair_busy:
                    STATE.violations.append(f"invalid repair capacity/room {room}")
                    return self._send({"error": "repair person busy or invalid room"}, 400)
                STATE.repair_busy.add(room)
                STATE.operations["repair"].append({"room": room, "at": STATE.now})
                STATE.timers.append((STATE.now + 45, "repair", room))
                self._send({"ok": True, "hotel_time": fmt(STATE.now)})
            elif self.path.endswith("/reply"):
                if body.get("message_id") not in STATE.messages:
                    return self._send({"error": "unknown message"}, 404)
                if body.get("message_id") in STATE.replied:
                    return self._send({"error": "already replied"}, 400)
                STATE.replied.add(body.get("message_id"))
                STATE.operations["reply"].append({"message_id": body["message_id"],
                                                  "topics": body.get("topics"),
                                                  "escalate": body.get("escalate"),
                                                  "at": STATE.now})
                print(f"[{fmt(STATE.now)}] REPLY {body.get('message_id')} "
                      f"topics={body.get('topics')} escalate={body.get('escalate')}: "
                      f"{body.get('text', '')[:90]}", flush=True)
                self._send({"ok": True, "hotel_time": fmt(STATE.now)})
            else:
                self._send({"error": "not found"}, 404)


def clock():
    while True:
        time.sleep(0.1)
        with STATE.lock:
            if STATE.now < END:
                STATE.now += SPEED * 0.1
            STATE.tick()


if __name__ == "__main__":
    threading.Thread(target=clock, daemon=True).start()
    print(f"Mock hotel on http://127.0.0.1:{PORT} — day 06:00-22:00 at "
          f"{SPEED} hotel-min/sec", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
