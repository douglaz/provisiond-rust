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


def wait(costs,caught_up_at,target='0/1',later=0.0,launch=0.0,reap=0.0,refused=()):
    """Statement n takes costs[n] seconds of fixture time, later ones `later`. A statement given
    less time than it needs times out, as psql under subprocess.run does: `launch` seconds pass
    before its timeout starts and `reap` after it kills the child. Statements whose index is in
    `refused` exit nonzero. Returns the result or the AssertionError, the start time of every
    statement, and the time at return."""
    clock=Clock();started=[]
    def sql(statement,node='primary',timeout=12):
        cost=costs[len(started)] if len(started)<len(costs) else later
        started.append(clock.now)
        clock.now+=launch
        if cost>timeout:
            clock.now+=timeout+reap
            raise subprocess.TimeoutExpired('psql',timeout)
        clock.now+=cost
        if len(started)-1 in refused:
            raise harness.CommandFailure(['psql','-p','5432'],SimpleNamespace(returncode=2,stderr='connection to server refused'))
        if 'pg_current_wal_flush_lsn' in statement:return '0/2'
        return 't' if clock.now>=caught_up_at else 'f'
    def within(work,seconds):
        # The wait's own thread stops waiting at `seconds`; launch, reap and a late
        # reply stay on the worker.
        start=clock.now
        try:
            result=work();error=None
        except Exception as e:
            result,error=None,e
        if clock.now-start>seconds:
            clock.now=start+seconds
            raise subprocess.TimeoutExpired('psql',seconds)
        if error:raise error
        return result
    with patch.object(harness,'time',clock),patch.object(harness,'within',within,create=True):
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

    def test_launch_and_reap_stay_inside_the_deadline(self):
        # Launching a psql and reaping it after its timeout take time outside that timeout,
        # here more than any fixed margin the wait might reserve.
        self.outcome(None,[12,12],caught_up_at=25,launch=.1,reap=.7)

    def test_a_late_reply_is_not_an_observation(self):
        # The observation that would succeed finishes only after the deadline.
        self.outcome(None,[12,7.95],caught_up_at=19.9,launch=.1)

    def test_a_refused_message_and_observation_keep_polling(self):
        # The first observation and the message exit nonzero; the standby then catches up.
        self.outcome('0/1',[1,1],caught_up_at=3,later=.5,refused=(0,1))


if __name__=='__main__':unittest.main()
