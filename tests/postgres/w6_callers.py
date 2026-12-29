"""API-7/10/36/40/43/50/52, STO-4/35: what a caller without a credential, a pending tenant, and two
principals with one key can reach."""
from collections import Counter
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import re
from secrets import token_hex
from uuid import uuid4

from harness import eventually
from w4_regressions import funded
from workflow import PINNED, SSH_KEY, http

# None of these is a body that any write accepts, and the last does not parse.
BODIES = (b'{"unknown_field":true}', b'{"acknowledge_purchase":"yes","amount_sats":-1}', b'{"unfinished')
CALLER = '127.0.0.77'


def filled(path, **names):
    return re.sub(r'\{(\w+)\}', lambda m: names.get(m[1]) or ('sim-a' if m[1] == 'account' else str(uuid4())), path)


def error(reply):
    return {k: v for k, v in reply[1]['error'].items() if k != 'message'}, reply[1]['error']['message']


def paid(w, tenant, deposit, name, sats):
    w.settlement(dict(rail='onchain', destination=deposit['onchain']['address'], txid=(name.encode().hex() + '0' * 64)[:64], vout=0,
                      confirmations=2, amount_sats=sats, settled_at=w.h.sql('SELECT provisiond.wire_time(clock_timestamp())')))
    read = lambda: w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)
    return eventually(lambda: (lambda view: view if view['credited_sats'] == sats else None)(read()))


def unauthenticated(w):
    """CNF-8: each write of the pinned surface, on both listeners, says the same whatever its body holds."""
    active = funded(w, 'authenticated')
    ports = dict(customer=w.h.ports[4], operator=w.h.ports[7])
    counts = "SELECT (SELECT count(*) FROM provisiond.idempotency_records)||':'||(SELECT count(*) FROM provisiond.tenants)||':'||(SELECT count(*) FROM provisiond.operations)"
    before, seen = w.h.sql(counts), 0
    for method, path, _, operators in PINNED['surface']:
        if method != 'POST' or path == '/v1/enrol/token':
            continue
        for listener, port in ports.items():
            replies = [http(port, method, filled(path), token=token, key='unauthenticated-write', raw=body)
                       for token in (None, 'pvd_s_unknown') for body in BODIES]
            assert all((r[0], error(r)) == (replies[0][0], error(replies[0])) for r in replies), ('API-7', listener, path, replies)
            status, (rest, message) = replies[0][0], error(replies[0])
            if listener == 'customer' and operators:
                assert (status, rest['kind']) == (404, 'not_found'), (path, replies[0])
            elif listener == 'customer' and path == '/v1/enrol':
                # API-40, WIR-12: the admission token is this route's credential.
                assert (status, rest, message) == (400, dict(kind='invalid_request', retryable=False, details={}), 'invalid admission token'), replies[0]
            else:
                assert (status, rest) == (401, dict(kind='authentication', retryable=False, details=dict(reason='token'))), (path, replies[0])
            seen += len(replies)
    assert w.h.sql(counts) == before
    # The same bodies from a caller who is let in are refused for what they hold.
    for path in ('/v1/machines', '/v1/deposits'):
        for body in BODIES[:2]:
            code, reply, _ = http(ports['customer'], 'POST', path, token=active['spending_token'], key='authenticated-write', raw=body)
            assert code == 400 and reply['error']['details']['field'], reply
    # API-40: asking for an admission token needs no credential, and answers nothing but the token.
    assert set(w.request('POST', '/v1/enrol/token', {})) == {'admission_token', 'expires_at'}
    w.h.event('unauthenticated_writes_observed', requests=seen)


def pending(w):
    """CNF-125, CNF-155: the four things a pending tenant reaches, on every row of the pinned surface."""
    other = w.enrol()
    others = w.request('POST', '/v1/deposits', {'amount_sats': 60}, other, 'pending-other-deposit')
    tenant = w.enrol()
    status = lambda: w.request('GET', '/v1/enrol/' + tenant['handle'])
    deposit = w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'pending-own-deposit')
    allowed = {('POST', '/v1/deposits'), ('GET', '/v1/deposits/{id}'), ('GET', '/v1/enrol/{handle}'), ('POST', '/v1/recovery/revoke'),
               ('POST', '/v1/enrol'), ('POST', '/v1/enrol/token')}  # The last two have no principal (API-32, WIR-49).

    def closed():
        refused = 0
        for method, path, _, operators in PINNED['surface']:
            if (method, path) in allowed:
                continue
            code, reply, _ = http(w.h.ports[4], method, filled(path), {} if method == 'POST' else None, tenant['spending_token'], 'pending-tenant-write')
            wanted = (404, 'not_found') if operators and path != '/v1/providers' else (403, 'not_activated')
            assert (code, reply['error']['kind']) == wanted, ('API-43', method, path, reply)
            refused += code == 403
        return refused

    refused = closed()
    # LDG-44: less than the minimum leaves it pending, and it sees what became of the money.
    view = paid(w, tenant, deposit, 'pending-too-little', 60)
    assert [c['amount_sats'] for c in view['credits']] == [60] and status() == {'status': 'pending'}, view
    assert w.request('GET', '/v1/deposits/' + others['id'], tenant=tenant, status=404)['error']['kind'] == 'not_found'
    assert closed() == refused
    # API-33/43: revocation right after enrolment. The old token is dead and the new one is no more than pending.
    old = tenant['spending_token']
    fresh = w.request('POST', '/v1/recovery/revoke', {}, tenant['recovery_credential'], 'pending-tenant-revokes')
    tenant['spending_token'] = fresh['spending_token']
    w.private.append(fresh['spending_token'])
    assert w.request('GET', '/v1/deposits/' + deposit['id'], tenant=old, status=401)['error']['kind'] == 'authentication'
    assert closed() == refused
    second = w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'pending-second-deposit')
    paid(w, tenant, second, 'pending-the-rest', 60)
    # API-52: the handle alone tells that it is active. Nothing was tried before that.
    eventually(lambda: status() == {'status': 'active'})
    owned = lambda table: w.h.sql(f"SELECT count(*) FROM provisiond.{table} WHERE tenant_id='{tenant['tenant_id']}'")
    assert (owned('operations'), owned('commitments')) == ('0', '0')
    assert w.request('GET', '/v1/balance', tenant=tenant)['balance_sats'] == 120
    w.h.event('pending_surface_observed', refused=refused, rows=len(PINNED['surface']))


def one_key(w):
    """CNF-23: one key of two tenants and two operators is four requests that know nothing of each other."""
    from w6 import operator
    key, stored = 'the-same-key', lambda: json.loads(w.h.sql("""SELECT jsonb_object_agg(scope_kind||':'||scope_id,resource_id)
        FROM provisiond.idempotency_records WHERE key='the-same-key'"""))
    tenants = [funded(w, f'same-key-{n}', 1000) for n in range(2)]
    bodies = [dict(w.create_body(t), hostname=f'same-key-{n}') for n, t in enumerate(tenants)]
    ops = [w.request('POST', '/v1/machines', body, t, key, status=202)['id'] for body, t in zip(bodies, tenants)]
    w.start_engine()
    for op in ops:
        w.wait_status(op, 'succeeded')
    w.stop_engine()
    # OPS-41: an episode of each machine waits for an operator, and each operator retries one.
    episodes = [w.h.sql(f"""INSERT INTO provisiond.episodes(machine_id,key,reasons,state) SELECT machine_id,'same-key','["exhausted"]','stalled'
        FROM provisiond.operations WHERE id='{op}' RETURNING id""").splitlines()[0] for op in ops]
    retry = lambda n: operator(w, f'/v1/episodes/{episodes[n]}/actions/retry', dict(reason=f'operator {n}'), key, token=w.operator_tokens[n])
    retried = [retry(n) for n in range(2)]
    attempts = [r['current_operation_id'] for r in retried]
    assert len({*ops, *attempts}) == 4 and [r['id'] for r in retried] == episodes
    mine = {f"tenant:{t['tenant_id']}": op for t, op in zip(tenants, ops)}
    mine.update({'operator:operator-a': episodes[0], 'operator:operator-b': episodes[1]})
    assert stored() == mine, stored()
    # Each repeat finds its own request, though the bodies differ, and creates nothing.
    assert [w.request('POST', '/v1/machines', body, t, key, status=202)['id'] for body, t in zip(bodies, tenants)] == ops
    assert [retry(n)['current_operation_id'] for n in range(2)] == attempts and stored() == mine
    for n, tenant in enumerate(tenants):
        strange = 1 - n
        listed = json.dumps([w.request('GET', path, tenant=tenant) for path in ('/v1/operations?limit=100', '/v1/machines', '/v1/balance?commitments=true')])
        assert ops[n] in listed and not [v for v in (ops[strange], attempts[strange], tenants[strange]['tenant_id']) if v in listed], listed
        for other in (ops[strange], attempts[strange]):
            assert w.request('GET', '/v1/operations/' + other, tenant=tenant, status=404)['error']['kind'] == 'not_found'
        # WIR-10: its own machine's operator attempt is an operation of the tenant and says who asked, no more.
        assert 'operator-' not in json.dumps(w.request('GET', '/v1/operations/' + attempts[n], tenant=tenant))
    assert not [e for e in w.events('api', 'http_response') if e['status'] >= 500]


def stored_and_logged(w):
    """The whole store and every log of the services and of PostgreSQL, by name."""
    dump = w.h.run(['pg_dump', '-h', '127.0.0.1', '-p', str(w.h.ports[0]), '-U', 'administrator', '-d', 'postgres', '--data-only', '--inserts'])
    return {'the store': dump.stdout, **{p.name: p.read_text(errors='replace') for p in w.h.root.iterdir()
                                         if re.fullmatch(r'(api|engine)-\d+\.std(out|err)|(primary|standby)\.log', p.name)}}


def secrets(w):
    """CNF-174, CNF-189: a tenant's two secrets are shown once and kept as hashes. What is not one of them exactly is
    refused before the body is read."""
    admission = w.request('POST', '/v1/enrol/token', {})
    tenant = w.request('POST', '/v1/enrol', dict(admission_token=admission['admission_token']))
    raw = [tenant['spending_token'], tenant['recovery_credential']]
    w.private.extend([admission['admission_token'], *raw])
    # The reply is the only one with the two: the same request again gets neither these nor others.
    again = w.request('POST', '/v1/enrol', dict(admission_token=admission['admission_token']), status=400)
    assert set(again) == {'error', 'correlation_id'} and not [value for value in raw if value in json.dumps(again)], again
    poll = lambda: w.request('GET', '/v1/enrol/' + tenant['handle'])
    assert len(set(raw)) == 2 and poll() == {'status': 'pending'}, 'STO-34: a poll shows the status alone'
    # Both work from that moment. The spending one is used first, because the other replaces it.
    deposit = w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, 'secrets-deposit')
    assert w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)['id'] == deposit['id']
    given = tenant['spending_token']
    wrong = [None, '', 'Bearer', 'Bearer ', given, 'Basic ' + given, 'bearer ' + given, 'Bearer  ' + given, 'Bearer ' + given[:-1], f'Bearer {given}x',
             'Bearer ' + given.upper(), 'Bearer ' + raw[1], 'Bearer ' + sha256(given.encode()).hexdigest(), 'Bearer ' + 'x' * 4000]
    refusals = []
    for value in wrong:
        code, reply, _ = http(w.h.ports[4], 'POST', '/v1/deposits', key='secrets-refused', raw=b'{"unfinished', headers={} if value is None else {'Authorization': value})
        refusals.append((code, *error((code, reply))))
    assert refusals == [(401, dict(kind='authentication', retryable=False, details=dict(reason='token')), refusals[0][2])] * len(wrong), refusals
    code, reply, _ = http(w.h.ports[4], 'POST', '/v1/deposits', token=given, key='secrets-refused', raw=b'{"unfinished')
    assert (code, reply['error']['kind']) == (400, 'invalid_request'), 'only the exact token reaches the body'
    fresh = w.request('POST', '/v1/recovery/revoke', {}, raw[1], 'secrets-revoke')['spending_token']
    w.private.append(fresh)
    raw.append(fresh)
    # A caller that lost the reply has the handle at most. Its tenant holds nothing.
    assert poll() == {'status': 'pending'}
    assert w.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE tenant_id='{tenant['tenant_id']}'") == '0'
    # A used token in operation records and logs as well: this one buys a machine.
    active = funded(w, 'secrets-active')
    raw += [active['spending_token'], active['recovery_credential']]
    # CNF-16, SEC-3: a private key that is sent for a public one is refused and is not repeated.
    private = token_hex(40)
    sent = dict(w.create_body(active), ssh_public_keys=['-----BEGIN OPENSSH PRIVATE KEY-----\n' + private])
    code, reply, _ = http(w.h.ports[4], 'POST', '/v1/machines', sent, active['spending_token'], 'secrets-private-key')
    assert (code, reply['error']['details']) == (400, dict(field='/ssh_public_keys/0')) and private not in json.dumps(reply), reply
    w.start_engine()
    # CNF-289, STO-50: none of the caller's own values outlives the purge of the request.
    own = dict(hostname='payload-host', user_data='payload-user-data', labels=dict(payload='payload-label'),
               ssh_public_keys=[SSH_KEY + ' payload@comment'])
    op = w.request('POST', '/v1/machines', dict(w.create_body(active), **own), active, 'secrets-create', status=202)['id']
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    purged, summary = json.loads(w.h.sql(f"SELECT jsonb_build_array(request IS NULL,request_summary) FROM provisiond.operations WHERE id='{op}'"))
    assert purged and not [v for v in ('payload', SSH_KEY.split()[1]) if v in json.dumps(summary)], summary
    assert set(summary) == {'kind', 'offer', 'setup_fee', 'first_unit', 'provider_account', 'correlator'}, sorted(summary)
    text = stored_and_logged(w)
    assert op in text['the store'] and {'primary.log', 'api-0.stdout', 'engine-0.stdout'} <= set(text), sorted(text)
    kept = [name for name, content in text.items() for value in [*raw, private] if value in content]
    assert not kept, ('API-39, SEC-3: a raw credential was kept', kept)
    hashed = [sha256(value.encode()).hexdigest() for value in raw[1:]]
    assert all(value in text['the store'] for value in hashed), 'STO-34: the hashes of the credentials in force'
    # The comparison is of the hash, and by the one function that takes the same time wherever they differ.
    source = (Path(__file__).parents[2] / 'src/api/mod.rs').read_text()
    body = source[source.index('async fn authenticate('):]
    assert 'digest.as_bytes().ct_eq(stored.as_bytes())' in body[:body.index('\n    }\n')]
    w.h.event('secrets_observed', refused=len(wrong), searched=sorted(text))


def no_address(w):
    """CNF-79: the limits on enrolment act on the caller's address, and neither the store nor a log has it."""
    def call(method, path, body=b'{}', token=None):
        connection = HTTPConnection('127.0.0.1', w.h.ports[4], timeout=8, source_address=(CALLER, 0))
        headers = {'Content-Type': 'application/json', **({'Authorization': 'Bearer ' + token} if token else {})}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        reply = response.status, json.loads(response.read())
        connection.close()
        return reply

    from workflow import PARAMETERS
    # API-50: the least read limit that this interval allows.
    limits = dict(POST=3, GET=180)
    w.restart_api(dict(PARAMETERS, write_limit=limits['POST'], read_limit=limits['GET'], rate_interval_ms=60_000))
    _, admission = call('POST', '/v1/enrol/token')
    code, tenant = call('POST', '/v1/enrol', json.dumps(dict(admission_token=admission['admission_token'])).encode())
    assert code == 200, tenant
    w.private.extend([admission['admission_token'], tenant['spending_token'], tenant['recovery_credential']])
    # API-36: first see each unauthenticated route refuse a credential within the source budget.
    unknown_write = ('POST', '/v1/deposits', b'{}', 'pvd_s_unknown')
    unknown_read = ('GET', '/v1/balance', b'', 'pvd_s_unknown')
    assert call(*unknown_write)[0] == call(*unknown_read)[0] == 401
    for request, usual in ((('POST', '/v1/enrol'), 400),
                           (('GET', '/v1/enrol/' + tenant['handle']), 200)):
        codes = [call(*request)[0] for _ in range(limits[request[0]] + 1)]
        assert usual in codes and codes[-1] == 429, ('API-36', request[:2], codes)
    # The same address has now exhausted both budgets, including on its credential routes.
    assert call(*unknown_write)[0] == call(*unknown_read)[0] == 429
    # Another address still has all of its own allowance.
    assert w.request('GET', '/v1/enrol/' + tenant['handle']) == {'status': 'pending'}
    connected = f"SELECT count(*) FROM provisiond.tenants WHERE id='{tenant['tenant_id']}'"
    assert w.h.sql(connected) == '1'
    w.restart_api()
    text = stored_and_logged(w)
    assert tenant['tenant_id'] in text['the store'] and {'primary.log', 'api-0.stdout', 'api-1.stdout'} <= set(text), sorted(text)
    found = [name for name, content in text.items() if CALLER in content]
    assert not found, ('API-36: the address of a caller was kept', found)
    w.h.event('caller_address_not_kept', searched=sorted(text), bytes=sum(map(len, text.values())))


def identifiers(w):
    """CNF-247: the service alone makes a tenant's identifier, and one that was given out is never given out again."""
    from workflow import PARAMETERS
    owned = lambda table, tenant: w.h.sql(f"SELECT count(*) FROM provisiond.{table} WHERE tenant_id='{tenant}'")
    wanted = str(uuid4())

    def enrol(headers=None, status=200, **more):
        token = w.request('POST', '/v1/enrol/token', {})['admission_token']
        code, reply, _ = http(w.h.ports[4], 'POST', '/v1/enrol', dict(admission_token=token, **more), key=wanted, headers=headers)
        assert code == status, reply
        w.private.extend([token, *(reply.get(name) for name in ('spending_token', 'recovery_credential') if name in reply)])
        return reply

    # DOM-1: a caller has no field for one, and what it sends beside the body changes nothing.
    for field in ('id', 'tenant_id', 'tenant', 'handle'):
        refused = enrol(status=400, **{field: wanted})['error']
        assert (refused['kind'], refused['details'].get('field')) == ('invalid_request', '/' + field), refused
    named = {'X-Provisiond-Tenant': wanted, 'X-Correlation-Id': wanted}
    tenant = enrol(named)
    assert wanted not in (tenant['tenant_id'], tenant['handle']), ('DOM-1: the identifier that the caller sent', tenant['tenant_id'])
    again = enrol(named)
    assert len({tenant['tenant_id'], again['tenant_id'], tenant['handle'], again['handle']}) == 4
    # API-34, STO-26/29: a signup that expires with a credit below the minimum is deleted. Its money keeps its name.
    deposit = w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'reaped-deposit')
    assert paid(w, tenant, deposit, 'reaped', 60)['credited_sats'] == 60 and w.request('GET', '/v1/enrol/' + tenant['handle']) == {'status': 'pending'}
    past = PARAMETERS['finality_seconds'] + 1
    w.h.sql(f"""UPDATE provisiond.deposits SET expires_at=clock_timestamp()-interval '{past} seconds' WHERE tenant_id='{tenant['tenant_id']}';
        UPDATE provisiond.enrolments SET expires_at=clock_timestamp()-interval '1 second' WHERE tenant_id='{tenant['tenant_id']}'""")
    eventually(lambda: w.h.sql(f"SELECT count(*) FROM provisiond.tenants WHERE id='{tenant['tenant_id']}'") == '0')
    assert [owned(t, tenant['tenant_id']) for t in ('enrolments', 'deposits', 'ledger_entries')] == ['0', '1', '1']
    # STO-26: the store keeps each identifier for ever, so no row can take one a second time.
    refusals = []
    for statement in ("INSERT INTO provisiond.tenant_identities(id) VALUES('{}')", "DELETE FROM provisiond.tenant_identities WHERE id='{}'",
                      "UPDATE provisiond.tenant_identities SET id='reused' WHERE id='{}'"):
        for role in ('app', 'migrator'):
            done = w.h.run(['psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p', str(w.h.nodes['primary']['port']), '-U', role,
                            '-d', 'postgres'], sql=statement.format(tenant['tenant_id']), ok=False)
            assert done.returncode == 3, (role, statement, done.stdout)
            refusals.append(done.stderr)
    assert all('tenant_identities_pkey' in text for text in refusals[:2]), refusals
    assert all('permission denied' in text or 'retained state cannot be removed' in text for text in refusals[2:]), refusals
    # Not by sampling: the one statement that gives an identifier out binds 122 bits of the system's random source (D-145).
    (minting,) = [text for text in (p.read_text() for p in (Path(__file__).parents[2] / 'src').rglob('*.rs')) if 'INTO provisiond.tenant_identities' in text]
    assert minting.count('INTO provisiond.tenant_identities') == minting.count('INTO provisiond.tenants(') == 1
    route = minting[minting.index('if act == Some(Act::Enrol) {'):]
    route = route[:route.index('if act == Some(Act::Enrolment) {')]
    assert re.findall(r'\bid = .*', route) == ['id = uuid::Uuid::new_v4().to_string();']
    assert '"INSERT INTO provisiond.tenant_identities(id) VALUES($1) RETURNING id",\n                &[&id],' in route
    # A newcomer has nothing of the one who left.
    newcomer = enrol()
    assert newcomer['tenant_id'] != tenant['tenant_id'] and [owned(t, newcomer['tenant_id']) for t in ('deposits', 'ledger_entries')] == ['0', '0']
    w.request('GET', '/v1/deposits/' + deposit['id'], tenant=newcomer, status=404)
    w.h.event('identifiers_observed', reaped=tenant['tenant_id'], refused=len(refusals), newcomer=newcomer['tenant_id'])


def late_assignment(w):
    """API-57, SEC-43, STO-36 (CNF-191): who gets which provider account, at once or after an account is healthy again."""
    from w5 import events
    from w6_startup import record_status
    accounts, sweep = ('sim-a', 'sim-b'), w.control/'hold-resolution-sweep'
    w.stop_engine()

    def assigned():
        rows = w.h.sql("SELECT tenant_id,provider_account FROM provisiond.tenant_provider_accounts ORDER BY tenant_id,assigned_at").splitlines()
        return [row.split('|') for row in rows]

    def spread():
        held = Counter(account for _, account in assigned())
        return abs(held['sim-a'] - held['sim-b']) <= 1
    for n in range(3):
        w.fund(w.enrol(), f'assigned-{n}')
        assert spread(), assigned()
    before = assigned()
    w.h.sql("UPDATE provisiond.provider_account_status SET status='account_unreachable'")
    waiting = [w.enrol() for _ in range(3)]
    for n, tenant in enumerate(waiting):
        w.fund(tenant, f'unassigned-{n}', assignment=False)
        assert w.request('GET', '/v1/enrol/' + tenant['handle']) == {'status': 'active'}
    assert {e['tenant'] for e in w.events('api', 'activation_without_healthy_assignment')} == {t['tenant_id'] for t in waiting}
    # Killed after both accounts are recorded healthy and before the pass that assigns.
    sweep.touch()
    engine = w.start_engine()
    eventually(lambda: any(e['hold'] == sweep.name for e in events(engine, 'test_held')))
    for account in accounts:
        record_status(w, account, 'healthy', 'assign-' + account)
    engine.kill()
    engine.wait(timeout=5)
    sweep.unlink()
    assert assigned() == before
    w.start_engine()
    eventually(lambda: len(assigned()) == len(before) + 3)
    w.stop_engine()
    assert spread() and {t for t, _ in assigned()} == {t for t, _ in before} | {t['tenant_id'] for t in waiting}
    for tenant in waiting:
        assert len(w.request('GET', '/v1/providers', tenant=tenant)['providers']) == 1
    # STO-36: a tenant whose only account is no longer healthy gets another one.
    record_status(w, 'sim-a', 'account_unreachable', 'assign-lost')
    w.start_engine()
    eventually(lambda: {t for t, account in assigned() if account == 'sim-b'} == {t for t, _ in assigned()})
    w.h.event('late_assignment_observed', assigned=assigned())


CALLERS = dict(w6_late_assignment=late_assignment, w6_identifiers=identifiers, w6_enrolment_secrets=secrets, w6_unauthenticated_writes=unauthenticated, w6_pending_surface=pending, w6_one_key=one_key, w6_no_caller_address=no_address)
