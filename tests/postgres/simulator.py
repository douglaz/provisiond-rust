"""Independent loopback test provider/rail process. Durable effects live outside PG."""
import argparse
import calendar
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from itertools import chain

from gated_server import GatedServer


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--port',type=int,required=True)
    ap.add_argument('--root',type=Path,required=True)
    ap.add_argument('--kind',choices=['provider','rail'],required=True)
    ap.add_argument('--drain-on-stop', action='store_true',
                    help='finish queued and active requests after the clients stop')
    ap.add_argument('--concurrent-order-barrier',action='store_true',
                    help='test-only: overlap two acceptances and allocations')
    ap.add_argument('--search-read-barrier',action='store_true',
                    help='test-only: pause an active search iterator for a concurrent order')
    args=ap.parse_args()
    args.root.mkdir(exist_ok=True)
    events=args.root/'effects.jsonl'
    settlement_requests=args.root/'settlement-requests.jsonl'
    mint_barrier=args.root/'hold-settlement-reply-for-mint'
    def waiting_for_mint():
        try:return mint_barrier.read_text() or None
        except FileNotFoundError:return None

    class JournalLock:
        # pvr-rjtp: the journal's one re-entrant lock. The fsyncs record() queues run once this
        # thread's outermost hold ends, so no request waits behind another's fsync, including a
        # line written inside a wider hold (an order's resource_created, /control).
        def __init__(self):self.lock=threading.RLock();self.held=threading.local()
        def __enter__(self):
            self.lock.acquire();depth=getattr(self.held,'depth',0)
            if depth==0:self.held.pending=[]
            self.held.depth=depth+1
        def __exit__(self,*_):
            self.held.depth-=1;pending=self.held.pending if self.held.depth==0 else []
            self.lock.release()
            if pending:
                with events.open('a') as f:
                    started=time.monotonic_ns();os.fsync(f.fileno());synced=time.monotonic_ns()
                for entry in pending:entry.update(fsync_started_ns=started,synced_ns=synced)
    lock=JournalLock()
    state=dict(mode='normal',offers={},settlements=[],settlements_by_destination={},settlements_by_outpoint={},
               resources={},orders={},keys={},cancelled=[],evidence={})
    def retain_settlement(event):
        value=event['value']
        key=(value.get('rail'),value.get('destination'))
        state['settlements'].append(event)
        identity=event['sequence']
        if key[0]=='onchain' and isinstance(value.get('txid'),str) and type(value.get('vout')) is int:
            identity=f"{value['txid'].lower()}:{value['vout']}"
            previous=state['settlements_by_outpoint'].get(identity)
            if previous is not None and (previous['value'] | {'event_id':None}) != (value | {'event_id':None}):
                destination=previous['value'].get('destination')
                state['settlements_by_destination'][('onchain',destination)].pop(identity)
            state['settlements_by_outpoint'][identity]=event
        state['settlements_by_destination'].setdefault(key,{}).setdefault(identity,[]).append(event)

    def destination_events(rail,destination):
        return chain.from_iterable(state['settlements_by_destination'].get((rail,destination),{}).values())

    sequence=0
    if events.exists():
        for line in events.read_text().splitlines():
            e=json.loads(line);sequence=e['sequence']
            if e['stage']=='resource_created':state['resources'][e['resource']]=e['value']
            if e['stage']=='resource_created' and not e.get('test_fixture'):state['orders'][e['resource']]=e['value']
            if e['stage']=='key_registered':state['keys'][e['key_id']]=e['key']
            if e['stage']=='key_deleted':state['keys'].pop(e['key_id'],None)
            if e['stage']=='resource_deleted':state['resources'].pop(e['resource'],None)
            if e['stage']=='rail_observation':retain_settlement(e)
            if e['stage']=='invoice_cancelled':state['cancelled'].append(e['destination'])
    if settlement_requests.exists():
        with settlement_requests.open() as f:
            for line in f:
                sequence=max(sequence,json.loads(line)['sequence'])
    # pvr-rjtp/pvr-apuu timing journal: one line per request in timing.jsonl, written after the
    # connection closes, so a read's segments lie end to end with the engine's read-failure trace:
    # accepted (the server's accept), handler (headers parsed), each journal write (lock asked,
    # held, written and flushed, and synced; a line that is fsynced also stamps the fsync call's
    # start, so synced minus that is the fsync alone), each reply write (headers and body), and
    # closed. effects.jsonl keeps its stages, order and fields.
    timings={};current=threading.local();timing_lock=threading.Lock();late_lock=threading.Lock()
    def late(point):
        # Test-only: one read named by /control late_read waits here once. Off unless armed.
        timing=getattr(current,'timing',None);armed=timing and timing.get('late')
        if armed and armed['point']==point and 'started_ns' not in armed:
            armed['started_ns']=time.monotonic_ns();time.sleep(armed['seconds']);armed['finished_ns']=time.monotonic_ns()
    def record(stage,**value):
        nonlocal sequence
        called=time.monotonic_ns()
        # pvr-rjtp: under disk load a read's own journal writes took up to 2.9 s and held it past the
        # engine's 1 s bound. What a GET (a read) journals is observation that no startup replays, so
        # it is written and flushed but not fsynced; a later fsync of the file still covers it.
        # Other lines are fsynced when the lock's outermost hold ends (JournalLock). Lines still
        # reach the file in sequence order, under the lock.
        with lock:
            sequence+=1
            e=dict(sequence=sequence,timestamp=time.time(),monotonic_ns=time.monotonic_ns(),stage=stage,**value)
            # Poll evidence is separate from /inspect's journal of effects.
            journal=settlement_requests if stage=='settlements_requested' else events
            with journal.open('a') as f:f.write(json.dumps(e,sort_keys=True)+'\n');f.flush()
            late('journal')
            entry=dict(sequence=e['sequence'],stage=stage,called_ns=called,locked_ns=e['monotonic_ns'],written_ns=time.monotonic_ns())
            if journal==events and getattr(current,'durable',True):lock.held.pending.append(entry)
            else:entry['synced_ns']=entry['written_ns']
        timing=getattr(current,'timing',None)
        if timing is not None:timing['journal'].append(entry)
        return e
    # W4 independent-effect evidence for OPS-27/PRV-26: force both orders
    # through acceptance before allocation, then both allocations before creation.
    # No lock is held while waiting; ordinary simulator invocations have no barrier.
    accepted_pair=threading.Barrier(2,timeout=5,action=lambda:record('acceptance_overlap',parties=2))
    allocated_pair=threading.Barrier(2,timeout=5,action=lambda:record('allocation_overlap',parties=2))
    def search_values(resources,identity):
        # PRV-26/OPS-27 tooling regression: pause after the iterator has yielded
        # its first value. The writer can finish while the detached read waits.
        for resource in resources:
            hold=args.root/'hold-search-iteration'
            if args.search_read_barrier and hold.exists():
                record('search_iterator_held',resource=resource['external_id'],**identity)
                while hold.exists():time.sleep(.002)
                record('search_iterator_resumed',resource=resource['external_id'],**identity)
            yield resource
    class Handler(BaseHTTPRequestHandler):
        protocol_version='HTTP/1.1'
        def log_message(self,*_):pass
        def do_GET(self):self.dispatch()
        def do_POST(self):self.dispatch()
        def handle(self):
            # CNF-322: once, the request for the named path is cut after its first byte.
            cut=state.get('cut_request')
            while cut and b'\r\n' not in (line:=self.connection.recv(4096,socket.MSG_PEEK)) and line:pass
            if not cut or cut.encode() not in line.split(b' ')[1:2]:return super().handle()
            state['cut_request']=None
            record('request_cut',path=cut,received=len(self.connection.recv(1)))
        def reply(self,value,status=200):
            # CNF-31b: no connection is taken after this reply, until the file is removed. A read of no
            # operation, such as the periodic listing, does not count.
            closing=state.get('close_after')
            if closing and closing['path']==self.path and (self.operation or self.path=='/control'):
                state['close_after']=None;closed=args.root/'closed';closed.touch()
                record('connections_closed',**closing);self.server.close_gate(closing['kind'])
                def reopen():
                    while closed.exists():time.sleep(.002)
                    self.server.open_gate()
                threading.Thread(target=reopen,daemon=True).start()
            data=json.dumps(value).encode();started=time.monotonic_ns();delivered=None
            error=value.get('error') if self.path=='/order' and isinstance(value,dict) else None
            status=error.get('details',{}).get('status',400) if isinstance(error,dict) else status
            try:
                self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.send_header('Connection','close');self.end_headers()
                try:late('reply');self.wfile.write(data);self.wfile.flush();delivered=True
                except (BrokenPipeError,ConnectionResetError):delivered=False
            finally:
                # The stamp covers the headers too; a failed header write still raises, as before.
                # `after` places the reply in the handler's order: the journal writes made before it.
                timing=getattr(current,'timing',None)
                if timing is not None:timing['reply'].append(dict(http_status=status,started_ns=started,finished_ns=time.monotonic_ns(),delivered=delivered,after=len(timing['journal'])))
            return delivered
        def dispatch(self):
            timing=current.timing=timings.get(self.request);current.durable=self.command!='GET'
            if timing is not None:timing.update(handler_ns=time.monotonic_ns(),method=self.command,path=self.path)
            body=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
            self.operation=(body or {}).get('operation')  # The body of a rail's read is null.
            if self.path=='/control':
                if 'late_read' in body and body['late_read'] is not None and (body['late_read'].get('point') not in ('receive','journal','reply')
                        or not isinstance(body['late_read'].get('path'),str) or not isinstance(body['late_read'].get('seconds'),(int,float))):
                    self.reply({'refused':'late_read needs a path, seconds and a point: receive, journal or reply'});return
                with late_lock:
                    if 'late_read' in body:state['late_read']=body['late_read']
                with lock:
                    if body.get('clear'):
                        state['settlements'].clear()
                        state['settlements_by_destination'].clear()
                        state['settlements_by_outpoint'].clear()
                    if 'evidence' in body:
                        proof=body['evidence'];state['evidence'][proof['operation']]=proof
                        record('evidence_control_activated',value=proof)
                    if 'remove_resource' in body:
                        external=body['remove_resource'];state['resources'].pop(external,None)
                        record('resource_deleted',resource=external,test_fixture=True)
                    if 'fixture_resource' in body:
                        resource=body['fixture_resource'];state['resources'][resource['external_id']]=resource
                        record('resource_created',resource=resource['external_id'],value=resource,test_fixture=True)
                    if 'fixture_key' in body:
                        # PRV-9 test fixture: a registration this deployment never made, or a
                        # re-registration of a public key under a copied tag.
                        key=dict(body['fixture_key']);key.setdefault('id','KEY-'+str(sequence+1))
                        record('key_registered',key_id=key['id'],key=key,account=key['account'],test_fixture=True)
                        state['keys'][key['id']]=key
                    if 'stale_keys' in body:state['stale_keys']=body['stale_keys']
                    if 'key_fault' in body:state['key_fault']=body['key_fault']
                    if 'cancel_fault' in body:state['cancel_fault']=body['cancel_fault']
                    if args.kind == 'rail' and 'holdings' in body:
                        state['holdings'] = body['holdings']
                    for setting in ('cancel_refused', 'holdings_delay', 'direct_read_fault', 'key_lists_remaining', 'key_list_fault',
                                    'unreachable_account', 'enumeration_delay', 'refused_accounts',
                                    'close_after', 'cut_request', 'refuse'):
                        if setting in body:
                            state[setting] = body[setting]
                    if 'offers' in body:state['offers']=body['offers']
                    if 'mode' in body:state['mode']=body['mode']
                    if 'authentication_fault' in body:state['authentication_fault']=body['authentication_fault']
                    if 'deadline_delay' in body:state['deadline_delay']=body['deadline_delay']
                    if 'verification_resource' in body:state['verification_resource']=body['verification_resource']
                    if 'settlement' in body:
                        value=body['settlement']
                        if value.get('rail')=='lightning' and value.get('settled'):
                            expiry=int(value['destination'].rsplit('/',1)[1])
                            settled=calendar.timegm(time.strptime(value['settled_at'],'%Y-%m-%dT%H:%M:%SZ'))
                            # As LND does: more than the invoice's amount settles it, less never does.
                            # An invoice of an earlier release states no amount.
                            _,_,stated=value['destination'].partition('/SATS/')
                            short=stated and value['amount_sats']<int(stated.split('/')[0])
                            if value['destination'] in state['cancelled'] or settled>expiry or short:
                                self.reply({'refused':'simulator invoice is not payable'});return
                        retain_settlement(record('rail_observation',value=value))
                self.reply({'ok':True});return
            if self.path=='/inspect':
                called=time.monotonic_ns()
                # The copy is taken under the lock; parsing the whole log happens after release.
                with lock:
                    locked=time.monotonic_ns()
                    text=events.read_text() if events.exists() else ''
                    resources,keys=dict(state['resources']),dict(state['keys'])
                released=time.monotonic_ns()
                snapshot={'events':list(map(json.loads,text.splitlines())),'resources':resources,'keys':keys}
                if timing is not None:timing['lock']=dict(called_ns=called,locked_ns=locked,released_ns=released,events=len(snapshot['events']))
                self.reply(snapshot);return
            if self.path=='/cancel':
                invoice=body['invoice']
                with lock:
                    # CNF-32: each arrival is one request by its kind and identifier. A fault drops one
                    # reply, before or after the rail applies the cancellation, or as a payment settles.
                    fault=state.get('cancel_fault')
                    if isinstance(fault,dict) and fault['settlement']['destination']!=invoice:fault=None
                    elif fault:state['cancel_fault']=None
                    record('cancel_requested',destination=invoice,reply_dropped=fault is not None)
                    if isinstance(fault,dict):retain_settlement(record('rail_observation',value=fault['settlement']))
                    if fault=='before' or isinstance(fault,dict) or invoice==state.get('cancel_refused'):
                        self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                    observations=destination_events('lightning',invoice)
                    settlement=next((e['value'] for e in observations
                                     if e['value'].get('settled') and e['value'].get('preimage_known')),None)
                    if settlement is None and invoice not in state['cancelled']:
                        state['cancelled'].append(invoice);record('invoice_cancelled',destination=invoice)
                if fault=='after':
                    self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                # LDG-20: return the payment that won the cancellation race.
                self.reply({'cancelled':True} if settlement is None else
                           {'cancelled':False,'settlement':settlement});return
            if args.kind == 'rail' and self.command == 'GET' and self.path in ('/channel-balance', '/watch-only-outputs'):
                field = 'channels' if self.path == '/channel-balance' else 'outputs'
                with lock:
                    holdings = state.get('holdings', {}).get(field)
                    delay = state.get('holdings_delay', 0) if field == 'outputs' else 0
                time.sleep(delay)
                self.reply(holdings if holdings is not None else {'unavailable': field},
                           status=200 if holdings is not None else 503)
                return
            if self.path=='/settlements':
                watch=body.get('watch')
                follow=body.get('follow_onchain')
                mint=waiting_for_mint()
                if 'watch' in body and (not isinstance(watch,dict) or set(watch)!={'lightning','onchain'}
                        or any(not isinstance(group,list) or any(not isinstance(d,str) for d in group)
                               for group in watch.values())):
                    self.reply({'refused':'invalid settlement watch set'});return
                if 'follow_onchain' in body and (watch is None or not isinstance(follow,list)
                                                or any(not isinstance(ref,str) for ref in follow)):
                    self.reply({'refused':'invalid settlement references'});return
                with lock:
                    # An omitted watch set requests recovery history. Explicit
                    # empty lists select no settlements, including on startup.
                    if watch is None:
                        rows=state['settlements'][:]
                    else:
                        # Repeat deliveries of the current state remain visible,
                        # including distinct event IDs for the same payment.
                        groups=(destination_events(rail,d)
                                for rail,destinations in watch.items() for d in set(destinations))
                        selected={e['sequence']:e for e in chain.from_iterable(groups)}
                        # A reference lookup returns the latest state of that output.
                        # A miss contributes no observation or disposition.
                        for ref in set(follow or []):
                            event=state['settlements_by_outpoint'].get(ref)
                            if event is not None:
                                selected[event['sequence']]=event
                        rows=[selected[n] for n in sorted(selected)]
                    invalid=state['mode']=='invalid_settlements'
                    record('settlements_requested',watch=watch,follow_onchain=follow,
                           observations=None if invalid else [e['sequence'] for e in rows],
                           **({'mint_barrier':mint} if mint is not None else {}))
                    # Preserve the test-only malformed adapter response.
                    if invalid:record('invalid_settlements_returned')
                # The live driver mints while this reply is held, after that
                # request's watch selection and before the next poll can start.
                while mint is not None and waiting_for_mint()==mint:time.sleep(.002)
                self.reply({} if invalid else [e['value'] for e in rows]);return
            operation=body.get('operation')
            identity=dict(command=operation,account=body.get('account'),correlator=body.get('correlator'),path=self.path,resolution=body.get('resolution',False))
            if self.path=='/search' and (identity['resolution'] or state['evidence'].get(operation,{}).get('settling')):identity['channel']=body.get('channel')
            with late_lock:
                armed=state.get('late_read')
                if armed and armed['path']==self.path and armed.get('operation',operation)==operation:state['late_read']=None
                else:armed=None
            if timing is not None:
                timing.update(command=operation,account=body.get('account'),channel=body.get('channel'),resolution=body.get('resolution',False))
                if armed:timing['late']=dict(point=armed['point'],seconds=armed['seconds'])
            late('receive')
            named={'/delete':'external_id','/keys/delete':'key_id'}.get(self.path)
            record('request_received',**identity,**({'named':body.get(named)} if named else {}))
            if body.get('account') is not None and body['account']==state.get('unreachable_account'):
                self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
            # PRV-13b/OVR-19 test tooling only: one attributed request, after
            # readiness. Observe peer EOF while withholding the response, so the
            # measured reply wait excludes database and process-startup work.
            with lock:
                delay=state.get('deadline_delay')
                if delay and delay['operation']==operation and delay['path']==self.path:
                    state['deadline_delay']=None
                else:delay=None
            if delay:
                started=time.monotonic()
                record('deadline_delay_started',seconds=delay['seconds'],**identity)
                closed=None
                while time.monotonic()-started<delay['seconds']:
                    if closed is None and select.select([self.connection],[],[],.002)[0]:
                        if self.connection.recv(1,socket.MSG_PEEK)==b'':
                            closed=time.monotonic()-started
                            record('deadline_peer_closed',wait_seconds=closed,**identity)
                    else:time.sleep(.002)
                record('deadline_delay_finished',wait_seconds=closed if closed is not None else time.monotonic()-started,
                       peer_closed=closed is not None,measurement='peer EOF' if closed is not None else 'lower bound before reply',**identity)
                if closed is not None:return
            holds=[args.root/('hold-'+name) for name in (self.path.strip('/'),f"account-{body.get('account')}")]
            held=any(hold.exists() for hold in holds)
            if held:record('request_held',**identity)
            while any(hold.exists() for hold in holds):time.sleep(.002)
            if held:record('request_released',**identity)
            # OPS-15: creates wait for an account's listings, so this barrier holds only the reads
            # that name an operation or a machine.
            if body.get('resolution') and self.path not in ('/enumerate','/keys/list'):
                barrier=args.root/'hold-reconciliation'
                if barrier.exists():record('resolution_read_held',**identity)
                while barrier.exists():time.sleep(.002)
            proof=state['evidence'].get(operation,{})
            if body.get('account') in state.get('refused_accounts',()):
                while (args.root/'hold-refusal').exists():time.sleep(.002)
                record('authentication_rejected',**identity)
                self.reply({'error':{'kind':'authentication','message':'controlled credential rejection','retryable':False,'details':{'accepted':False,'status':401}}});return
            fault=state.get('authentication_fault')
            if fault and body.get('account')==fault['account'] and self.path==fault['path'] and ('operation' not in fault or operation==fault['operation']):
                record('authentication_rejected',**identity)
                self.reply({'error':{'kind':'authentication','message':'controlled credential rejection','retryable':False,'details':{'accepted':False,'status':401}}});return
            # CNF-31b, CNF-323: until it is cleared, each request of an operation for the path gets this error.
            refuse=state.get('refuse')
            if refuse and refuse['path']==self.path and operation:
                record('request_refused',error=refuse['error'],**identity)
                self.reply({'error':refuse['error']});return
            if self.path=='/enumerate':
                delay=state.get('enumeration_delay')
                if delay and delay['account']==body['account']:time.sleep(delay['seconds'])
                with lock:rows=[r for r in state['resources'].values() if r['account']==body['account']]
                offset=int(body.get('cursor') or 0);page=rows[offset:offset+2]
                cursor=str(offset+2) if offset+2<len(rows) else None
                if proof.get('enumeration')=='rate_limited':
                    record('enumeration_refused',**identity)
                    self.reply({'error':{'kind':'rate_limited','message':'controlled enumeration throttle','retryable':True,'details':{'accepted':None,'retry_after_ms':1000}}});return
                if proof.get('enumeration')=='incomplete':
                    self.reply({'resources':page,'complete':False,'next':None});return
                self.reply({'resources':page,'complete':cursor is None,'next':cursor});return
            if self.path=='/keys/list':
                # PRV-9: each registration carries its own identifier and its tag. A fingerprint-only
                # provider (Robot) names a registration by its public key's fingerprint alone.
                with lock:listed=[dict(v) for v in state['keys'].values() if v['account']==body['account']]
                listed+=[dict(v) for v in state.get('stale_keys',[]) if v['account']==body['account']]
                record('keys_listed',keys=[v.get('id',v.get('fingerprint')) for v in listed],**identity)
                keys = [{k:v[k] for k in ('id','name','operation','fingerprint','in_use') if k in v} for v in listed]
                fault, remaining = state.get('key_list_fault'), state.get('key_lists_remaining')
                if isinstance(fault, dict):  # one account only
                    fault = fault['fault'] if fault['account'] == body['account'] else None
                if body.get('require_complete') and remaining and remaining['account'] == body['account']:
                    # Later passes can record present observations, but the throttle blocks absence and cleanup writes.
                    if remaining['count'] == 0:fault = 'rate_limited'
                    else:remaining['count'] -= 1
                if fault == 'rate_limited':
                    record('key_list_refused', **identity)
                    self.reply({'error':{'kind':'rate_limited','message':'controlled key list throttle',
                                        'retryable':True,'details':{'retry_after_ms':1000}}})
                    return
                if fault == 'provider':
                    self.reply({'error':{'kind':'provider','message':'controlled key list failure',
                                        'retryable':True,'details':{}}})
                    return
                if fault == 'malformed':
                    self.reply(dict(keys={}, complete=True))
                    return
                if fault == 'malformed_entry':
                    self.reply(dict(keys=[*keys, None], complete=True))
                    return
                if not body.get('require_complete'):
                    self.reply(keys)  # Historical fixture clients use the bare list.
                    return
                self.reply(dict(keys=keys, complete=fault != 'incomplete'))
                return
            mode=state['mode']
            if self.path=='/offers':record('read_only',**identity);self.reply(state['offers'].get(body['account'],[]));return
            if self.path=='/keys':
                if mode=='duplicate_key':
                    self.reply({'error':{'kind':'conflict','message':'duplicate simulator key','retryable':False,'details':{'reason':'state','accepted':False}}});return
                public=((body.get('request') or {}).get('ssh_public_keys') or [''])[0]
                fingerprint='SHA256:'+hashlib.sha256(public.encode()).hexdigest()[:16]
                with lock:
                    key=dict(operation=operation,account=body['account'],fingerprint=fingerprint)
                    key['id'] = fingerprint if mode == 'fingerprint_keys' else 'KEY-'+str(sequence+1)
                    registered=record('key_registered',key_id=key.get('id',fingerprint),key=key,**identity)
                    state['keys'][key.get('id',fingerprint)]=key
                if mode=='drop_key_reply':
                    self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                self.reply({k:key[k] for k in ('id','fingerprint') if k in key}
                           | {'owned':mode != 'unowned_key_reply'})
                return
            if self.path=='/keys/delete':
                key_id=body.get('key_id');fault=state.get('key_fault')
                if fault=='delete_rate_limited':
                    record('key_delete_refused',key_id=key_id,**identity)
                    self.reply({'error':{'kind':'rate_limited','message':'controlled key throttle','retryable':True,'details':{'accepted':False,'retry_after_ms':1000}}});return
                if fault=='drop_before_delete':
                    state['key_fault']=None;record('key_delete_reply_dropped',key_id=key_id,**identity)
                    self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                with lock:
                    present=state['keys'].pop(key_id,None) if key_id is not None else None
                    record('key_deleted' if present else 'key_delete_absent',key_id=key_id,**identity)
                if fault=='drop_delete_reply' and present:
                    record('key_delete_reply_dropped',key_id=key_id,**identity)
                    self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                # OPS-11: a delete of an absent registration answers that it is already gone.
                self.reply({'gone':True,'already_absent':not present});return
            if self.path=='/order':
                # PRV-5/OPS-11: errors from the mutating request itself, with
                # durable receipt/response facts and no invented acceptance.
                if mode in ('provider_400','provider_500','provider_no_status'):
                    details={'accepted':False if mode=='provider_400' else None}
                    if mode!='provider_no_status':details['status']=400 if mode=='provider_400' else 500
                    error={'kind':'provider','message':'controlled provider order refusal','retryable':True,'details':details}
                    record('order_error_selected',error=error,**identity)
                    if self.reply({'error':error}):record('response_returned',error=error,**identity)
                    return
                if mode=='secret_error':
                    self.reply({'error':{'kind':'authentication','message':'TEST_ONLY_SECRET_MARKER','retryable':False,'details':{'accepted':False,'api_key':'TEST_ONLY_SECRET_MARKER','nested':[{'password':'TEST_ONLY_SECRET_MARKER'}]}}});return
                if mode=='reject_order':
                    self.reply({'error':{'kind':'provider','message':'controlled order rejection','retryable':False,'details':{'accepted':False,'status':400}}});return
                dropped=proof.get('order',mode)
                if dropped=='drop_before_effect':
                    record('order_dropped_before_effect',**identity)
                    self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                accepted=record('accepted',**identity)
                # OPS-47/50: independent remote effect can outlive its caller.
                effect=args.root/'hold-before-effect'
                if effect.exists():record('effect_held',**identity)
                while effect.exists():time.sleep(.002)
                if args.concurrent_order_barrier:accepted_pair.wait()
                # PRV-26/OPS-27 test evidence: the fsync'd acceptance owns this
                # identity. A later global sequence can belong to another order.
                external='SIMULATOR-RESOURCE-'+str(accepted['sequence'])
                if args.concurrent_order_barrier:allocated_pair.wait()
                resource={'external_id':external,'account':body['account'],'correlator':body['correlator'],'channel':body['channel'],'name':body['request']['hostname'],'region':body['request'].get('region'),'state':'running','public_ips':[],'present':True}
                with lock:
                    state['resources'][external]=resource
                    state['orders'][external]=resource
                    record('resource_created',resource=external,value=resource,**identity)
                after=args.root/'hold-after-create'
                while after.exists():time.sleep(.002)
                if dropped=='drop_reply':
                    record('reply_dropped',resource=external,**identity);self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                if self.reply({'accepted':True,'external_id':external}):record('response_returned',resource=external,**identity)
                return
            if self.path=='/search':
                record('read_only',**identity)
                if proof and (body.get('resolution') or proof.get('settling')):
                    search=proof.get('search','normal')
                    if search=='failed' or proof.get('failed_channel')==body['channel']:
                        record('resolution_search_failed',**identity)
                        self.reply({'error':{'kind':'network','message':'controlled search failure','retryable':True,'details':{}}});return
                    with lock:found=[r for r in state['orders'].values() if r['account']==body['account'] and r['channel']==body['channel'] and r['correlator']==body['correlator']]
                    if search == 'empty_404':
                        record('resolution_empty_status', status=404, **identity)
                        self.reply({'error': {'code': 'NOT_FOUND', 'message': 'no transactions found',
                                              'kind': 'not_found', 'retryable': False, 'details': {}}}, status=404)
                        return
                    if search=='empty':found=[]
                    if search=='wrong':found=[dict(r,correlator='unrelated') for r in found]
                    if search=='many':found=found+[dict(r,external_id=r['external_id']+'-duplicate') for r in found]
                    if search=='in_progress':found=[]
                    if 'resources' in proof:found=proof['resources']
                    if 'channels' in proof:found=proof['channels'].get(body['channel'],[])
                    authoritative=search!='incomplete' and body['channel']!=proof.get('incomplete_channel')
                    record('resolution_evidence_returned',search=search,authoritative=authoritative,resources=found,**identity)
                    self.reply({'authoritative':authoritative,'resources':found,'in_progress':search=='in_progress'});return
                if mode=='search_provider_400':
                    error={'kind':'provider','message':'controlled verification refusal','retryable':True,'details':{'accepted':False,'status':400}}
                    record('verification_fault_returned',mode=mode,error=error,**identity)
                    self.reply({'error':error});return
                if mode in ('search_throttle','search_network'):
                    record('verification_fault_returned',mode=mode,**identity)
                    if mode=='search_network':
                        self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                    self.reply({'error':{'kind':'rate_limited','message':'controlled verification throttle','retryable':True,'details':{'accepted':False,'retry_after_ms':1000}}});return
                # PRV-26/OPS-27: concurrent orders must not invalidate a search
                # iterator. Resources are replaced, not mutated, after insertion.
                with lock:resources=tuple(state['resources'].values())
                found=[r for r in search_values(resources,identity) if r['account']==body['account'] and r['channel']==body['channel'] and r['correlator']==body['correlator']]
                if mode=='search_wrong_exact':
                    found=[dict(r,correlator='unrelated') for r in found]
                    record('non_exact_candidate_returned',resources=found,**identity)
                if mode in ('search_non_authoritative','search_many','get_error','get_absent','search_malformed'):
                    other=state['resources'][state['verification_resource']]
                    if mode=='search_malformed':found=found[:1]
                    elif mode not in ('get_error','get_absent'):found.append(other)
                    record('verification_identifiers_returned',source='search',identifiers=[r['external_id'] for r in found],**identity)
                    if mode=='search_malformed':found.append(dict(account=body['account'],channel=body['channel'],correlator=body['correlator']))
                    if mode.startswith('search_'):record('verification_fault_returned',mode=mode,**identity)
                if mode=='normal' and (args.root/'hold-get').exists():
                    # OPS-21/13: publish the selected IDs before this reply can
                    # license get. The subsequent held get proves receipt; this
                    # event alone does not claim successful response delivery.
                    record('verification_identifiers_selected',source='search',identifiers=[r['external_id'] for r in found],**identity)
                returned=self.reply({'authoritative':mode!='search_non_authoritative','resources':found})
                if held:record('verification_read_finished',reply_returned=returned,**identity)
                return
            if self.path in ['/get','/constraints']:
                record('read_only',**identity)
                resource=state['resources'].get(body['external_id'])
                if mode=='delete_gone_stale' and self.path=='/get':resource=state.get('stale_deleted',{}).get(body['external_id'],resource)
                if mode=='search_wrong_exact' and self.path=='/get':resource=dict(resource,correlator='unrelated')
                if body.get('resolution') and self.path=='/get' and proof.get('search')=='wrong':
                    resource=dict(resource,correlator='unrelated')
                direct_fault = state.get('direct_read_fault') if body.get('resolution') and self.path=='/get' else None
                if isinstance(direct_fault, int) and direct_fault > 0:
                    state['direct_read_fault'] -= 1
                if direct_fault in ('rate_limited', 0):
                    record('direct_read_refused',external_id=body.get('external_id'),**identity)
                    self.reply({'error':{'kind':'rate_limited','message':'controlled read throttle','retryable':True,'details':{'accepted':None,'retry_after_ms':1000}}});return
                if proof.get('direct') and self.path=='/get' and (body.get('resolution') or proof.get('settling')):
                    record('resolution_direct_activated',direct=proof['direct'],**identity)
                    if proof['direct']=='failed':
                        self.reply({'error':{'kind':'network','message':'controlled read failure','retryable':True,'details':{'accepted':None}}});return
                    if proof['direct']=='absent':self.reply(None);return
                    if proof['direct']=='unclear':self.reply({});return
                    if proof['direct']=='wrong_account':self.reply(dict(resource,account='unrelated'));return

                if self.path=='/get' and mode in ('get_error','get_absent'):
                    record('verification_fault_returned',mode=mode,**identity)
                    if mode=='get_error':
                        self.reply({'error':{'kind':'not_found','message':'controlled read failure','retryable':False,'details':{'accepted':False,'status':404}}});return
                    record('verification_identifiers_returned',source='get',identifiers=[resource['external_id']],**identity)
                    self.reply(dict(resource,present=False));return
                returned=self.reply(resource if self.path=='/get' else {'earliest_cancellation_date':time.strftime('%Y-%m-%dT00:00:00Z',time.gmtime())})
                if returned:record('read_response_returned',**identity)
                if self.path=='/get' and held:record('verification_read_finished',reply_returned=returned,**identity)
                return
            if self.path=='/delete':
                decision=proof.get('delete',mode)
                if decision=='reject':
                    record('delete_rejected',**identity)
                    self.reply({'error':{'kind':'provider','message':'controlled delete rejection','retryable':False,'details':{'accepted':False,'status':400}}});return
                if decision=='unknown':
                    record('delete_reply_dropped',accepted=None,**identity);self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                accepted=record('delete_accepted',**identity)
                if decision=='acceptance_not_applied':
                    if self.reply({'accepted':True}):record('delete_response_returned',gone=False,**identity)
                    return
                if mode=='delete_gone_stale':state.setdefault('stale_deleted',{})[body['external_id']]=state['resources'].get(body['external_id'])
                if state['resources'].pop(body['external_id'],None) is not None:record('resource_deleted',resource=body['external_id'],**identity)
                if decision=='drop_reply':
                    record('delete_reply_dropped',accepted=True,**identity);self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                reply={'accepted':True} if decision=='acceptance_applied' else {'gone':True}
                if self.reply(reply):record('delete_response_returned',gone=reply.get('gone',False),**identity)
                return
            self.reply({'error':{'kind':'unsupported','message':'test route unsupported','retryable':False,'details':{'accepted':False}}})
    class Server(GatedServer):
        def process_request(self,request,client_address):
            timings[request]=dict(accepted_ns=time.monotonic_ns(),accepted_unix_ns=time.time_ns(),journal=[],reply=[])
            super().process_request(request,client_address)
        def shutdown_request(self,request):
            super().shutdown_request(request)
            timing=timings.pop(request,None)
            if timing is not None and 'path' in timing:
                timing['closed_ns']=time.monotonic_ns()
                with timing_lock,(args.root/'timing.jsonl').open('a') as f:f.write(json.dumps(timing,sort_keys=True)+'\n')
    server=Server(('127.0.0.1',args.port),Handler)
    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    if args.drain_on_stop:
        server.daemon_threads = False
        server.timeout = .05
        signal.signal(signal.SIGTERM, stop)
    print(json.dumps({'event':'simulator_listening','port':args.port,'kind':args.kind}),flush=True)
    if args.drain_on_stop:
        # Journey clients have exited by the time they request shutdown. Accept
        # the backlog, then join every handler before closing the journal.
        while not stopping or select.select([server.socket], [], [], 0)[0]:
            server.handle_request()
        server.server_close()
        record('provider_drained')
    else:
        server.serve_forever()

if __name__=='__main__':main()
