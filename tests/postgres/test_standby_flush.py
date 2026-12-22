"""STO-7 (D-119): the fixture's standby flush wait keeps one deadline."""
import os
from pathlib import Path
import subprocess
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


def wait(costs,caught_up_at,target='0/1',later=0.0):
    """Statement n takes costs[n] seconds of fixture time, later ones `later`. A statement given
    less time than it needs times out, as psql under subprocess.run does. Returns the result or
    the AssertionError, the start time of every statement, and the time at return."""
    clock=Clock();started=[]
    def sql(statement,node='primary',timeout=12):
        cost=costs[len(started)] if len(started)<len(costs) else later
        started.append(clock.now)
        if cost>timeout:
            clock.now+=timeout
            raise subprocess.TimeoutExpired('psql',timeout)
        clock.now+=cost
        if 'pg_current_wal_flush_lsn' in statement:return '0/2'
        return 't' if clock.now>=caught_up_at else 'f'
    with patch.object(harness,'time',clock):
        try:
            result=harness.Harness.wait_for_standby_flush(SimpleNamespace(sql=sql),target=target)
        except AssertionError as error:
            result=error
    return result,started,clock.now


class StandbyFlush(unittest.TestCase):
    def outcome(self,expected,*args,**kwargs):
        result,started,now=wait(*args,**kwargs)
        # No statement starts at or after the deadline, and no pause runs past it.
        self.assertTrue(all(t<20 for t in started),started)
        self.assertLessEqual(now,20)
        if expected is None:
            self.assertIsInstance(result,AssertionError)
        else:
            self.assertEqual(result,expected)

    def test_catch_up_after_the_deadline_fails(self):
        # The first observation and the message each take 12 s.
        self.outcome(None,[12,12],caught_up_at=25)

    def test_catch_up_inside_the_deadline_passes(self):
        self.outcome('0/1',[12,12],caught_up_at=12)

    def test_sampling_counts_against_the_deadline(self):
        # Sampled by 12 s, the first observation runs out at 20 s: the wait fails, though
        # the standby would report the target at 26 s.
        self.outcome(None,[12,12,1],caught_up_at=26,target=None)

    def test_sampled_target_inside_the_deadline_passes(self):
        self.outcome('0/2',[12,1],caught_up_at=12,target=None)

    def test_polling_stops_at_the_deadline(self):
        self.outcome(None,[12,1],caught_up_at=25,later=.01)


if __name__=='__main__':unittest.main()
