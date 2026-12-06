#!/usr/bin/env python
from datetime import datetime, timedelta
import json
import threading
import unittest
from unittest import mock
from flask import has_app_context
import sqlalchemy as sa
from app import create_app, db
from app.events import jobs, service
from app.models import Event, EventRsvp, Notice, User
from app.moderation import sweep, utcnow
from config import Config

NOW = datetime(2026, 3, 10, 12, 0, 0)
ZEROS = {'ended': 0, 'promoted': 0, 'reminders': 0}
DAY = timedelta(hours=24)
SECOND = timedelta(seconds=1)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class JobCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.host = self.add_user('host')
        self.guests = [self.add_user(f'guest-{n}') for n in range(6)]

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=f'{username}@example.com')
        db.session.add(user)
        db.session.commit()
        return user

    def add_event(self, start=None, status='published', capacity=None,
                  hours=3):
        start = start or NOW + timedelta(days=3)
        event = Event(creator=self.host, title='Rooftop meetup',
                      place='The roof', country='DE', starts_at=start,
                      ends_at=start + timedelta(hours=hours), status=status,
                      capacity=capacity)
        db.session.add(event)
        db.session.commit()
        return event

    def add_rsvp(self, event, user, status='going', queued_at=None):
        rsvp = EventRsvp(event_id=event.id, user_id=user.id, status=status,
                         queued_at=queued_at)
        db.session.add(rsvp)
        db.session.commit()
        return rsvp

    def add_waiting(self, event, users, start=NOW):
        """Waitlist `users`, queued one second apart from `start`, in the
        order given."""
        return [self.add_rsvp(event, user, 'waitlist',
                              start + n * SECOND)
                for n, user in enumerate(users)]

    def run_job(self, now=NOW):
        return jobs.run_events_job(now)

    def notices(self, kind, user=None):
        query = sa.select(Notice).where(Notice.kind == kind).order_by(
            Notice.id)
        if user is not None:
            query = query.where(Notice.user_id == user.id)
        return db.session.scalars(query).all()

    def going_ids(self, event):
        return set(db.session.scalars(
            sa.select(EventRsvp.user_id).where(
                EventRsvp.event_id == event.id,
                EventRsvp.status == 'going')))


class EndedTests(JobCase):
    def test_a_published_event_past_its_end_becomes_ended_once(self):
        event = self.add_event(NOW - timedelta(hours=5))
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 1})
        self.assertEqual(event.status, 'ended')
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(event.status, 'ended')

    def test_each_past_event_is_counted_once(self):
        events = [self.add_event(NOW - timedelta(days=n, hours=4))
                  for n in range(1, 4)]
        live = self.add_event(NOW + timedelta(days=1))
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 3})
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual({event.status for event in events}, {'ended'})
        self.assertEqual(live.status, 'published')

    def test_the_end_itself_counts_and_the_second_before_does_not(self):
        at_end = self.add_event(NOW - timedelta(hours=3))
        almost = self.add_event(NOW - timedelta(hours=3) + SECOND)
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 1})
        self.assertEqual(at_end.status, 'ended')
        self.assertEqual(almost.status, 'published')
        self.assertEqual(self.run_job(NOW + SECOND), {**ZEROS, 'ended': 1})
        self.assertEqual(almost.status, 'ended')

    def test_drafts_and_cancelled_events_are_never_ended_by_the_clock(self):
        draft = self.add_event(NOW - timedelta(days=2), status='draft')
        cancelled = self.add_event(NOW - timedelta(days=2),
                                   status='cancelled')
        done = self.add_event(NOW - timedelta(days=2), status='ended')
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(draft.status, 'draft')
        self.assertEqual(cancelled.status, 'cancelled')
        self.assertEqual(done.status, 'ended')

    def test_ending_an_event_sends_no_notice_and_keeps_its_answers(self):
        event = self.add_event(NOW - timedelta(hours=5))
        rsvp = self.add_rsvp(event, self.guests[0])
        self.run_job()
        self.assertEqual(rsvp.status, 'going')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Notice)), 0)


class WaitlistTests(JobCase):
    def test_places_go_to_the_queue_in_order_and_only_up_to_the_free_ones(
            self):
        event = self.add_event(capacity=3)
        self.add_rsvp(event, self.guests[0])
        late, early, tied_low, tied_high = self.guests[1:5]
        self.add_rsvp(event, late, 'waitlist', NOW + 3 * SECOND)
        self.add_rsvp(event, tied_low, 'waitlist', NOW + SECOND)
        self.add_rsvp(event, tied_high, 'waitlist', NOW + SECOND)
        self.add_rsvp(event, early, 'waitlist', NOW)
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 2})
        self.assertEqual(self.going_ids(event), {
            self.guests[0].id, early.id, tied_low.id})
        promoted = self.notices('event_waitlist_promoted')
        self.assertEqual([notice.user_id for notice in promoted],
                         [early.id, tied_low.id])

    def test_a_tie_in_queued_at_goes_by_rsvp_id(self):
        event = self.add_event(capacity=1)
        first = self.add_rsvp(event, self.guests[0], 'waitlist', NOW)
        self.add_rsvp(event, self.guests[1], 'waitlist', NOW)
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 1})
        self.assertEqual(first.status, 'going')

    def test_a_second_run_promotes_and_notifies_nobody_again(self):
        event = self.add_event(capacity=3)
        self.add_rsvp(event, self.guests[0])
        self.add_waiting(event, self.guests[1:5])
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 2})
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 2)

    def test_a_place_that_frees_up_later_goes_to_the_next_in_line(self):
        event = self.add_event(capacity=2)
        leaving = self.add_rsvp(event, self.guests[0])
        self.add_rsvp(event, self.guests[1])
        first, second = self.add_waiting(event, self.guests[2:4])
        self.assertEqual(self.run_job(), ZEROS)
        leaving.status = 'not_going'
        db.session.commit()
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 1})
        self.assertEqual(first.status, 'going')
        self.assertEqual(second.status, 'waitlist')
        self.assertEqual(self.run_job(), ZEROS)

    def test_an_event_without_a_capacity_takes_everyone_waiting(self):
        event = self.add_event(capacity=None)
        self.add_waiting(event, self.guests[:3])
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 3})
        self.assertEqual(self.going_ids(event),
                         {guest.id for guest in self.guests[:3]})

    def test_a_full_event_promotes_nobody(self):
        event = self.add_event(capacity=2)
        self.add_rsvp(event, self.guests[0])
        self.add_rsvp(event, self.guests[1])
        waiting = self.add_waiting(event, self.guests[2:4])
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual({rsvp.status for rsvp in waiting}, {'waitlist'})
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_an_event_that_ended_is_not_promoted_into(self):
        gone = self.add_event(NOW - timedelta(hours=5), capacity=3)
        self.add_rsvp(gone, self.guests[0])
        waiting = self.add_waiting(gone, self.guests[1:3])
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 1})
        self.assertEqual(gone.status, 'ended')
        self.assertEqual({rsvp.status for rsvp in waiting}, {'waitlist'})
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_only_published_events_are_promoted_into(self):
        for status in ('draft', 'cancelled', 'ended'):
            event = self.add_event(status=status, capacity=3)
            waiting = self.add_waiting(event, self.guests[:2])
            with self.subTest(status=status):
                self.assertEqual(self.run_job(), ZEROS)
                self.assertEqual({rsvp.status for rsvp in waiting},
                                 {'waitlist'})
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_each_event_keeps_its_own_queue_and_places(self):
        first = self.add_event(capacity=2)
        second = self.add_event(capacity=1)
        self.add_rsvp(first, self.guests[0])
        self.add_waiting(first, self.guests[1:3])
        self.add_waiting(second, self.guests[1:3])
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 2})
        self.assertEqual(self.going_ids(first),
                         {self.guests[0].id, self.guests[1].id})
        self.assertEqual(self.going_ids(second), {self.guests[1].id})

    def test_a_run_that_saw_a_stale_waitlist_promotes_nobody_again(self):
        event = self.add_event(capacity=2)
        self.add_rsvp(event, self.guests[0])
        self.add_waiting(event, self.guests[1:2])
        stale = jobs.waitlisted_event_ids(NOW)
        self.assertEqual(stale, [event.id])
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 1})
        self.add_waiting(event, self.guests[2:3])
        with mock.patch.object(jobs, 'waitlisted_event_ids',
                               return_value=stale):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 1)

    def test_an_event_cancelled_after_the_read_is_left_alone(self):
        event = self.add_event(capacity=2)
        waiting = self.add_waiting(event, self.guests[:1])
        stale = jobs.waitlisted_event_ids(NOW)
        event.status = 'cancelled'
        db.session.commit()
        with mock.patch.object(jobs, 'waitlisted_event_ids',
                               return_value=stale):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(waiting[0].status, 'waitlist')
        self.assertEqual(self.notices('event_waitlist_promoted'), [])

    def test_a_listed_event_that_was_deleted_is_skipped(self):
        with mock.patch.object(jobs, 'waitlisted_event_ids',
                               return_value=[999]):
            self.assertEqual(self.run_job(), ZEROS)


class ReminderTests(JobCase):
    def reminded_users(self):
        return set(db.session.scalars(
            sa.select(EventRsvp.user_id)
            .where(EventRsvp.reminded_at.is_not(None))))

    def test_a_going_guest_is_reminded_once_with_the_event_details(self):
        event = self.add_event(NOW + timedelta(hours=10))
        rsvp = self.add_rsvp(event, self.guests[0])
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        self.assertEqual(rsvp.reminded_at, NOW)
        self.assertEqual(self.run_job(), ZEROS)
        notices = self.notices('event_reminder')
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].user_id, self.guests[0].id)
        self.assertEqual(json.loads(notices[0].data_json), {
            'event_id': event.id, 'title': 'Rooftop meetup',
            'starts_at': event.starts_at.isoformat()})

    def test_every_going_guest_gets_one_reminder(self):
        event = self.add_event(NOW + timedelta(hours=6))
        for guest in self.guests[:4]:
            self.add_rsvp(event, guest)
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 4})
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(
            sorted(notice.user_id
                   for notice in self.notices('event_reminder')),
            sorted(guest.id for guest in self.guests[:4]))

    def test_the_window_edges(self):
        cases = {
            'exactly 24 h before': (DAY, True),
            'a second before the window': (DAY + SECOND, False),
            'a second inside the window': (DAY - SECOND, True),
            'a second before the start': (SECOND, True),
            'exactly the start': (timedelta(0), False),
            'a second after the start': (-SECOND, False),
        }
        guests = {}
        for name, (offset, _) in cases.items():
            guests[name] = self.add_user(name.replace(' ', '-'))
            self.add_rsvp(self.add_event(NOW + offset), guests[name])
        expected = {guests[name].id for name, (_, due) in cases.items()
                    if due}
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 3})
        self.assertEqual(self.reminded_users(), expected)

    def test_a_guest_is_reminded_when_the_window_opens(self):
        event = self.add_event(NOW + DAY + timedelta(hours=1))
        self.add_rsvp(event, self.guests[0])
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(self.run_job(NOW + timedelta(minutes=59)), ZEROS)
        self.assertEqual(self.run_job(NOW + timedelta(hours=1)),
                         {**ZEROS, 'reminders': 1})
        self.assertEqual(self.run_job(NOW + timedelta(hours=2)), ZEROS)
        self.assertEqual(len(self.notices('event_reminder')), 1)

    def test_nobody_is_reminded_once_the_event_has_started(self):
        event = self.add_event(NOW + timedelta(hours=2))
        self.add_rsvp(event, self.guests[0])
        self.assertEqual(self.run_job(NOW + timedelta(hours=2)), ZEROS)
        self.assertEqual(self.run_job(NOW + timedelta(hours=2, seconds=1)),
                         ZEROS)
        self.assertEqual(self.notices('event_reminder'), [])

    def test_only_going_guests_are_reminded(self):
        event = self.add_event(NOW + timedelta(hours=10), capacity=1)
        going = self.add_rsvp(event, self.guests[0])
        self.add_rsvp(event, self.guests[1], 'maybe')
        self.add_rsvp(event, self.guests[2], 'not_going')
        self.add_rsvp(event, self.guests[3], 'waitlist', NOW)
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        self.assertEqual(self.reminded_users(), {going.user_id})
        self.assertEqual(self.run_job(), ZEROS)

    def test_only_published_events_send_reminders(self):
        for status in ('draft', 'cancelled', 'ended'):
            event = self.add_event(NOW + timedelta(hours=10), status=status)
            self.add_rsvp(event, self.add_user(status))
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(self.reminded_users(), set())
        self.assertEqual(self.notices('event_reminder'), [])

    def test_an_event_that_ends_in_this_run_sends_no_reminder(self):
        event = self.add_event(NOW - timedelta(hours=4))
        self.add_rsvp(event, self.guests[0])
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 1})
        self.assertEqual(self.notices('event_reminder'), [])

    def test_a_guest_promoted_inside_the_window_is_reminded_once(self):
        event = self.add_event(NOW + timedelta(hours=10), capacity=1)
        self.add_waiting(event, self.guests[:2])
        self.assertEqual(self.run_job(), {**ZEROS, 'promoted': 1,
                                          'reminders': 1})
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(
            [notice.user_id for notice in self.notices('event_reminder')],
            [self.guests[0].id])

    def test_a_run_that_saw_stale_rows_sends_nothing_again(self):
        event = self.add_event(NOW + timedelta(hours=10))
        self.add_rsvp(event, self.guests[0])
        stale = jobs.due_reminders(NOW)
        self.assertEqual(len(stale), 1)
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        with mock.patch.object(jobs, 'due_reminders', return_value=stale):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(len(self.notices('event_reminder')), 1)

    def test_a_guest_who_changed_the_answer_after_the_read_is_left_alone(
            self):
        event = self.add_event(NOW + timedelta(hours=10))
        rsvp = self.add_rsvp(event, self.guests[0])
        stale = jobs.due_reminders(NOW)
        rsvp.status = 'not_going'
        db.session.commit()
        with mock.patch.object(jobs, 'due_reminders', return_value=stale):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertIsNone(rsvp.reminded_at)
        self.assertEqual(self.notices('event_reminder'), [])

    def test_an_event_cancelled_or_moved_after_the_read_is_left_alone(self):
        cancelled = self.add_event(NOW + timedelta(hours=10))
        moved = self.add_event(NOW + timedelta(hours=10))
        rsvps = [self.add_rsvp(cancelled, self.guests[0]),
                 self.add_rsvp(moved, self.guests[1])]
        stale = jobs.due_reminders(NOW)
        self.assertEqual(len(stale), 2)
        cancelled.status = 'cancelled'
        moved.starts_at = NOW + timedelta(days=5)
        moved.ends_at = moved.starts_at + timedelta(hours=3)
        db.session.commit()
        with mock.patch.object(jobs, 'due_reminders', return_value=stale):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual([rsvp.reminded_at for rsvp in rsvps], [None, None])
        self.assertEqual(self.notices('event_reminder'), [])

    def test_a_listed_event_that_was_deleted_is_skipped(self):
        with mock.patch.object(jobs, 'due_reminders',
                               return_value=[(1, 999, self.guests[0].id)]):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(self.notices('event_reminder'), [])

    def change_before_lock(self, event, **values):
        """Patch lock_event so `values` land on the event row after the job
        has read its due list and before it takes the lock, the way a host's
        request does between the two."""
        event_id = event.id
        real = service.lock_event

        def write_then_lock(loaded):
            db.session.execute(
                sa.update(Event).where(Event.id == event_id).values(**values)
                .execution_options(synchronize_session=False))
            return real(loaded)

        return mock.patch.object(service, 'lock_event',
                                 side_effect=write_then_lock)

    def test_a_start_moved_out_of_the_window_before_the_lock_sends_nothing(
            self):
        event = self.add_event(NOW + timedelta(hours=10))
        rsvp = self.add_rsvp(event, self.guests[0])
        moved = NOW + timedelta(days=3)
        with self.change_before_lock(
                event, starts_at=moved,
                ends_at=moved + timedelta(hours=3)) as lock, \
                mock.patch.object(jobs, 'stamp_reminder',
                                  wraps=jobs.stamp_reminder) as stamp:
            self.assertEqual(self.run_job(), ZEROS)
        lock.assert_called_once()
        stamp.assert_not_called()
        self.assertIsNone(rsvp.reminded_at)
        self.assertEqual(self.notices('event_reminder'), [])
        self.assertEqual(self.run_job(NOW + timedelta(days=2)),
                         {**ZEROS, 'reminders': 1})

    def test_an_event_cancelled_before_the_lock_sends_nothing(self):
        event = self.add_event(NOW + timedelta(hours=10))
        rsvp = self.add_rsvp(event, self.guests[0])
        with self.change_before_lock(
                event, status='cancelled', cancelled_at=NOW) as lock, \
                mock.patch.object(jobs, 'stamp_reminder',
                                  wraps=jobs.stamp_reminder) as stamp:
            self.assertEqual(self.run_job(), ZEROS)
        lock.assert_called_once()
        stamp.assert_not_called()
        self.assertEqual(event.status, 'cancelled')
        self.assertIsNone(rsvp.reminded_at)
        self.assertEqual(self.notices('event_reminder'), [])

    def test_the_notice_carries_the_locked_events_title_and_start(self):
        event = self.add_event(NOW + timedelta(hours=10))
        self.add_rsvp(event, self.guests[0])
        moved = NOW + timedelta(hours=12)
        with self.change_before_lock(
                event, title='Moved to the cellar', starts_at=moved,
                ends_at=moved + timedelta(hours=3)):
            self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        notices = self.notices('event_reminder')
        self.assertEqual(len(notices), 1)
        self.assertEqual(json.loads(notices[0].data_json), {
            'event_id': event.id, 'title': 'Moved to the cellar',
            'starts_at': moved.isoformat()})

    def test_each_event_is_locked_once_in_id_order(self):
        first = self.add_event(NOW + timedelta(hours=10))
        second = self.add_event(NOW + timedelta(hours=11))
        self.add_rsvp(second, self.guests[0])
        self.add_rsvp(first, self.guests[1])
        self.add_rsvp(second, self.guests[2])
        locked = []
        real = service.lock_event

        def record(loaded):
            locked.append(loaded.id)
            return real(loaded)

        with mock.patch.object(service, 'lock_event', side_effect=record):
            self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 3})
        self.assertEqual(locked, [first.id, second.id])
        self.assertEqual(len(self.notices('event_reminder')), 3)


class RearmTests(JobCase):
    """An edit of the start goes through the service, which clears
    reminded_at, so these use the real clock the service validates against."""

    def setUp(self):
        super().setUp()
        self.base = utcnow()
        self.event = self.add_event(self.base + timedelta(hours=20))
        self.rsvp = self.add_rsvp(self.event, self.guests[0])

    def run_job(self, now=None):
        return jobs.run_events_job(self.base if now is None else now)

    def move_start(self, start):
        service.update_event(self.host, self.event, {
            'date': start.strftime('%Y-%m-%d'),
            'start_time': start.strftime('%H:%M')})

    def test_an_edit_of_the_start_sends_the_reminder_again(self):
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        self.assertEqual(self.run_job(), ZEROS)
        self.move_start(self.base + timedelta(hours=22))
        self.assertIsNone(self.rsvp.reminded_at)
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        self.assertEqual(self.run_job(), ZEROS)
        notices = self.notices('event_reminder')
        self.assertEqual(len(notices), 2)
        self.assertEqual(json.loads(notices[1].data_json)['starts_at'],
                         self.event.starts_at.isoformat())

    def test_an_edit_that_leaves_the_start_alone_does_not(self):
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        service.update_event(self.host, self.event, {'title': 'New title'})
        self.assertIsNotNone(self.rsvp.reminded_at)
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(len(self.notices('event_reminder')), 1)

    def test_a_start_moved_out_of_the_window_waits_for_the_new_window(self):
        self.assertEqual(self.run_job(), {**ZEROS, 'reminders': 1})
        self.move_start(self.base + timedelta(days=3))
        self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(self.run_job(self.base + timedelta(days=2)),
                         {**ZEROS, 'reminders': 1})
        self.assertEqual(len(self.notices('event_reminder')), 2)


class OneRunTests(JobCase):
    def test_repeated_and_stale_runs_do_each_thing_once(self):
        past = self.add_event(NOW - timedelta(hours=5))
        self.add_rsvp(past, self.guests[0])
        full = self.add_event(capacity=3)
        self.add_rsvp(full, self.guests[0])
        self.add_waiting(full, self.guests[1:5])
        soon = self.add_event(NOW + timedelta(hours=8))
        for guest in self.guests[:3]:
            self.add_rsvp(soon, guest)
        stale_ids = jobs.waitlisted_event_ids(NOW)
        stale_due = jobs.due_reminders(NOW)
        self.assertEqual(self.run_job(), {
            'ended': 1, 'promoted': 2, 'reminders': 3})
        self.assertEqual(self.run_job(), ZEROS)
        with mock.patch.object(jobs, 'waitlisted_event_ids',
                               return_value=stale_ids), \
                mock.patch.object(jobs, 'due_reminders',
                                  return_value=stale_due):
            self.assertEqual(self.run_job(), ZEROS)
        self.assertEqual(past.status, 'ended')
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 2)
        self.assertEqual(len(self.notices('event_reminder')), 3)

    def test_the_run_commits_once_at_the_end(self):
        past = self.add_event(NOW - timedelta(hours=5))
        waiting = self.add_event(capacity=2)
        self.add_waiting(waiting, self.guests[:2])
        soon = self.add_event(NOW + timedelta(hours=8))
        self.add_rsvp(soon, self.guests[2])
        with mock.patch.object(db.session, 'commit',
                               wraps=db.session.commit) as commit:
            self.assertEqual(self.run_job(), {
                'ended': 1, 'promoted': 2, 'reminders': 1})
        commit.assert_called_once_with()
        self.assertEqual(past.status, 'ended')

    def test_a_failed_run_changes_nothing(self):
        event = self.add_event(NOW - timedelta(hours=5))
        soon = self.add_event(NOW + timedelta(hours=8))
        self.add_rsvp(soon, self.guests[0])
        with mock.patch.object(jobs, 'send_reminders',
                               side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_job()
        self.assertEqual(event.status, 'published')
        self.assertEqual(self.notices('event_reminder'), [])
        self.assertEqual(self.run_job(), {**ZEROS, 'ended': 1,
                                          'reminders': 1})

    def test_now_defaults_to_the_current_time(self):
        now = utcnow()
        event = self.add_event(now - timedelta(hours=5))
        soon = self.add_event(now + timedelta(hours=5))
        rsvp = self.add_rsvp(soon, self.guests[0])
        self.assertEqual(jobs.run_events_job(),
                         {**ZEROS, 'ended': 1, 'reminders': 1})
        self.assertEqual(event.status, 'ended')
        self.assertLess(utcnow() - rsvp.reminded_at, timedelta(minutes=1))


class CommandTests(JobCase):
    def test_the_command_runs_the_job_and_prints_the_counts(self):
        now = utcnow()
        past = self.add_event(now - timedelta(hours=5))
        self.add_rsvp(past, self.guests[0])
        soon = self.add_event(now + timedelta(hours=5), capacity=1)
        self.add_rsvp(soon, self.guests[0])
        self.add_waiting(soon, self.guests[1:2], start=now)
        open_event = self.add_event(now + timedelta(days=3), capacity=2)
        self.add_rsvp(open_event, self.guests[2])
        self.add_waiting(open_event, self.guests[3:4], start=now)
        runner = self.app.test_cli_runner()
        first = runner.invoke(args=['events-job'])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(first.output.splitlines(), [
            'ended: 1', 'promoted: 1', 'reminders: 1'])
        second = runner.invoke(args=['events-job'])
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(second.output.splitlines(), [
            'ended: 0', 'promoted: 0', 'reminders: 0'])
        self.assertEqual(len(self.notices('event_waitlist_promoted')), 1)
        self.assertEqual(len(self.notices('event_reminder')), 1)


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        started = mock.patch.object(jobs, '_scheduler_started', False)
        started.start()
        self.addCleanup(started.stop)

    def live_app(self, interval=300):
        app = create_app(TestConfig)
        app.config.update(TESTING=False, EVENTS_JOB_SECONDS=interval)
        return app


class StartSchedulerTests(SchedulerCase):
    def test_create_app_under_testing_starts_nothing(self):
        with mock.patch('app.events.jobs.Thread') as thread:
            create_app(TestConfig)
        thread.assert_not_called()

    def test_create_app_hands_the_app_to_start_events_scheduler(self):
        with mock.patch('app.events.jobs.start_events_scheduler') as start:
            app = create_app(TestConfig)
        start.assert_called_once_with(app)

    def test_nothing_starts_under_testing(self):
        self.app.config['EVENTS_JOB_SECONDS'] = 300
        with mock.patch('app.events.jobs.Thread') as thread:
            self.assertIsNone(jobs.start_events_scheduler(self.app))
        thread.assert_not_called()

    def test_nothing_starts_with_an_interval_of_zero_or_less(self):
        for interval in (0, -1):
            with self.subTest(interval=interval):
                with mock.patch('app.events.jobs.Thread') as thread:
                    result = jobs.start_events_scheduler(
                        self.live_app(interval))
                self.assertIsNone(result)
                thread.assert_not_called()

    def test_a_daemon_thread_runs_the_job_at_the_configured_interval(self):
        app = self.live_app(30)
        with mock.patch('app.events.jobs.Thread') as thread:
            result = jobs.start_events_scheduler(app)
        thread.assert_called_once()
        kwargs = thread.call_args.kwargs
        self.assertIs(kwargs['target'], jobs.events_loop)
        self.assertTrue(kwargs['daemon'])
        loop_app, interval, stop = kwargs['args']
        self.assertIs(loop_app, app)
        self.assertEqual(interval, 30)
        self.assertIsInstance(stop, threading.Event)
        thread.return_value.start.assert_called_once_with()
        self.assertIs(result, thread.return_value)

    def test_a_second_start_in_the_same_process_does_nothing(self):
        with mock.patch('app.events.jobs.Thread') as thread:
            self.assertIsNotNone(jobs.start_events_scheduler(self.live_app()))
            self.assertIsNone(jobs.start_events_scheduler(self.live_app()))
            self.assertIsNone(jobs.start_events_scheduler(self.live_app()))
        thread.assert_called_once()

    def test_the_moderation_guard_does_not_stop_this_scheduler(self):
        with mock.patch.object(sweep, '_scheduler_started', True):
            with mock.patch('app.events.jobs.Thread') as thread:
                result = jobs.start_events_scheduler(self.live_app())
        self.assertIs(result, thread.return_value)

    def test_this_guard_does_not_stop_the_moderation_scheduler(self):
        with mock.patch.object(sweep, '_scheduler_started', False):
            with mock.patch('app.events.jobs.Thread'):
                jobs.start_events_scheduler(self.live_app())
            app = self.live_app()
            app.config['MODERATION_SWEEP_SECONDS'] = 900
            with mock.patch('app.moderation.sweep.Thread') as thread:
                result = sweep.start_scheduler(app)
        self.assertIs(result, thread.return_value)

    def test_a_thread_that_fails_to_start_does_not_claim_the_process(self):
        app = self.live_app()
        with mock.patch('app.events.jobs.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                jobs.start_events_scheduler(app)
            thread.return_value.start.side_effect = None
            self.assertIsNotNone(jobs.start_events_scheduler(app))


class ScriptedStop:
    """A stop event that lets the loop wait `rounds` times, then stops it."""

    def __init__(self, calls, rounds):
        self.calls = calls
        self.rounds = rounds

    def wait(self, interval):
        self.calls.append(('wait', interval))
        self.rounds -= 1
        return self.rounds < 0


class EventsLoopTests(SchedulerCase):
    def test_it_sleeps_first_and_runs_inside_an_app_context(self):
        calls = []

        def fake_job():
            calls.append(('job', has_app_context()))

        with mock.patch.object(jobs, 'run_events_job',
                               side_effect=fake_job):
            jobs.events_loop(self.app, 7, ScriptedStop(calls, 2))
        self.assertEqual(calls, [('wait', 7), ('job', True), ('wait', 7),
                                 ('job', True), ('wait', 7)])

    def test_it_never_runs_once_stopped(self):
        stop = threading.Event()
        stop.set()
        with mock.patch.object(jobs, 'run_events_job') as fake:
            jobs.events_loop(self.app, 60, stop)
        fake.assert_not_called()

    def test_a_failed_run_is_logged_by_class_name_and_the_loop_goes_on(self):
        outcomes = [RuntimeError('secret detail'), {}]

        def fake_job():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(jobs, 'run_events_job',
                               side_effect=fake_job) as fake:
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                jobs.events_loop(self.app, 1, ScriptedStop([], 2))
        self.assertEqual(fake.call_count, 2)
        output = '\n'.join(logs.output)
        self.assertIn('RuntimeError', output)
        self.assertNotIn('secret detail', output)
        self.assertNotIn('Traceback', output)


if __name__ == '__main__':
    unittest.main(verbosity=2)
