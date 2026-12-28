"""STO-7/55, OVR-18 (D-138): a fault that passes does not end the API, and no request is stored with U+0000."""
import json
import resource
import socket

from harness import eventually
from w4_pools import HOUSEKEEPING_WRITE, credited, expire, hold_commit, pending_exists, settle
from w4_round2 import api_events
from workflow import SSH_KEY, trace_events


def traced(p, event, **fields):
    return [e for e in api_events(p) if e['event'] == event and fields.items() <= e.items()]


def refused_accept(w, p):
    """The process has no free descriptor when a customer connects."""
    limits = resource.prlimit(p.pid, resource.RLIMIT_NOFILE)
    resource.prlimit(p.pid, resource.RLIMIT_NOFILE, (3, limits[1]))
    try:
        waiting = socket.create_connection(('127.0.0.1', w.h.ports[4]), timeout=8)
        waiting.sendall(b'OPTIONS /v1/machines HTTP/1.1\r\nHost: api\r\nContent-Length: 0\r\n\r\n')
        eventually(lambda: p.poll() is not None or traced(p, 'api_accept_failed'))
    finally:
        if p.poll() is None:
            resource.prlimit(p.pid, resource.RLIMIT_NOFILE, limits)
    assert p.poll() is None, 'a refused accept must not end the API'
    with waiting:
        assert b' 200 ' in waiting.recv(100), 'the customer who waited is answered'


def panicked_request(w, p):
    (w.control/'panic-request').touch()
    with socket.create_connection(('127.0.0.1', w.h.ports[4]), timeout=8) as lost:
        lost.sendall(b'OPTIONS /v1/machines HTTP/1.1\r\nHost: api\r\nContent-Length: 0\r\n\r\n')
        assert lost.recv(100) == b'', 'the panicked request has no reply'
    eventually(lambda: p.poll() is not None or traced(p, 'api_request_task_failed'))
    assert not (w.control/'panic-request').exists()


def lost_commit(w, p):
    """The store does not acknowledge the COMMIT of a housekeeping pass."""
    first, second = w.enrol(), w.enrol()
    gate = w.h.proxy.arm(HOUSEKEEPING_WRITE, 'send')
    expire(w, first)
    commit = hold_commit(w, gate)
    assert commit, 'housekeeping never reached its delete'
    try:
        w.h.proxy.close_connection(commit.connection, 'housekeeping-commit-reply-lost')
    finally:
        commit.release()
    eventually(lambda: p.poll() is not None or traced(p, 'housekeeping_tick_skipped', stage='commit'))
    expire(w, second)
    eventually(lambda: p.poll() is not None or not pending_exists(w, first) and not pending_exists(w, second))


def last_moment(w, p):
    """LDG-51/57: an invoice paid between the last read before its expiry and the expiry is credited, from one read."""
    reads = lambda: trace_events(w.h.root/'rail'/'settlement-requests.jsonl')
    hold = w.control/'hold-funding'
    tenant = w.enrol()
    deposit = w.request('POST', '/v1/deposits', {'amount_sats': 100}, tenant, 'last-moment')
    invoice = deposit['lightning']['invoice']
    asked = lambda after: [e for e in reads() if e['sequence'] > after and invoice in e['watch']['lightning']]
    eventually(lambda: asked(0))
    held = len(traced(p, 'funding_held'))
    hold.touch()
    try:
        eventually(lambda: len(traced(p, 'funding_held')) > held)
        after = reads()[-1]['sequence']
        settle(w, deposit)
        w.h.sql(f"UPDATE provisiond.deposits SET expires_at=clock_timestamp() WHERE id='{deposit['id']}'")
    finally:
        hold.unlink()
    eventually(lambda: credited(w, deposit))
    # LDG-57: and no more than one.
    last = reads()[-1]['sequence']
    eventually(lambda: reads()[-1]['sequence'] > last+5)
    assert len(asked(after)) == 1, asked(after)


def unstorable(w, p):
    from w4_regressions import funded
    tenant = funded(w, 'unstorable')
    bodies = [dict(w.create_body(tenant), hostname='worker\0test'), dict(w.create_body(tenant), labels={'a\0b': 'c'}),
              dict(w.create_body(tenant), ssh_public_keys=[SSH_KEY+' me\0'])]
    for i, body in enumerate(bodies):
        error = w.request('POST', '/v1/machines', body, tenant, f'unstorable-{i}', status=400)['error']
        assert (error['kind'], error['retryable']) == ('invalid_request', False), error


def api_faults(w):
    w.stop_engine()
    failed = []
    for fault in (refused_accept, panicked_request, lost_commit, last_moment, unstorable):
        p = w.api
        try:
            fault(w, p)
            assert p.poll() is None and w.request('OPTIONS', '/v1/machines') is not None, 'the API ended'
        except AssertionError as error:
            failed.append(f'{fault.__name__}: {error}')
            if p.poll() is not None:
                w.reserve_api_ports()
                w.launch_api()
    assert not failed, json.dumps(failed)
    w.h.results.append(dict(test='W4-passing-fault-keeps-the-API', result='pass'))


CASES = dict(w4_api_faults=api_faults)
