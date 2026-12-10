"""Regressions from the actual employer practice, 9 Dec 2026."""
import unittest
from unittest.mock import patch
from hotel_manager import ApiResult, ApiClient, DEFAULT_BASE_URL, time_to_minutes
from test_hotel_manager import make_manager, FakeApi, fake_rooms

class TestLivePractice(unittest.TestCase):
    def test_live_in_house_snapshot_preserves_rooms(self):
        mgr=make_manager()
        mgr.merge_booking_snapshot('B1',dict(booking_id='B1',status='in_house',room=401,room_type='single'))
        mgr.assign_pending(fake_rooms())
        self.assertEqual(mgr.assignments,{'B1':401})
        self.assertFalse(any(c[0]=='POST' for c in mgr.api.calls))

    def test_real_am_pm_times(self):
        for time,minute in [('8:15pm',1215),('4:05pm',965),('12:00 AM',0),('12:00pm',720),('16:50',1010)]:
            with self.subTest(time=time):
                self.assertEqual(time_to_minutes(time),minute)

    def test_own_booking_id_occupancy_not_moved(self):
        mgr=make_manager()
        mgr.bookings['B1']=dict(booking_id='B1',guest='Guest',room_type='single',status='arrived')
        mgr.assignments['B1']=101
        rooms=fake_rooms()
        rooms[101]['occupied_by']='B1'
        self.assertTrue(mgr.assign_arrived_now('B1',rooms))
        self.assertEqual(mgr.assignments['B1'],101)
        self.assertFalse(any(c[0]=='POST' for c in mgr.api.calls))

    def test_unknown_housed_guest_adopts_live_room(self):
        mgr=make_manager()
        rooms=fake_rooms()
        rooms[204]['occupied_by']='B1'
        self.assertTrue(mgr.assign_arrived_now('B1',rooms))
        self.assertEqual(mgr.assignments['B1'],204)

    def test_duplicate_cursor_and_cancellation_do_not_resurrect(self):
        api=FakeApi(); mgr=make_manager(api)
        mgr.last_event=10
        mgr.apply_booking_fields('B1',{'status':'cancelled','room_type':'single'},'event')
        api.events=[
            {'event_id':8,'type':'guest.arrived','data':{'booking_id':'B1'},'occurred_at':'13:00'},
            {'event_id':11,'type':'booking.created','data':{'booking_id':'B1','room_type':'family'},'occurred_at':'13:10'},
        ]
        mgr.process_events(fake_rooms())
        self.assertEqual(mgr.last_event,11)
        self.assertEqual(mgr.bookings['B1']['status'],'cancelled')
        self.assertFalse(any(c[0]=='POST' for c in api.calls))

    def test_inspection_protects_rooms_prioritizes_cleaning_and_releases(self):
        mgr=make_manager()
        rooms=fake_rooms();rooms[104]['clean']=False;rooms[401]['clean']=False
        mgr.api.rooms=rooms
        mgr.hotel_minutes=830
        mgr.handle_notice('A safety inspector is coming. Rooms 104 and 401 must be empty and clean at 16:50 and stay that way for one hour. Guests in those rooms need to be moved.',830)
        n=mgr.notices[-1]
        self.assertEqual(n['deadline'],1010);self.assertEqual(n['hold_until'],1070)
        self.assertEqual(mgr._active_inspection_rooms(),{104,401})
        mgr.bookings['B1']={'booking_id':'B1','room_type':'single','status':'booked'}
        self.assertFalse(mgr.assign('B1',401,rooms=rooms))
        mgr.start_cleaning(rooms)
        cleaned=[c[2]['room'] for c in mgr.api.calls if c[:2]==('POST','/clean')]
        self.assertEqual(set(cleaned),{104,401})
        for r in (104,401):rooms[r]['clean']=True
        mgr.hotel_minutes=1000;mgr.process_notice_actions(rooms)
        self.assertEqual(n['ready_at'],1000)
        mgr.hotel_minutes=1050;mgr.process_notice_actions(rooms)
        self.assertEqual(mgr._active_inspection_rooms(),{104,401})
        mgr.hotel_minutes=1070;mgr.process_notice_actions(rooms)
        self.assertFalse(mgr._active_inspection_rooms())
        self.assertEqual(n['status'],'resolved')

    def test_finished_status_stops_before_operations(self):
        class Finished(FakeApi):
            def get(self,path):
                if path=='/status': return ApiResult(True,{'finished':True,'hotel_time':'22:00'})
                return super().get(path)
        mgr=make_manager(Finished());mgr.run(0)
        self.assertFalse(any(c[0]=='POST' for c in mgr.api.calls))

    def test_http_410_blocks_subsequent_mutations(self):
        from urllib.error import HTTPError
        import io
        client=ApiClient('https://example.invalid','test',lambda _:None)
        with patch('urllib.request.urlopen',side_effect=HTTPError('https://example.invalid',410,'Gone',{},io.BytesIO(b'{"error":"The hotel day is over."}'))) as open_req:
            self.assertEqual(client.get('/rooms').status,410)
            self.assertEqual(client.post('/clean',{'room':101}).status,410)
            self.assertEqual(open_req.call_count,1)

    def test_first_practice_floor_3_or_higher_comment(self):
        mgr=make_manager()
        booking={'booking_id':'B1','room_type':'single','status':'expected',
                 'comment':'Street noise keeps me awake, so please put us on floor 3 or higher.'}
        mgr.bookings['B1']=booking
        rooms=fake_rooms()
        self.assertFalse(mgr.assign('B1',202,rooms=rooms))
        self.assertGreaterEqual(mgr.choose_room(booking,rooms)//100,3)
        self.assertTrue(mgr.assign('B1',301,rooms=rooms))
        booking['comment']='Please put us on floor 2 or below.'
        self.assertFalse(mgr.assign('B1',401,rooms=rooms))
        self.assertTrue(mgr.assign('B1',202,rooms=rooms))

    def test_booking_id_dict_occupancy_preserves_guest(self):
        mgr=make_manager()
        mgr.bookings['B1']={'booking_id':'B1','room_type':'single','status':'arrived'}
        mgr.assignments['B1']=102
        rooms=fake_rooms()
        rooms[102]['occupied_by']={'booking_id':'B1'}
        self.assertTrue(mgr.assign_arrived_now('B1',rooms))
        self.assertFalse(any(c[0]=='POST' for c in mgr.api.calls))

    def test_real_booking_report_reads_all_pages(self):
        class Paged(FakeApi):
            def get(self,path):
                if not path.startswith('/bookings'):
                    return super().get(path)
                self.calls.append(('GET',path))
                page=1 if '?' not in path else int(path.split('=')[1])
                return ApiResult(True,{'page':page,'pages':4,'report_time':'16:00',
                    'hotel_time':'16:42','bookings':[{'booking_id':f'B{page}',
                    'status':'expected','room_type':'single','arrival_time':'20:00'}]})
        api=Paged();mgr=make_manager(api);mgr.fetch_bookings()
        self.assertEqual(set(mgr.bookings),{'B1','B2','B3','B4'})
        self.assertEqual([c[1] for c in api.calls],
                         ['/bookings','/bookings?page=2','/bookings?page=3','/bookings?page=4'])

    def test_real_out_of_order_string_ids_and_duplicate_checkout(self):
        api=FakeApi();mgr=make_manager(api)
        base={'type':'guest.checked_out','occurred_at':'10:00'}
        api.events=[dict(base,event_id='E22',data={'booking_id':'B2','room':202}),
                    dict(base,event_id='E21',data={'booking_id':'B1','room':101}),
                    dict(base,event_id='E22',data={'booking_id':'B2','room':202})]
        mgr.process_events(fake_rooms())
        self.assertEqual(set(mgr.seen_event_ids),{'E21','E22'})
        mgr.dirty_since[202]=700
        mgr.process_events(fake_rooms())
        self.assertEqual(mgr.dirty_since[202],700)
        self.assertEqual(mgr.bookings['B1']['status'],'checked_out')

    def test_http_504_is_ambiguous_for_mutation(self):
        from urllib.error import HTTPError
        import io
        client=ApiClient('https://example.invalid','test',lambda _:None)
        with patch('urllib.request.urlopen',side_effect=HTTPError('https://example.invalid',504,'Gateway Timeout',{},io.BytesIO(b'{"error":"timeout","hotel_time":"14:00"}'))) as open_req:
            result=client.post('/assign',{'room':101,'booking_id':'B1'})
            self.assertFalse(result.ok)
            self.assertTrue(result.ambiguous)
            self.assertEqual(open_req.call_count,1)

    def test_inspection_stale_occupancy_cannot_move_guest_again(self):
        mgr=make_manager()
        rooms=fake_rooms()
        rooms[302]['occupied_by']='B1'
        mgr.bookings['B1']={'booking_id':'B1','room_type':'single','status':'in_house'}
        mgr.assignments['B1']=101
        notice={'inspection_rooms':[302],'deadline':1018,'hold_until':1078,
                'status':'open','actions':[{'kind':'inspection','room':302,'status':'pending'}]}
        mgr.notices=[notice];mgr.hotel_minutes=900
        with patch.object(mgr,'_move_guest') as move:
            mgr.process_notice_actions(rooms)
            move.assert_not_called()

    def test_real_bigger_bed_and_height_requests(self):
        mgr=make_manager()
        rooms=fake_rooms()
        booking={'booking_id':'B1','room_type':'single','status':'expected',
                 'comment':'My sister is joining me now, so we need a bigger bed than I booked.'}
        mgr.bookings['B1']=booking
        self.assertFalse(mgr.assign('B1',101,rooms=rooms))
        self.assertTrue(mgr.assign('B1',103,rooms=rooms))
        from hotel_manager import floor_matches
        booking['comment']='I am scared of heights, nothing above the second floor please.'
        self.assertTrue(floor_matches(booking,101))
        self.assertTrue(floor_matches(booking,201))
        self.assertFalse(floor_matches(booking,301))

    def test_real_practice_message_intents(self):
        from hotel_manager import classify_message
        examples=[
            ('Any chance we can get into the room a couple of hours before check-in?',{'early_checkin'},False),
            ('La ducha no funciona, sale muy poca agua. ¿Pueden venir a arreglarla?',{'room_problem'},False),
            ('There is a burning smell coming from the power socket by my bed.',{'safety','room_problem'},True),
            ('No hot water this morning. Also what time does breakfast finish?',{'room_problem','question'},False),
        ]
        for message,topics,escalate in examples:
            with self.subTest(message=message):
                actual,flag,_,_=classify_message(message)
                self.assertEqual(set(actual),topics);self.assertEqual(flag,escalate)

    def test_ambiguous_applied_move_is_confirmed_without_second_post(self):
        mgr=make_manager()
        mgr.bookings['B1']={'booking_id':'B1','room_type':'single','status':'in_house'}
        mgr.assignments['B1']=302
        rooms=fake_rooms()
        rooms[101]['occupied_by']='B1'
        mgr.api.rooms=rooms
        with patch.object(mgr.api,'post') as post:
            self.assertTrue(mgr._reconcile_assign('B1',101,'safety inspection'))
            self.assertEqual(mgr.assignments['B1'],101)
            post.assert_not_called()

    def test_guest_already_left_after_30_minutes_not_assigned(self):
        mgr=make_manager()
        mgr.hotel_minutes=930
        mgr.bookings['B1']={'booking_id':'B1','room_type':'single','status':'arrived','arrived_at':900}
        self.assertFalse(mgr.assign_arrived_now('B1',fake_rooms()))
        self.assertEqual(mgr.bookings['B1']['status'],'left')
        self.assertFalse(any(c[0]=='POST' for c in mgr.api.calls))
