"""STO-7 (D-119): the fixture's standby flush wait keeps one budget."""
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.dict(os.environ,PROVISIOND_HARNESS_ROOT=str(Path.cwd()/'target/flush-test'),
                PROVISIOND_HARNESS_UNIT='flush-test.service'):
    import harness


class Clock:
    def __init__(self):self.now=0.0
    def monotonic(self):return self.now
    def sleep(self,seconds):self.now+=seconds


def wait(caught_up_at):
    """The first observation and the message each take 12 seconds of fixture time."""
    clock=Clock()
    def sql(statement,node='primary',timeout=12):
        if 'pg_stat_replication' in statement or 'emit_message' in statement:
            clock.now+=12 if clock.now<24 else 0
        return 't' if clock.now>=caught_up_at else 'f'
    h=SimpleNamespace(sql=sql)
    with patch.object(harness,'time',clock):
        return harness.Harness.wait_for_standby_flush(h,target='0/1')


class StandbyFlush(unittest.TestCase):
    def test_catch_up_after_the_budget_fails(self):
        with self.assertRaises(AssertionError):
            wait(caught_up_at=25)

    def test_catch_up_inside_the_budget_passes(self):
        self.assertEqual(wait(caught_up_at=12),'0/1')


if __name__=='__main__':unittest.main()
