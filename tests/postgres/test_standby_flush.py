"""STO-7 (D-119): the fixture's standby flush wait keeps one deadline."""
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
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


def wait(costs,caught_up_at,target='0/1',later=0.0,launch=0.0,refused=()):
    """Statement n takes costs[n] seconds of fixture time, later ones `later`, after `launch`
    seconds of starting psql. The fake follows `within`'s contract: a statement starts only
    when its launch ends before the deadline, and the wait stops waiting at the deadline.
    Statements whose index is in `refused` exit nonzero. Returns the result or the
    AssertionError, the start time of every statement, and the time at return."""
    clock=Clock();started=[];asked=[0]
    def sql(statement,node='primary',end=None):
        cost=costs[asked[0]] if asked[0]<len(costs) else later
        asked[0]+=1
        if clock.now+launch>=end:
            clock.now=end
            raise subprocess.TimeoutExpired('psql',0)
        clock.now+=launch
        started.append(clock.now)
        if clock.now+cost>end:
            clock.now=end
            raise subprocess.TimeoutExpired('psql',0)
        clock.now+=cost
        if len(started)-1 in refused:
            raise harness.CommandFailure(['psql','-p','5432'],SimpleNamespace(returncode=2,stderr='connection to server refused'))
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

    def test_launch_stays_inside_the_deadline(self):
        self.outcome(None,[12,12],caught_up_at=25,launch=.7)

    def test_a_late_reply_is_not_an_observation(self):
        # The observation that would succeed finishes only after the deadline.
        self.outcome(None,[12,7.95],caught_up_at=19.9,launch=.1)

    def test_a_refused_message_and_observation_keep_polling(self):
        # The first observation and the message exit nonzero; the standby then catches up.
        self.outcome('0/1',[1,1],caught_up_at=3,later=.5,refused=(0,1))


class Within(unittest.TestCase):
    """The real `within`, with real children; only thread start and launch are slowed."""
    def setUp(self):
        Path('target').mkdir(exist_ok=True)
        self.record=Path(tempfile.mkdtemp(dir='target'))/'statement'
        self.workers=[]
        self.addCleanup(harness.reap,self.workers)

    def run_within(self,script,seconds):
        end=time.monotonic()+seconds
        try:
            return harness.within(['sh','-c',script],'SELECT 1',os.environ,end,self.workers),end
        except subprocess.TimeoutExpired:
            return None,end

    def test_a_result_inside_the_deadline_is_returned(self):
        result,_=self.run_within('cat',5)
        self.assertEqual((result.returncode,result.stdout),(0,'SELECT 1'))

    def test_starting_the_worker_counts_against_the_deadline(self):
        joined=[]
        class SlowStart(threading.Thread):
            def start(self):
                time.sleep(.2)
                super().start()
            def join(self,timeout=None):
                joined.append(timeout)
                super().join(timeout)
        with patch.object(harness.threading,'Thread',SlowStart):
            result,_=self.run_within(f'cat > {self.record}',.1)
        self.assertIsNone(result)
        # The 0.2 s start used up the 0.1 s budget: the wait joins for nothing more.
        self.assertEqual(joined,[0])

    def test_no_statement_starts_after_the_deadline(self):
        real,children=subprocess.Popen,[]
        def stalled(*args,**kwargs):
            time.sleep(.5)
            children.append(real(*args,**kwargs))
            return children[-1]
        with patch.object(harness.subprocess,'Popen',stalled):
            result,end=self.run_within(f'cat > {self.record}',.2)
            returned=time.monotonic()
            harness.reap(self.workers)
        self.assertIsNone(result)
        self.assertLess(returned-end,.2)
        # The child launched after the deadline was killed and reaped without its statement.
        self.assertEqual([c.returncode for c in children],[-9])
        self.assertFalse(self.record.exists() and self.record.read_text(),'statement started after the deadline')

    def test_a_statement_running_at_the_deadline_is_killed_and_reaped(self):
        children=[]
        real=subprocess.Popen
        def launch(*args,**kwargs):
            children.append(real(*args,**kwargs))
            return children[-1]
        with patch.object(harness.subprocess,'Popen',launch):
            result,end=self.run_within(f'cat > {self.record}; exec sleep 30',.5)
            returned=time.monotonic()
            harness.reap(self.workers)
        self.assertIsNone(result)
        self.assertLess(returned-end,.2)
        self.assertEqual(self.record.read_text(),'SELECT 1')
        self.assertEqual([c.returncode for c in children],[-9])


if __name__=='__main__':unittest.main()
