"""D-119: the check_message arms order events by when they happened (`at_ns`), not by when the
probe printed them."""
import os
from pathlib import Path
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


if __name__ == '__main__':
    unittest.main()
