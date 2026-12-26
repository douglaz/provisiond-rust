"""pvr-rjtp/pvr-apuu, OVR-19: a provider read made late on purpose is still refused at its 1 s bound,
and the run's records carry every stamp that lays its time end to end: the engine's
provider_read_failed (sent, gave up, client error kind; src/engine/provider.rs) and the simulator's
timing.jsonl line (accepted, handler, each journal write, each reply write, closed)."""
import json
from harness import eventually
from workflow import trace_events
from w5 import admit, events

# deadline_delay is the simulator's existing withheld reply (after request_received, until the
# engine closes); late_read is the test-only delay of one named read at a named point.
ARMS=[('deadline_delay','handling'),('receive','receive'),('journal','journal'),('reply','reply')]
DELAY_SECONDS=1.5
TOLERANCE_US=400000
# The journal writes the simulator's /offers handler makes (simulator.py), per arm.
STAGES={'deadline_delay':['request_received','deadline_delay_started','deadline_peer_closed','deadline_delay_finished']}


def ordered(entry):
    """A journal write's stamps are all numbers, in order: asked, held, written, synced."""
    stamps=[entry.get(k) for k in ('called_ns','locked_ns','written_ns','synced_ns')]
    return all(isinstance(s,int) for s in stamps) and stamps==sorted(stamps)


def consistent(line):
    """Every stamp of one request's timing line is a number, non-decreasing along the handler's own
    program order: accepted, handler, then the journal writes (asked, held, written) and reply
    writes (started, finished) in the order the handler made them (each reply records `after`, the
    journal writes made before it), then closed. The line is a read (GET): its journal lines are
    synced when written, and at least one is journalled before any reply. A deliberate delay lies
    inside the stamps that bracket its point: receive between the handler and the first journal
    write, journal between that write's lock and its written stamp, reply inside the first reply
    write."""
    number=lambda *v:all(type(x) is int for x in v)
    journal,replies=line['journal'],line['reply']
    if not (line.get('method')=='GET' and number(line.get('accepted_ns'),line.get('handler_ns'),line.get('closed_ns')) and journal
            and all(ordered(j) and j['synced_ns']==j['written_ns'] for j in journal)
            and all(number(r.get('started_ns'),r.get('finished_ns'),r.get('after')) and r['started_ns']<=r['finished_ns'] for r in replies)
            and [r['after'] for r in replies]==sorted(r['after'] for r in replies)
            and all(1<=r['after']<=len(journal) for r in replies)):
        return False
    steps=[]
    for i,j in enumerate(journal+[None]):
        steps+=[(r['started_ns'],r['finished_ns']) for r in replies if r['after']==i]
        if j is not None:steps.append((j['called_ns'],j['written_ns']))
    chain=[line['accepted_ns'],line['handler_ns'],*[t for s in steps for t in s],line['closed_ns']]
    late=line.get('late')
    if chain!=sorted(chain) or late is None:return chain==sorted(chain)
    first=line['journal'][0]
    inside={'receive':(line['handler_ns'],first['called_ns']),'journal':(first['locked_ns'],first['written_ns']),
            'reply':(line['reply'][0]['started_ns'],line['reply'][0]['finished_ns']) if line['reply'] else (1,0)}.get(late.get('point'),(1,0))
    return number(late.get('started_ns'),late.get('finished_ns')) and inside[0]<=late['started_ns']<=late['finished_ns']<=inside[1]


def segments(read,line):
    """Microseconds of the engine's send-to-give-up window spent in each segment of one read:
    accept (before the simulator took the connection), receive (to its first journal write),
    journal (lock wait, write and fsync), reply (reply writes), handling (the rest until the last
    reply, or until close without one), close (after the last reply) and engine (after the
    simulator closed). Simulator monotonic stamps convert to the wall clock through the line's
    own accept pair; the engine's are wall-clock microseconds."""
    start,stop=read['sent_unix_us'],read['gave_up_unix_us']
    wall=lambda ns:(line['accepted_unix_ns']+ns-line['accepted_ns'])/1000
    span=lambda a,b:max(0,min(b,stop)-max(a,start))
    journal=[(wall(j['called_ns']),wall(j['synced_ns'])) for j in line['journal']]
    replies=[(wall(r['started_ns']),wall(r['finished_ns'])) for r in line['reply']]
    accepted,closed=wall(line['accepted_ns']),wall(line['closed_ns'])
    first=journal[0][0] if journal else replies[0][0] if replies else closed
    end=replies[-1][1] if replies else closed
    return dict(accept=span(start,accepted),receive=span(accepted,first),
        journal=sum(span(a,b) for a,b in journal),reply=sum(span(a,b) for a,b in replies),
        handling=max(0,span(first,end)-sum(span(a,b) for a,b in journal if a<end)-sum(span(a,b) for a,b in replies)),
        close=max(0,span(end,closed)-sum(span(a,b) for a,b in journal if a>=end)),
        engine=span(closed,stop))


def read_stamps(w):
    root=w.h.root/'provider'
    for arm,expected in ARMS:
        w.stop_engine();_,_,op=admit(w,'read-stamps-'+arm)
        if arm=='deadline_delay':w.provider_control(deadline_delay=dict(operation=op,path='/offers',seconds=3))
        else:w.provider_control(late_read=dict(operation=op,path='/offers',point=arm,seconds=DELAY_SECONDS))
        p=w.start_engine();w.wait_status(op,'failed');w.stop_engine()
        final=json.loads(w.h.sql(f"SELECT jsonb_build_object('status',status,'error',error) FROM provisiond.operations WHERE id='{op}'"))
        reads=[e for e in events(p,'provider_read_failed') if e.get('operation')==op]
        w.h.event('w6_read_stamps',arm=arm,operation=op,final=final,engine=reads)
        assert final['status']=='failed' and final['error']['kind']=='timeout' and final['error']['retryable'] is True,(
            'OVR-19 late /offers read refused at its bound before dispatch',final)
        assert len(reads)==1 and reads[0]['path']=='/offers' and reads[0]['kind']=='timeout' and reads[0]['client_error']=='timeout'\
            and reads[0]['bound_ms']==1000,('engine records the refused read: sent, gave up, client error kind',reads)
        # At the bound, within the scheduling tolerance w4_read_deadline uses.
        assert 1000000<=reads[0]['elapsed_us']<=1000000+TOLERANCE_US\
            and 1000000<=reads[0]['gave_up_unix_us']-reads[0]['sent_unix_us']<=1000000+TOLERANCE_US,('refused at the 1 s bound',reads)
        # The simulator writes a request's timing line once its connection closes.
        lines=eventually(lambda:[r for r in trace_events(root/'timing.jsonl') if r.get('command')==op and r.get('path')=='/offers']
                         if (root/'timing.jsonl').exists() else None,seconds=10)
        w.h.event('w6_read_timing',arm=arm,operation=op,simulator=lines)
        assert len(lines)==1,('one simulator timing line for the read',lines)
        line=lines[0]
        # A reply is stamped whenever one is attempted; the withheld read has none by design.
        assert all(k in line for k in ('accepted_ns','accepted_unix_ns','handler_ns','closed_ns')) and line['journal']\
            and all(ordered(j) for j in line['journal'])\
            and all(set(r)>={'started_ns','finished_ns'} for r in line['reply'])\
            and (bool(line['reply'])!=(arm=='deadline_delay'))\
            and (arm!='deadline_delay' or any(j['stage']=='deadline_peer_closed' for j in line['journal'])),(
            'simulator records receipt, journal writes and reply writes',line)
        if arm!='deadline_delay':
            assert line['late']['point']==arm and line['late']['finished_ns']-line['late']['started_ns']>=DELAY_SECONDS*1e9,line['late']
        assert consistent(line),('the stamps follow the handler and bracket the delay at its point',line)
        # Independently of `after`: the /offers handler's own journal writes, all before its reply.
        stages=[j['stage'] for j in line['journal']]
        assert stages==STAGES.get(arm,['request_received','read_only'])\
            and all(r['after']==len(line['journal']) and line['journal'][-1]['written_ns']<=r['started_ns'] for r in line['reply']),(
            'the /offers journal writes, each before the reply',stages,line['reply'])
        parts=segments(reads[0],line)
        named=max(parts,key=parts.get)
        w.h.event('w6_read_segments',arm=arm,operation=op,segments_us=parts,named=named)
        assert named==expected,('the stamps name the segment that took the second',arm,parts)
    w.provider_control(deadline_delay=None,late_read=None)


READ_STAMPS={'w6_read_stamps':read_stamps}
