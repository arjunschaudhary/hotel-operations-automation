"""Focused regressions for the practice build. Run with python3 -m unittest."""
import os
import tempfile
import unittest
from unittest.mock import patch

from hotel_manager import ApiResult, HotelManager, parse_deadline_in_text
from test_hotel_manager import FakeApi


class PracticeCases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.api = FakeApi()
        self.manager = HotelManager(self.api, os.path.join(tmp.name, "state.json"),
                                    os.path.join(tmp.name, "hotel.log"))
        self.manager.hotel_minutes = 480
        self.rooms = self.api.rooms

    def booking(self, bid, status, time="16:00", **fields):
        self.manager.bookings[bid] = dict(booking_id=bid, status=status,
                                          room_type="family", arrival_time=time, **fields)

    def hold(self, text="Hold two family rooms for a group arriving at 16:00"):
        self.manager.handle_notice(text, 480)
        return self.manager.notices[-1]["actions"][0]

    def tick(self, minute):
        self.manager.hotel_minutes = minute
        self.manager.process_notice_actions(self.rooms)

    def test_relative_deadlines(self):
        for text, delta in (("in 30 minutes", 30), ("within the next 15 mins", 15),
                            ("in 2 hrs", 120), ("in an hour", 60), ("in half an hour", 30),
                            ("in 1 hour and 20 minutes", 80)):
            with self.subTest(text=text):
                self.assertEqual(parse_deadline_in_text(text, 700), 700+delta)
        self.assertIsNone(parse_deadline_in_text("in 30 minutes", None))
        self.assertIsNone(parse_deadline_in_text("check cabin 30 minutes", 700))

    def test_arrivals_win_over_future_guests_with_earlier_scheduled_time(self):
        self.booking("F", "booked", time="08:01", step_free=True)
        self.booking("A", "arrived", time="08:02")
        self.manager.assign_pending({n:self.rooms[n] for n in (105, 205)})
        posts = [c[2] for c in self.api.calls if c[:2] == ("POST", "/assign")]
        self.assertEqual(posts, [{"booking_id":"A", "room":205}, {"booking_id":"F", "room":105}])

    def test_arrived_guest_retries_the_only_available_room_first(self):
        self.booking("F", "booked", time="08:01", step_free=True)
        self.booking("A", "arrived")
        self.manager.assign_pending({105:self.rooms[105]})
        self.assertEqual(self.manager.assignments, {"A":105})

    def test_waiting_accessible_guest_has_priority_among_arrivals(self):
        self.booking("A", "arrived")
        self.booking("B", "arrived", comment="Wheelchair user")
        self.manager.assign_pending({n:self.rooms[n] for n in (105,205)})
        self.assertEqual(self.manager.assignments, {"B":105, "A":205})

    def test_group_members_receive_held_rooms_at_cutoff(self):
        action = self.hold()
        self.booking("NON", "arrived", time="15:45")
        self.assertFalse(self.manager.assign("NON", 105, rooms=self.rooms))
        self.booking("G1", "arrived")
        self.booking("G2", "arrived", step_free=True)
        self.tick(960)
        self.assertEqual(self.manager.assignments, {"G2":105, "G1":205})
        self.assertEqual(action["allocations"], self.manager.assignments)
        self.assertTrue(action["released"])
        self.assertFalse(self.manager.notice_holds)
        self.tick(961)
        self.assertEqual(len([c for c in self.api.calls if c[0]=="POST"]), 2)

    def test_first_arrival_does_not_deplete_second_members_hold(self):
        action = self.hold()
        self.booking("G1", "arrived")
        self.booking("G2", "booked", step_free=True)
        self.assertTrue(self.manager.assign_arrived_now("G1", self.rooms))
        self.tick(959)
        self.assertEqual(self.manager.assignments["G1"],205)
        self.assertEqual(self.manager.notice_holds, {105})
        self.assertEqual(action["allocations"], {"G1":205})

    def test_room_already_assigned_to_group_counts_toward_quantity(self):
        self.booking("G1","booked")
        self.manager.assignments["G1"] = 305
        action = self.hold()
        self.assertEqual(action["allocations"], {"G1":305})
        self.assertEqual(len(self.manager.notice_holds),1)

    def test_no_show_releases_stock_and_remains_released_after_restart(self):
        self.hold("Have two family rooms ready by 15:00 for a group arriving at 16:00")
        self.tick(901)
        self.assertEqual(len(self.manager.notice_holds),2)
        self.tick(961)
        self.manager = HotelManager(self.api,self.manager.state_path,self.manager.log_path)
        self.tick(970)
        self.assertFalse(self.manager.notice_holds)
        self.booking("Late","arrived",time="16:08")
        self.assertTrue(self.manager.assign("Late",105,rooms=self.rooms))

    def test_ambiguous_group_cannot_claim_before_release(self):
        self.hold()
        for bid in ("G1","G2","X"):
            self.booking(bid,"arrived")
        self.assertFalse(self.manager.assign("X",105,rooms=self.rooms))
        self.tick(961)
        self.assertFalse(self.manager.notice_holds)

    def test_failed_handoff_never_counts_as_an_assignment(self):
        action = self.hold("Hold a family room for booking G1 arriving in 30 minutes")
        self.booking("G1","arrived",time="08:30")
        self.booking("X","arrived",time="08:30")
        self.assertFalse(self.manager.assign("X",105,rooms=self.rooms))
        with patch.object(self.api, "post", return_value=ApiResult(False, status=409)):
            self.tick(510)
        self.assertFalse(self.manager.assignments)
        self.assertFalse(action["allocations"])
        self.assertFalse(self.manager.notice_holds)
        self.manager.assign_pending(self.rooms)
        self.assertIn("G1",self.manager.assignments)

    def test_missed_preparation_freezes_and_does_not_rehold_rooms(self):
        for n in (205,305,405):
            self.rooms[n]["clean"] = False
        self.hold()
        self.tick(960)
        self.assertEqual(self.manager.notices[0]["status"],"missed")
        self.rooms[205]["clean"] = True
        self.tick(961)
        self.assertFalse(self.manager.notice_holds)
