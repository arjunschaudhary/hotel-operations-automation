"""Regression cases from the final live assessment (no real API calls)."""
import unittest
from hotel_manager import parse_notice_deterministic, parse_comment, floor_matches
from test_hotel_manager import make_manager, FakeApi, fake_rooms

NOTICE = ('The fire door on floor 3 is stuck. Until it is fixed tomorrow, nobody '
          'can stay above that floor. Guests who are up there need another room '
          'by 17:16, and nobody new can be sent there.')

class TestFinalLiveCases(unittest.TestCase):
    def test_relative_floor_notice(self):
        parsed = parse_notice_deterministic(NOTICE, 856)
        self.assertEqual(parsed['blocked_floors'], [4])
        self.assertEqual(parsed['deadline'], 1036)

    def test_floor_closure_verified_before_resolution(self):
        rooms = fake_rooms()
        class OccupancyApi(FakeApi):
            def post(self, path, body):
                res = super().post(path, body)
                if path == '/assign':
                    for n in self.rooms:
                        if self.rooms[n]['occupied_by'] == body['booking_id']:
                            self.rooms[n]['occupied_by'] = None
                    self.rooms[body['room']]['occupied_by'] = body['booking_id']
                return res
        api = OccupancyApi(rooms=rooms)
        mgr = make_manager(api)
        mgr.bookings['A'] = dict(booking_id='A', guest='A', room_type='single', status='in_house', room=401)
        mgr.assignments['A'] = 401
        rooms[401]['occupied_by'] = 'A'
        mgr.hotel_minutes = 856
        mgr.handle_notice(NOTICE, 856)
        self.assertEqual(mgr.blocked_rooms, {401,402,403,404,405})
        self.assertNotEqual(mgr.notices[-1]['status'], 'resolved')
        mgr.process_notice_actions(mgr.fetch_rooms())
        self.assertEqual(mgr.notices[-1]['status'], 'resolved')
        self.assertLess(mgr.assignments['A']//100, 4)
        self.assertTrue(all(not rooms[r]['occupied_by'] for r in mgr.blocked_rooms))

    def test_floor_closure_unidentified_occupant_not_resolved(self):
        rooms = fake_rooms()
        rooms[405]['occupied_by'] = 'Unknown'
        mgr = make_manager(FakeApi(rooms=rooms))
        mgr.hotel_minutes = 856
        mgr.handle_notice(NOTICE, 856)
        self.assertNotEqual(mgr.notices[-1]['status'], 'resolved')

    def test_live_comment_patterns(self):
        self.assertEqual(parse_comment('Booked for one but my partner got the days off too, hope that is ok!')['min_rank'],2)
        self.assertEqual(parse_comment('Top half of the building this time, please.')['min_floor'],3)
        self.assertEqual(parse_comment('one of the two lowest levels')['max_floor'],2)
        self.assertEqual(parse_comment("I can't manage a single step")['floor'],1)

    def test_future_comment_revalidation_does_not_move_staying_guest(self):
        mgr=make_manager()
        mgr.hotel_minutes=900
        for bid,status,room in [('A','expected',101),('B','in_house',102)]:
            mgr.bookings[bid] = dict(booking_id=bid, room_type='single', status=status, arrival_time='16:20', comment='Booked for one but my partner got the days off too')
            mgr.assignments[bid]=room
        mgr.revalidate_future_comments()
        self.assertNotEqual(mgr.assignments['A'],101)
        self.assertEqual(mgr.assignments['B'],102)
        self.assertEqual(len([c for c in mgr.api.calls if c[0]=='POST']),1)

if __name__ == '__main__':
    unittest.main()
