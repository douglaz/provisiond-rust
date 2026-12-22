"""D-119: the check_message arms order events by when they happened (`at_ns`), not by when the
probe printed them."""
import os
from pathlib import Path
import queue
import unittest
from unittest.mock import patch

with patch.dict(os.environ, PROVISIOND_HARNESS_ROOT=str(Path.cwd()/'target/order-test'),
                PROVISIOND_HARNESS_UNIT='order-test.service'):
    import corrections


def event(name, at_ns):
    return {'event': name, 'at_ns': at_ns}


class Order(unittest.TestCase):
    def test_events_printed_out_of_order_keep_the_order_they_happened_in(self):
        finished, failed, discarded = event('check_message_finished', 1), event('check_failed', 2), \
            event('destination_discarded', 3)
        printed = [failed, discarded, finished]
        self.assertTrue(corrections.ordered(finished, failed, discarded))
        self.assertEqual([e['event'] for e in corrections.by_time(printed, 'check_message_finished', 'check_failed')],
                         ['check_message_finished', 'check_failed'])

    def test_events_that_happened_out_of_order_are_refused(self):
        finished, failed = event('check_message_finished', 2), event('check_failed', 1)
        self.assertFalse(corrections.ordered(finished, failed))
        self.assertEqual([e['event'] for e in corrections.by_time([finished, failed], 'check_message_finished',
                                                                  'check_failed')],
                         ['check_failed', 'check_message_finished'])


class Printed:
    """A probe whose output printed `events` in this order."""
    def __init__(self, *events):
        self.events, self.queue = list(events), queue.Queue()
        for e in events:
            self.queue.put(e)


def writer(name, at_ns):
    return dict(event(name, at_ns), kind='admission')


class Hold(unittest.TestCase):
    def test_a_refusal_printed_before_the_hold_is_kept(self):
        # The writer stamped the hold, then was descheduled before handing it over, while the
        # checkout's refusal at its bound was printed.
        refused = {'event': 'result', 'command': 'tx_begin', 'ok': False}
        p = Printed(refused, writer('check_message_queue_held', 1))
        self.assertEqual(corrections.held(p, 'check_message_queue_held'), refused)

    def test_a_pass_printed_before_the_hold_is_refused(self):
        p = Printed({'event': 'result', 'command': 'tx_begin', 'ok': True}, writer('check_message_queue_held', 1))
        with self.assertRaises(AssertionError):
            corrections.held(p, 'check_message_queue_held')

    def test_the_hold_came_after_the_writer_started_and_before_it_queued(self):
        names = ('check_message_started', 'check_message_queue_held', 'check_message_queued', 'check_message_finished')
        corrections.hold_before_queue(Printed(*(writer(n, t) for t, n in enumerate(names))))
        inverted = dict(zip(names, (1, 4, 3, 5)))
        with self.assertRaises(AssertionError):
            corrections.hold_before_queue(Printed(*(writer(n, t) for n, t in inverted.items())))


class Decided(unittest.TestCase):
    """CNF-389: a refused checkout counts only when it reached its bound during the hold."""
    names = ('check_message_started', 'check_message_queue_held', 'check_message_queued', 'check_message_finished')

    def decided(self, *results):
        return Printed(*results, *(writer(n, t) for n, t in zip(self.names, (10, 20, 30, 40))))

    @staticmethod
    def refusal(error, elapsed_ms, at_ns):
        return {'event': 'result', 'command': 'tx_begin', 'ok': False, 'error': error, 'elapsed_ms': elapsed_ms,
                'at_ns': at_ns}

    def test_an_unrelated_error_at_the_bound_during_the_hold_is_refused(self):
        # Only the error is wrong: the time and the stamp would pass.
        refused = self.refusal('driver failed', corrections.CHECKOUT_MS, 25)
        with self.assertRaises(AssertionError):
            corrections.decided_in_hold(self.decided(refused), refused)

    def test_a_deadline_refusal_before_the_bound_during_the_hold_is_refused(self):
        # Only the time is wrong: the error and the stamp would pass.
        refused = self.refusal(corrections.CHECKOUT_DEADLINE, corrections.CHECKOUT_MS - 1, 25)
        with self.assertRaises(AssertionError):
            corrections.decided_in_hold(self.decided(refused), refused)

    def test_a_deadline_refusal_outside_the_hold_is_refused(self):
        for at_ns in (15, 35):
            refused = self.refusal(corrections.CHECKOUT_DEADLINE, corrections.CHECKOUT_MS, at_ns)
            with self.subTest(at_ns=at_ns), self.assertRaises(AssertionError):
                corrections.decided_in_hold(self.decided(refused), refused)

    def test_a_deadline_refusal_during_the_hold_printed_first_is_kept(self):
        refused = self.refusal(corrections.CHECKOUT_DEADLINE, corrections.CHECKOUT_MS, 25)
        p = self.decided(refused)
        early = corrections.held(p, 'check_message_queue_held')
        self.assertEqual(early, refused)
        corrections.decided_in_hold(p, early)


if __name__ == '__main__':
    unittest.main()
