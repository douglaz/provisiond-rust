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
    """The real `within` and `reap`, with real children, against `within`'s documented contract;
    only thread start, launch and the statement's write are slowed."""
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

    def launches(self,stall=0.0,release=None):
        """Patch the launch to stall `stall` seconds, or until `release` is set, and keep the
        children it starts."""
        real,children=subprocess.Popen,[]
        def launch(*args,**kwargs):
            if release is not None:
                release.wait(10)
            time.sleep(stall)
            children.append(real(*args,**kwargs))
            return children[-1]
        return patch.object(harness.subprocess,'Popen',launch),children

    def test_a_result_inside_the_deadline_is_returned(self):
        result,_=self.run_within('cat',5)
        self.assertEqual((result.returncode,result.stdout),(0,'SELECT 1'))

    def test_no_worker_starts_once_no_time_is_left(self):
        started=[]
        class Counted(threading.Thread):
            def start(self):
                started.append(self)
                super().start()
        with patch.object(harness.threading,'Thread',Counted):
            result,_=self.run_within(f'cat > {self.record}',0)
        self.assertIsNone(result)
        self.assertEqual((started,self.workers),([],[]))

    def test_no_worker_starts_when_construction_uses_the_time_left(self):
        # The clock passes the deadline while the worker is being built, before its start.
        started=[]
        class SlowBuild(threading.Thread):
            def __init__(self,*args,**kwargs):
                super().__init__(*args,**kwargs)
                time.sleep(.2)
            def start(self):
                started.append(self)
                super().start()
        with patch.object(harness.threading,'Thread',SlowBuild):
            result,_=self.run_within(f'cat > {self.record}',.1)
        self.assertIsNone(result)
        self.assertEqual((started,self.workers),([],[]))
        self.assertFalse(self.record.exists())

    def test_the_join_after_a_slow_start_is_only_the_time_left(self):
        # Starting a thread is scheduler latency; the wait joins for what is left after it.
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
        self.assertEqual(joined,[0])

    def test_a_write_decided_in_time_does_not_hold_the_wait(self):
        # The worker decides to write before the deadline, then is paused before its write.
        real,decided=os.write,[]
        def paused(fd,data):
            decided.append(time.monotonic())
            time.sleep(1)
            return real(fd,data)
        launch,children=self.launches()
        with launch,patch.object(harness.os,'write',paused):
            result,end=self.run_within(f'cat > {self.record}; exec sleep 30',.3)
            returned=time.monotonic()
            stuck=harness.reap(self.workers)
        self.assertIsNone(result)
        self.assertLess(returned-end,.2)
        self.assertEqual(stuck,[])
        self.assertTrue(decided and decided[0]<end,decided)
        self.assertEqual([c.returncode for c in children],[-9])

    def test_a_statement_running_at_the_deadline_is_killed_and_reaped(self):
        launch,children=self.launches()
        with launch:
            result,end=self.run_within(f'cat > {self.record}; exec sleep 30',.5)
            returned=time.monotonic()
            harness.reap(self.workers)
        self.assertIsNone(result)
        self.assertLess(returned-end,.2)
        self.assertEqual(self.record.read_text(),'SELECT 1')
        self.assertEqual([c.returncode for c in children],[-9])

    def test_teardown_stops_servers_while_a_launch_is_stuck(self):
        # The launch returns only after teardown has stopped the servers; its child is then
        # killed without its statement and reaped by its worker.
        release=threading.Event()
        self.addCleanup(release.set)
        launch,children=self.launches(release=release)
        events=[]
        fake=SimpleNamespace(tenant_lock_traffic=list,workers=self.workers,nodes={'primary':{}},stopped=[],config={},
                             pgpass=self.record.parent/'pgpass',root=self.record.parent,
                             port_reservations=[],ports=[],
                             cleanup_paths=lambda:set(),
                             event=lambda kind,**data:events.append(dict(event=kind,**data)))
        fake.stop=fake.stopped.append
        with launch,patch.object(harness,'REAP_SECONDS',.3,create=True):
            result,end=self.run_within(f'cat > {self.record}',.2)
            returned=time.monotonic()
            worker=self.workers[0]
            started=time.monotonic()
            clean=harness.Harness.cleanup(fake)
            took=time.monotonic()-started
            stopped=list(fake.stopped)
            release.set()
            worker.join(5)
        self.assertIsNone(result)
        self.assertLess(returned-end,.2)
        self.assertLess(took,1)
        self.assertEqual((clean,stopped),(False,['primary']))
        self.assertIn(dict(event='statement_workers_unreaped',count=1),events)
        self.assertFalse(worker.is_alive())
        self.assertEqual([c.returncode for c in children],[-9])
        self.assertFalse(self.record.exists() and self.record.read_text(),'statement sent after the deadline')


if __name__=='__main__':unittest.main()
