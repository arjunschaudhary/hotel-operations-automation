"""Regression tests for hotel_manager v2 — no key, no network.

Run:  python3 -m unittest test_hotel_manager -v
       python3 run_adversarial.py

Every numbered defect from the independent review has at least one
test here; the test name cites the defect number.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import io
from mock_hotel import State

from hotel_manager import (
    DEFAULT_BASE_URL,
    ApiResult,
    ApiClient,
    HotelManager,
    classify_message,
    find_rooms_in_text,
    min_rank_for_booking,
    parse_comment,
    parse_deadline_in_text,
    parse_notice_deterministic,
    reply_text,
    room_floor,
    room_rank,
    room_type_name,
    time_to_minutes,
)


def fake_rooms(clean=True, occupied=(), cleaner_in=()):
    rooms = {}
    for floor in (1, 2, 3, 4):
        for last in (1, 2, 3, 4, 5):
            n = floor * 100 + last
            rooms[n] = {"room": n, "floor": floor, "clean": clean,
                        "occupied_by": "Guest" if n in occupied else None,
                        "cleaner_inside": n in cleaner_in}
    return rooms


class FakeApi:
    """ApiClient-shaped fake returning ApiResult objects."""

    def __init__(self, rooms=None, bookings=None):
        self.rooms = rooms if rooms is not None else fake_rooms()
        self.bookings = bookings if bookings is not None else []
        self.calls = []
        self.events = []

    def get(self, path):
        self.calls.append(("GET", path))
        if path.startswith("/rooms"):
            return ApiResult(True, {"rooms": list(self.rooms.values()),
                                    "hotel_time": "08:00"})
        if path.startswith("/bookings"):
            return ApiResult(True, {"bookings": self.bookings,
                                    "hotel_time": "08:00"})
        if path.startswith("/events"):
            return ApiResult(True, {"events": self.events, "next": 0,
                                    "hotel_time": "08:00"})
        if path.startswith("/status"):
            return ApiResult(True, {"finished": False, "hotel_time": "08:00"})
        return ApiResult(True, {})

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return ApiResult(True, {"ok": True, "hotel_time": "08:00"})


def make_manager(api=None, state_suffix="test"):
    fd, path = tempfile.mkstemp(prefix=f"hotel_{state_suffix}_", suffix=".json")
    os.close(fd)
    os.unlink(path)
    return HotelManager(api or FakeApi(), state_path=path,
                        log_path=os.path.join(tempfile.gettempdir(),
                                              "hotel_test.log"))


class TestDefect1Url(unittest.TestCase):
    def test_default_url_is_azzurro(self):
        self.assertEqual(
            DEFAULT_BASE_URL,
            "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1")
        self.assertNotIn("e7runa", DEFAULT_BASE_URL)


class TestDefect2LostPropertyTopic(unittest.TestCase):
    def test_topic_is_lost_property(self):
        topics, _, _, _ = classify_message("I left my passport in the room")
        self.assertIn("lost_property", topics)
        self.assertNotIn("room_lost_property", topics)
        from hotel_manager import ALLOWED_TOPICS
        self.assertIn("lost_property", ALLOWED_TOPICS)
        self.assertNotIn("room_lost_property", ALLOWED_TOPICS)


class TestDefect3ExplicitResults(unittest.TestCase):
    def test_empty_dict_is_not_success(self):
        # An ApiResult must be consulted, never a bare dict.
        self.assertFalse(ApiResult(False, {}).ok)
        self.assertFalse(ApiResult(False, {}, error="boom").ok)
        self.assertTrue(ApiResult(True, {}).ok)

    def test_failed_assign_is_not_recorded(self):
        class FailingApi(FakeApi):
            def post(self, path, body):
                return ApiResult(False, {}, 400, "bad room")
        mgr = make_manager(FailingApi())
        mgr.bookings["B1"] = {"booking_id": "B1", "guest": "A",
                              "room_type": "single"}
        self.assertFalse(mgr.assign("B1", 101, rooms=fake_rooms()))
        self.assertNotIn("B1", mgr.assignments)


class TestDefect4PendingMessageQueue(unittest.TestCase):
    def test_failed_reply_survives_cursor_advance(self):
        class FailingReplyApi(FakeApi):
            def post(self, path, body):
                if path == "/reply":
                    return ApiResult(False, {}, 500, "server error")
                return ApiResult(True, {"ok": True})
        mgr = make_manager(FailingReplyApi())
        mgr.hotel_minutes = 480
        mgr.bookings["B1"] = {"booking_id": "B1", "guest": "A",
                              "room_type": "single", "room": 101}
        mgr.assignments["B1"] = 101
        mgr.enqueue_message({"message_id": "M1", "booking_id": "B1",
                             "text": "What time is breakfast?"},
                            occurred_min=480)
        mgr.process_pending_messages(fake_rooms())
        # Cursor may advance, but the message must still be queued.
        self.assertIn("M1", mgr.pending_messages)
        self.assertNotIn("M1", mgr.replied)
        # And it must still be on disk after a reload.
        mgr2 = HotelManager(mgr.api, state_path=mgr.state_path,
                            log_path=mgr.log_path)
        self.assertIn("M1", mgr2.pending_messages)


class TestDefect5EventAuthoritativeState(unittest.TestCase):
    def test_snapshot_does_not_overwrite_event_status(self):
        mgr = make_manager()
        mgr.apply_booking_fields("B1", {"status": "checked_out",
                                        "room_type": "single"}, "event")
        mgr.merge_booking_snapshot("B1", {
            "booking_id": "B1", "status": "booked", "room_type": "single",
            "guest": "A"})
        self.assertEqual(mgr.bookings["B1"]["status"], "checked_out")
        # But the snapshot may still fill a missing field.
        self.assertEqual(mgr.bookings["B1"]["guest"], "A")

    def test_snapshot_does_not_overwrite_event_room(self):
        mgr = make_manager()
        mgr.apply_booking_fields("B1", {"status": "arrived", "room": 205,
                                        "room_type": "family"}, "event")
        mgr.merge_booking_snapshot("B1", {
            "booking_id": "B1", "status": "arrived", "room": 105,
            "room_type": "family"})
        self.assertEqual(mgr.bookings["B1"]["room"], 205)


class TestDefect6EventPayloads(unittest.TestCase):
    def test_booking_created_payload_used_directly(self):
        class CountingApi(FakeApi):
            def get(self, path):
                if path.startswith("/bookings"):
                    self.calls.append(("GET-BOOKINGS",))
                return super().get(path)
        api = CountingApi()
        mgr = make_manager(api)
        mgr.api.events = [{
            "event_id": 1, "type": "booking.created", "occurred_at": "06:05",
            "data": {"booking_id": "B9", "guest": "Zed",
                     "room_type": "double", "children": 0,
                     "step_free": False, "comment": "",
                     "arrival_time": "09:00", "status": "booked"}}]
        mgr.process_events(fake_rooms())
        self.assertEqual(mgr.bookings["B9"]["guest"], "Zed")
        self.assertEqual(mgr.bookings["B9"]["room_type"], "double")
        # No bookings fetch was needed to learn about B9.
        self.assertNotIn(("GET-BOOKINGS",), api.calls)

    def test_booking_changed_payload_applied(self):
        mgr = make_manager()
        mgr.bookings["B1"] = {"booking_id": "B1", "guest": "A",
                              "room_type": "single", "step_free": False}
        mgr.booking_meta["B1"] = {}
        mgr.api.events = [{
            "event_id": 1, "type": "booking.changed", "occurred_at": "07:00",
            "data": {"booking_id": "B1",
                     "changes": {"step_free": True, "room_type": "double"}}}]
        mgr.process_events(fake_rooms())
        self.assertTrue(mgr.bookings["B1"]["step_free"])
        self.assertEqual(mgr.bookings["B1"]["room_type"], "double")


class TestDefect7UnknownBookingFallback(unittest.TestCase):
    def test_fallback_is_105_only_and_never_stolen(self):
        mgr = make_manager()
        rooms = fake_rooms()
        mgr.assignments["B1"] = 105  # 105 already reserved for someone else
        self.assertFalse(mgr._assign_unknown_booking("B9", rooms))
        self.assertNotIn("B9", mgr.assignments)

    def test_fallback_never_downgrades(self):
        mgr = make_manager()
        rooms = fake_rooms()
        rooms[105]["clean"] = False  # 105 dirty: must NOT fall back to 104
        self.assertFalse(mgr._assign_unknown_booking("B9", rooms))
        self.assertNotIn("B9", mgr.assignments)

    def test_all_room_paths_use_the_validator(self):
        mgr = make_manager()
        rooms = fake_rooms()
        rooms[101]["clean"] = False
        booking = {"room_type": "single"}
        # choose_room must never return a dirty room.
        self.assertNotEqual(mgr.choose_room(booking, rooms), 101)
        # assign() must refuse a dirty room even when asked directly.
        self.assertFalse(mgr.assign("B1", 101, rooms=rooms))


class TestDefect8CleaningCapacity(unittest.TestCase):
    def test_three_cleaners_never_run_when_one_active(self):
        rooms = fake_rooms(cleaner_in=(101,))
        for n in (102, 103, 104):
            rooms[n]["clean"] = False
        mgr = make_manager()
        mgr.hotel_minutes = 600
        mgr.start_cleaning(rooms)
        # One cleaner already active (101) -> at most ONE new clean.
        started = [c for c in mgr.api.calls
                   if c[0] == "POST" and c[1] == "/clean"]
        self.assertEqual(len(started), 1)

    def test_capacity_counts_union_not_or(self):
        mgr = make_manager()
        rooms = fake_rooms(cleaner_in=(101,))
        mgr.cleaning[202] = {"started": 600}
        # Reported cleaner (101) + our cleaning (202) = 2, at capacity.
        self.assertEqual(mgr.count_cleaners(rooms), 2)


class TestDefect9RepairRetries(unittest.TestCase):
    def test_failed_repair_stays_queued(self):
        class FailingRepairApi(FakeApi):
            def post(self, path, body):
                if path == "/repair":
                    return ApiResult(False, {}, 500, "server error")
                return ApiResult(True, {"ok": True})
        mgr = make_manager(FailingRepairApi())
        mgr.hotel_minutes = 500
        mgr.queue_repair(302, 1, "test", occurred_min=500)
        mgr.start_repairs()
        self.assertIn(302, mgr.pending_repairs)
        self.assertEqual(mgr.pending_repairs[302]["attempts"], 1)
        self.assertEqual(mgr.pending_repairs[302]["status"], "queued")

    def test_safety_repair_has_earlier_deadline(self):
        mgr = make_manager()
        mgr.hotel_minutes = 500
        mgr.queue_repair(301, 0, "safety", occurred_min=500)
        mgr.queue_repair(302, 1, "normal", occurred_min=500)
        self.assertEqual(mgr.pending_repairs[301]["deadline"], 530)
        self.assertEqual(mgr.pending_repairs[302]["deadline"], 620)


class TestDefect10Classification(unittest.TestCase):
    def test_wifi_password_is_a_question(self):
        topics, escalate, safety, fault = classify_message(
            "What is the Wi-Fi password?")
        self.assertEqual(topics, ["question"])
        self.assertFalse(fault)
        self.assertFalse(escalate)

    def test_wifi_not_working_is_a_fault(self):
        topics, _, _, fault = classify_message(
            "The Wi-Fi is not working in my room")
        self.assertIn("room_problem", topics)
        self.assertTrue(fault)

    def test_how_to_heating_is_a_question(self):
        topics, _, _, fault = classify_message(
            "How do I turn the heating on?")
        self.assertEqual(topics, ["question"])
        self.assertFalse(fault)

    def test_multi_topic_refund_and_noise(self):
        topics, escalate, _, _ = classify_message(
            "The neighbours are so loud and I want a refund")
        self.assertIn("noise", topics)
        self.assertIn("refund", topics)
        self.assertTrue(escalate)


class TestDefect11NoUnsupportedPromises(unittest.TestCase):
    def test_reply_does_not_claim_dispatch_before_confirmation(self):
        text = reply_text(["room_problem"], False, False, room=302,
                          repair_confirmed=False)
        self.assertNotIn("has been sent", text)
        self.assertIn("raised", text)

    def test_reply_claims_dispatch_only_when_confirmed(self):
        text = reply_text(["room_problem"], False, False, room=302,
                          repair_confirmed=True)
        self.assertIn("has been sent", text)

    def test_no_follow_up_promises_anywhere(self):
        banned = ("i'll message you", "i will message you",
                  "i'll get back to you", "i'll let you know",
                  "i'll stay in touch", "i will get back to you")
        for topics in (["question"], ["room_problem"], ["noise"],
                       ["refund"], ["safety"], ["lost_property"],
                       ["late_arrival"], ["early_checkin"]):
            text = reply_text(topics, "refund" in topics or "safety" in topics,
                              "safety" in topics, room=101,
                              repair_confirmed=True).lower()
            for phrase in banned:
                self.assertNotIn(phrase, text, msg=str(topics))


class TestDefect12NoticeHandling(unittest.TestCase):
    def test_rooms_blocked_before_any_move(self):
        mgr = make_manager()
        rooms = fake_rooms()
        mgr.bookings["B2"] = {"booking_id": "B2", "guest": "Ben",
                              "room_type": "family", "status": "arrived"}
        mgr.assignments["B2"] = 105
        mgr.hotel_minutes = 660
        mgr.handle_notice("Water leak in room 105 — out of order. "
                          "Move the guest before 13:00.", 660)
        self.assertIn(105, mgr.blocked_rooms)
        self.assertEqual(mgr.assignments["B2"], 205)  # moved, not left in 105

    def test_notice_deadline_parsed(self):
        self.assertEqual(parse_deadline_in_text("Move them before 13:00", 660),
                         780)
        self.assertEqual(parse_deadline_in_text("Fix this within 2 hours", 660),
                         780)
        parsed = parse_notice_deterministic(
            "Floor 2 is closed. Move guests from rooms 201 and 202 before 14:00.",
            660)
        self.assertEqual(parsed["deadline"], 840)
        self.assertIn(201, parsed["blocked_rooms"])
        self.assertIn(202, parsed["blocked_rooms"])
        self.assertIn(2, parsed["blocked_floors"])

    def test_unresolved_notice_action_is_retried_not_dropped(self):
        mgr = make_manager()
        # Every other family room is dirty in the API's own room list,
        # so the move cannot happen yet.
        rooms = fake_rooms()
        for n in (205, 305, 405):
            rooms[n]["clean"] = False
        mgr.api.rooms = rooms
        mgr.bookings["B2"] = {"booking_id": "B2", "guest": "Ben",
                              "room_type": "family", "status": "arrived"}
        mgr.assignments["B2"] = 105
        mgr.hotel_minutes = 660
        mgr.handle_notice("Water leak in room 105 — out of order. "
                          "Move the guest.", 660)
        actions = mgr.notices[0]["actions"]
        self.assertTrue(any(a["kind"] == "move" and a["status"] == "pending"
                            for a in actions))
        self.assertEqual(mgr.assignments["B2"], 105)  # not moved yet
        self.assertIn(105, mgr.blocked_rooms)  # but already blocked


class TestDefect13Persistence(unittest.TestCase):
    def test_full_state_round_trip(self):
        mgr = make_manager()
        mgr.hotel_minutes = 700
        mgr.bookings["B1"] = {"booking_id": "B1", "guest": "A",
                              "room_type": "single"}
        mgr.pending_messages["M1"] = {"booking_id": "B1", "text": "hi",
                                      "topics": ["question"], "escalate": False,
                                      "safety": False, "fault": False,
                                      "occurred_at": 690, "deadline": 810,
                                      "attempts": 1, "next_retry": 700}
        mgr.pending_repairs[302] = {"priority": 1, "reason": "x",
                                    "first_requested": 690, "deadline": 810,
                                    "attempts": 1, "last_attempt": 695,
                                    "status": "queued"}
        mgr.notices.append({"text": "leak", "received": 660, "deadline": 780,
                            "actions": [], "status": "open"})
        mgr.cleaning[101] = {"started": 690}
        mgr.last_event = 42
        mgr._save_state()
        mgr2 = HotelManager(mgr.api, state_path=mgr.state_path,
                            log_path=mgr.log_path)
        self.assertIn("M1", mgr2.pending_messages)
        self.assertIn(302, mgr2.pending_repairs)
        self.assertEqual(len(mgr2.notices), 1)
        self.assertIn(101, mgr2.cleaning)
        self.assertEqual(mgr2.last_event, 42)
        self.assertEqual(mgr2.bookings["B1"]["guest"], "A")

    def test_default_state_files_are_isolated_per_run(self):
        # The default state path embeds a per-run id, so a practice run
        # and the final run never share a file unless --state is given.
        import pathlib
        src = pathlib.Path(__file__).with_name("hotel_manager.py").read_text()
        self.assertIn("hotel_state_{run_id}.json", src)
        self.assertIn('"state"', src)


class TestDefect15ArrivalPriority(unittest.TestCase):
    def test_arriving_guest_preempts_future_reservation(self):
        mgr = make_manager()
        rooms = fake_rooms()
        for n in (105, 205, 305, 405):
            if n != 105:
                rooms[n]["clean"] = False  # only 105 is a free family room
        mgr.bookings["BF"] = {"booking_id": "BF", "guest": "Future",
                              "room_type": "family", "arrival_time": "20:00",
                              "status": "booked"}
        mgr.assignments["BF"] = 105
        mgr.bookings["BA"] = {"booking_id": "BA", "guest": "Arrived",
                              "room_type": "family", "arrival_time": "14:00",
                              "status": "arrived"}
        self.assertTrue(mgr.assign_arrived_now("BA", rooms))
        self.assertEqual(mgr.assignments["BA"], 105)
        self.assertNotIn("BF", mgr.assignments)

    def test_floor1_preserved_for_step_free(self):
        mgr = make_manager()
        rooms = fake_rooms()
        # Only one floor-1 double is clean; the rest are dirty.
        for n in (103, 104, 203, 204, 303, 304, 403, 404):
            rooms[n]["clean"] = False
        rooms[103]["clean"] = True
        mgr.bookings["SF"] = {"booking_id": "SF", "guest": "Step",
                              "room_type": "double", "step_free": True,
                              "arrival_time": "18:00", "status": "booked"}
        # A non-step-free double guest must NOT take the last floor-1
        # double (103) — the step-free guest still needs it. Taking the
        # family room (105) instead is allowed: it does not strand them.
        room = mgr.choose_room({"booking_id": "NX", "room_type": "double",
                                "arrival_time": "12:00"}, rooms)
        self.assertNotEqual(room, 103)
        # And the step-free guest can still be housed in 103 afterwards.
        mgr.assignments["NX"] = room
        sf_room = mgr.choose_room(mgr.bookings["SF"], rooms)
        self.assertEqual(sf_room, 103)

    def test_preassign_only_within_window(self):
        mgr = make_manager()
        mgr.hotel_minutes = 360  # 06:00
        mgr.bookings["LATE"] = {"booking_id": "LATE", "guest": "Late",
                                "room_type": "single", "arrival_time": "20:00",
                                "status": "booked"}
        mgr.assign_pending(fake_rooms())
        self.assertNotIn("LATE", mgr.assignments)


class TestDefect16Deadlines(unittest.TestCase):
    def test_message_deadlines(self):
        mgr = make_manager()
        mgr.hotel_minutes = 500
        mgr.enqueue_message({"message_id": "MS", "booking_id": "B1",
                             "text": "There is smoke in my room"},
                            occurred_min=500)
        mgr.enqueue_message({"message_id": "MN", "booking_id": "B1",
                             "text": "What time is breakfast?"},
                            occurred_min=500)
        self.assertEqual(mgr.pending_messages["MS"]["deadline"], 530)
        self.assertEqual(mgr.pending_messages["MN"]["deadline"], 620)
        # Safety message is processed first (earliest deadline).
        ordered = sorted(mgr.pending_messages.items(),
                         key=lambda kv: kv[1]["deadline"])
        self.assertEqual(ordered[0][0], "MS")

    def test_cleaning_deadline_from_checkout(self):
        mgr = make_manager()
        mgr.api.events = [{
            "event_id": 1, "type": "guest.checked_out", "occurred_at": "10:00",
            "data": {"booking_id": "B1", "room": 101}}]
        mgr.process_events(fake_rooms())
        self.assertEqual(mgr.dirty_since[101], 600)


class TestRoomsAndComments(unittest.TestCase):
    def test_rank_from_last_digit(self):
        self.assertEqual(room_rank(101), 1)
        self.assertEqual(room_rank(202), 1)
        self.assertEqual(room_rank(303), 2)
        self.assertEqual(room_rank(404), 2)
        self.assertEqual(room_rank(105), 3)

    def test_floor_and_name(self):
        self.assertEqual(room_floor(304), 3)
        self.assertEqual(room_type_name(304), "double")

    def test_children_raise_minimum(self):
        self.assertEqual(min_rank_for_booking({"room_type": "single"}), 1)
        self.assertEqual(
            min_rank_for_booking({"room_type": "single", "children": 1}), 2)
        self.assertEqual(
            min_rank_for_booking({"room_type": "double", "children": 3}), 3)

    def test_comment_hard_constraints(self):
        c = parse_comment("Wheelchair user, needs ground floor please")
        self.assertEqual(c["floor"], 1)
        c = parse_comment("Quiet room please")
        self.assertTrue(c["quiet"])
        self.assertIsNone(c["floor"])

    def test_find_rooms(self):
        self.assertEqual(
            find_rooms_in_text("Water leak in room 304, move the guest"),
            [304])


class TestV3TargetedRegressions(unittest.TestCase):
    def test_direct_assign_cannot_steal_reservation(self):
        mgr = make_manager()
        mgr.bookings["B"] = {"booking_id": "B", "room_type": "single"}
        mgr.assignments["A"] = 101
        self.assertFalse(mgr.assign("B", 101, rooms=fake_rooms()))
        self.assertFalse(any(c[1] == "/assign" for c in mgr.api.calls if c[0] == "POST"))

    def test_arrival_rechecks_dirty_blocked_and_other_occupancy(self):
        for invalid in ("dirty", "blocked", "occupied"):
            mgr = make_manager()
            rooms = fake_rooms()
            mgr.bookings["A"] = {"booking_id": "A", "guest": "Alice",
                                  "room_type": "single", "status": "arrived"}
            mgr.assignments["A"] = 101
            if invalid == "dirty":
                rooms[101]["clean"] = False
            elif invalid == "blocked":
                mgr.blocked_rooms.add(101)
            else:
                rooms[101]["occupied_by"] = "Another guest"
            self.assertTrue(mgr.assign_arrived_now("A", rooms), invalid)
            self.assertNotEqual(mgr.assignments["A"], 101, invalid)

    def test_arrival_accepts_own_occupancy(self):
        mgr = make_manager()
        mgr.bookings["A"] = {"booking_id": "A", "guest": "Alice",
                              "room_type": "single", "status": "arrived"}
        mgr.assignments["A"] = 101
        rooms = fake_rooms()
        rooms[101]["occupied_by"] = "Alice"
        self.assertTrue(mgr.assign_arrived_now("A", rooms))
        self.assertFalse(any(c[0] == "POST" for c in mgr.api.calls))

    def test_unknown_booking_cannot_use_normal_preassignment_or_direct_assign(self):
        mgr = make_manager()
        mgr.hotel_minutes = 480
        mgr.bookings["X"] = {"booking_id": "X", "status": "arrived"}
        mgr.assign_pending(fake_rooms())
        self.assertEqual(mgr.assignments["X"], 105)
        mgr.bookings["Y"] = {"booking_id": "Y", "status": "booked"}
        self.assertFalse(mgr.assign("Y", 101, rooms=fake_rooms()))
        self.assertNotIn("Y", mgr.assignments)

    def test_ambiguous_repair_uses_only_repair_person(self):
        class Ambiguous(FakeApi):
            def post(self, path, body):
                self.calls.append(("POST", path, body))
                return ApiResult(False, {}, 500, "unknown", ambiguous=True)
        mgr = make_manager(Ambiguous())
        mgr.hotel_minutes = 500
        mgr.queue_repair(101, 1, "first")
        mgr.queue_repair(102, 1, "second")
        mgr.start_repairs()
        mgr.hotel_minutes = 510
        mgr.start_repairs()
        self.assertEqual(len([c for c in mgr.api.calls if c[1] == "/repair"]), 1)
        mgr.hotel_minutes = 560
        mgr.start_repairs()
        calls = [c for c in mgr.api.calls if c[1] == "/repair"]
        self.assertEqual([c[2]["room"] for c in calls], [101, 101])

    def test_upgrade_repair_updates_priority_and_deadline(self):
        mgr = make_manager()
        mgr.hotel_minutes = 500
        mgr.queue_repair(101, 1, "normal", occurred_min=500)
        mgr.queue_repair(101, 0, "electrical safety", occurred_min=510)
        self.assertEqual(mgr.pending_repairs[101]["priority"], 0)
        self.assertEqual(mgr.pending_repairs[101]["deadline"], 540)

    def test_failed_repairs_observe_backoff_and_budget(self):
        class Failing(FakeApi):
            def post(self, path, body):
                self.calls.append(("POST", path, body))
                return ApiResult(False, {}, 400, "failed")
        mgr = make_manager(Failing())
        mgr.queue_repair(101, 1, "test", occurred_min=500)
        for minute, expected in ((500, 1), (509, 1), (510, 2),
                                 (529, 2), (530, 3), (700, 3)):
            mgr.hotel_minutes = minute
            mgr.start_repairs()
            self.assertEqual(len(mgr.api.calls), expected)
        self.assertEqual(mgr.pending_repairs[101]["status"], "exhausted")

    def test_destination_room_is_not_blocked_and_move_is_verified(self):
        parsed = parse_notice_deterministic(
            "Move the guest from room 101 to room 202 before 13:00", 660)
        self.assertEqual(parsed["move_rooms"], [101])
        self.assertNotIn(202, parsed["blocked_rooms"])
        mgr = make_manager()
        mgr.bookings["A"] = {"booking_id": "A", "guest": "Alice",
                              "room_type": "single", "status": "arrived"}
        mgr.assignments["A"] = 101
        mgr.hotel_minutes = 660
        mgr.handle_notice("Move the guest from room 101 to room 202 before 13:00", 660)
        self.assertEqual(mgr.assignments["A"], 202)
        self.assertNotIn(202, mgr.blocked_rooms)

    def test_only_unavailable_room_in_separate_clause_is_blocked(self):
        parsed = parse_notice_deterministic(
            "Room 303 is unavailable; move the guest from room 101 to room 202 before 13:00", 660)
        self.assertEqual(parsed["blocked_rooms"], [303])
        self.assertEqual(parsed["move_rooms"], [101])

    def test_quantity_hold_requires_two_real_rooms_and_deadline(self):
        parsed = parse_notice_deterministic(
            "Please arrange two family rooms for a group arriving at 16:00", 700)
        self.assertEqual((parsed["hold_quantity"], parsed["deadline"]), (2, 960))
        mgr = make_manager()
        rooms = fake_rooms()
        for room in (205, 305, 405):
            rooms[room]["clean"] = False
        mgr.api.rooms = rooms
        mgr.hotel_minutes = 700
        mgr.handle_notice("Please arrange two family rooms for a group arriving at 16:00", 700)
        self.assertNotEqual(mgr.notices[0]["status"], "resolved")
        self.assertEqual(len(mgr.notice_holds), 1)
        mgr.api.rooms[205]["clean"] = True
        mgr.process_notice_actions(mgr.fetch_rooms())
        self.assertEqual(mgr.notices[0]["status"], "resolved")
        self.assertEqual(len(mgr.notice_holds), 2)
        mgr.api.rooms[205]["occupied_by"] = "Other"
        mgr.process_notice_actions(mgr.fetch_rooms())
        self.assertNotEqual(mgr.notices[0]["status"], "resolved")

    def test_empty_200_response_is_rejected(self):
        class EmptyResponse:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b"{}"
        client = ApiClient("https://example.invalid", "test", lambda _: None)
        with patch("urllib.request.urlopen", return_value=EmptyResponse()):
            result = client.get("/status")
        self.assertFalse(result.ok)
        self.assertIn("malformed", result.error)

    def test_mock_hourly_snapshot_lags_live_booking_state(self):
        state = State()
        state.now = 6 * 60 + 30
        state.arrive("B1")
        self.assertEqual(state.bookings["B1"]["status"], "arrived")
        snap = {b["booking_id"]: b for b in state.snapshot}
        self.assertEqual(snap["B1"]["status"], "booked")
        state.now = 7 * 60
        state.tick()
        snap = {b["booking_id"]: b for b in state.snapshot}
        self.assertEqual(snap["B1"]["status"], "arrived")

    def test_mock_rejects_suitability_and_other_reservations(self):
        state = State()
        self.assertFalse(state.suitable("B2", 101))  # family in single
        state.bookings["B1"]["room"] = 101
        self.assertFalse(state.suitable("B3", 101))  # reservation owned by B1
        state.rooms[105]["cleaner_inside"] = True
        self.assertFalse(state.suitable("B2", 105))


if __name__ == "__main__":
    unittest.main()
