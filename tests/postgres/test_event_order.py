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


if __name__ == '__main__':
    unittest.main()
