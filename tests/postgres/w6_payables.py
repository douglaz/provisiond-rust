"""API-66/67, WIR-53/54, STO-57: recording what the provider bills (CNF-309)."""
from concurrent.futures import ThreadPoolExecutor
import json

from harness import eventually
from w6_extension import buy
from workflow import http, trace_events

ACCOUNT = '/v1/provider-accounts/sim-a'
RECORD, READ = ACCOUNT + '/actions/record-billing', ACCOUNT + '/billing'
RECEIPT = 'INSERT INTO provisiond.idempotency_records'
# WIR-53's two requests; the void names its target below.
INVOICE = dict(kind='invoice', currency='USD', amount_minor=4200, provider_ref='invoice-2026-09', billing_period='2026-09',
               occurred_at='2026-10-02T00:00:00Z', voids_row_id=None, operator_ref='opref-billing-19')
VOID = dict(kind='void', currency='USD', amount_minor=None, provider_ref=None, billing_period=None,
            occurred_at='2026-10-03T00:00:00Z', voids_row_id=None, operator_ref='opref-billing-20')
PAYMENT = dict(INVOICE, kind='payment', amount_minor=4200, provider_ref='payment-1', billing_period=None)


def recording(w):
    from w6 import operator
    h = w.h
    w.start_engine()
    buy(w, 'billing')
    w.stop_engine()
    rows = lambda: {r['id']: r for r in json.loads(h.sql("SELECT COALESCE(jsonb_agg(to_jsonb(b)),'[]') FROM provisiond.provider_billing b"))}
    receipts = lambda: json.loads(h.sql("SELECT COALESCE(jsonb_object_agg(key,response_body),'{}') FROM provisiond.idempotency_records WHERE resource_kind='provider_billing'"))
    # Everything a recording must leave alone: operations, ledger, commitments and the provider.
    others = lambda: (h.sql("""SELECT (SELECT count(*) FROM provisiond.operations),
        (SELECT md5(COALESCE(jsonb_agg(to_jsonb(l) ORDER BY l.id),'[]')::text) FROM provisiond.ledger_entries l),
        (SELECT md5(COALESCE(jsonb_agg(to_jsonb(c) ORDER BY c.id),'[]')::text) FROM provisiond.commitments c)"""), len(w.external()['events']))
    untouched = others()
    assert h.sql("SELECT count(*) FROM provisiond.commitments WHERE state='open'") != '0'

    def record(key, body, status=200, path=RECORD):
        return operator(w, path, body, key, status)

    def refused(key, body, status, details, path=RECORD):
        before = rows(), receipts()
        error = record(key, body, status, path)['error']
        assert (error['kind'], error['details']) == ({400: 'invalid_request', 409: 'conflict'}[status], details), error
        assert (rows(), receipts()) == before, 'a refusal stores nothing'

    def killed(key, body, statement, direction, stored):
        """The API stops at `statement`; the client gets no reply."""
        before = rows(), receipts()
        gate = h.proxy.arm(statement, direction)
        with ThreadPoolExecutor(1) as pool:
            try:
                reply = pool.submit(http, h.ports[7], 'POST', RECORD, body, w.operator_tokens[0], key)
                gate.wait()
                w.api.kill()
                w.api.wait(timeout=5)
            finally:
                gate.release()
            assert reply.exception(), 'the reply is lost'
        w.reserve_api_ports()
        w.launch_api()
        after = rows(), receipts()
        assert [len(a) - len(b) for a, b in zip(after, before)] == [stored, stored], (key, before, after)
        assert after[1].keys() - before[1].keys() == ({key} if stored else set())
        # SEC-32 (D-131): the change that stands without a reply left its record before the COMMIT.
        dead = [c for c in w.children if getattr(c, 'name', None) == 'api'][-2]
        last = [e for e in trace_events(dead.log) if e.get('verb') == 'record-billing'][-1:]
        assert (last != [] and last[0]['event'] == 'audit_before_commit') == bool(stored), last

    def lost_reply(key, body):
        # The row and its receipt commit together or not at all.
        killed(key, body, RECEIPT, 'send', 0)
        killed(key, body, 'COMMIT', 'commit_reply', 1)
        stored = receipts()[key]
        for _ in range(2):
            assert record(key, body) == stored, 'the replay is the stored result'
        assert stored['row']['id'] in rows()
        refused(key, dict(body, operator_ref='another'), 409, dict(reason='idempotency_mismatch'))
        return stored

    # LDG-40, LDG-65: the pool is halted and USD has no rate. Recording is accounting and goes on.
    h.sql("UPDATE provisiond.funding_health SET solvency_halt=true; UPDATE provisiond.rates SET available=false WHERE currency='USD'")
    state = dict(reason='state')
    invoice = lost_reply('bill-invoice', INVOICE)
    assert invoice['true_up_minor'] == 4200 and {k: invoice['row'][k] for k in INVOICE} == INVOICE, invoice
    payment = lost_reply('bill-payment', PAYMENT)
    originals = rows()
    refused('import-again', INVOICE, 409, state)
    refused('import-again', PAYMENT, 409, state)
    void = lost_reply('billing-void', dict(VOID, voids_row_id=invoice['row']['id']))
    assert void['true_up_minor'] is None and payment['true_up_minor'] is None

    # A reference stays taken after its void. The correction has its own and names the original.
    refused('import-again', INVOICE, 409, state)
    corrected = record('bill-corrected', dict(INVOICE, amount_minor=4100, provider_ref='invoice-2026-09-b', operator_ref='invoice-2026-09'))
    assert corrected['true_up_minor'] == 4100
    refused('void-again', dict(VOID, voids_row_id=invoice['row']['id']), 409, state)
    for target, change, path in ((void, {}, RECORD), (payment, dict(currency='EUR'), RECORD), (payment, {}, RECORD.replace('sim-a', 'sim-b'))):
        refused('void-invalid', dict(VOID, voids_row_id=target['row']['id'], **change), 400, dict(field='/voids_row_id'), path)

    # Two imports of one document at once.
    twice = dict(INVOICE, provider_ref='invoice-2026-10', billing_period='2026-10')
    before = len(rows())
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda key: http(h.ports[7], 'POST', RECORD, twice, w.operator_tokens[0], key)[:2], ('import-a', 'import-b')))
    (_, loser), = [r for r in replies if r[0] != 200]
    assert sorted(code for code, _ in replies) == [200, 409] and loser['error']['details'] == state, replies
    assert len(rows()) == before + 1

    # A month without a document, a credit note, and what no kind admits.
    zero = record('bill-zero', dict(INVOICE, amount_minor=0, provider_ref='operator-made-2026-08', billing_period='2026-08'))
    credit = record('bill-credit', dict(INVOICE, amount_minor=-300, provider_ref='credit-2026-10', billing_period='2026-10'))
    assert (zero['row']['amount_minor'], credit['row']['amount_minor']) == (0, -300)
    valid = dict(invoice=dict(INVOICE, provider_ref='unused'), payment=dict(PAYMENT, provider_ref='unused'),
                 void=dict(VOID, voids_row_id=payment['row']['id']))
    target, wrong = payment['row']['id'], dict(
        invoice=dict(amount_minor=[None], provider_ref=[None, ''], billing_period=[None, '2026-13'], voids_row_id=[payment['row']['id']]),
        payment=dict(amount_minor=[None, 0, -1], provider_ref=[None, ''], billing_period=['2026-09'], voids_row_id=[payment['row']['id']]),
        void=dict(amount_minor=[0], provider_ref=['unused'], billing_period=['2026-09'], voids_row_id=[None]))
    for kind, fields in wrong.items():
        for field, values in fields.items():
            for value in values:
                refused('invalid-fields', dict(valid[kind], **{field: value}), 400, dict(field='/' + field))
        # Every nullable field is explicit.
        for field in fields:
            refused('invalid-fields', {k: v for k, v in valid[kind].items() if k != field}, 400, dict(field='/' + field))

    # No customer reaches either route, and the public listener serves neither to anyone.
    customer = w.enrol()['spending_token']
    stored = rows(), receipts()
    for port, token in ((7, customer), (4, customer), (4, w.operator_tokens[0]), (4, None)):
        for method, path, body in (('POST', RECORD, valid['payment']), ('GET', READ, None)):
            code, value, headers = http(h.ports[port], method, path, body, token, 'customer-billing' if body else None)
            assert (code, value['error']['kind']) == (404, 'not_found') and not [k for k in headers if k.startswith('Access-Control-')], (port, method, value)
    for path in (RECORD, READ):
        code, _, headers = http(h.ports[4], 'OPTIONS', path)
        assert code == 404 and not [k for k in headers if k.startswith('Access-Control-')], headers
    assert (rows(), receipts()) == stored

    # The store itself refuses to change or remove a row.
    for change in ('UPDATE provisiond.provider_billing SET amount_minor=1', 'DELETE FROM provisiond.provider_billing',
                   'TRUNCATE provisiond.provider_billing CASCADE'):
        for role in ('administrator', 'app'):
            assert h.sql(f"SET ROLE {role}; {change}", ok=False) in ('SET', ''), change
    assert rows().items() >= originals.items() and rows() == stored[0], 'originals stay byte-identical'
    assert others() == untouched, 'no operation, provider call, balance or commitment changed'
    h.event('w6_billing_recorded', rows=rows(), receipts=receipts())
    # Withdraw what is left, so later cases find the pool as it was.
    voided = {r['voids_row_id'] for r in rows().values()}
    for row in [r for r in rows().values() if r['kind'] != 'void' and r['id'] not in voided]:
        record('withdraw-' + row['id'], dict(VOID, voids_row_id=row['id']))
    h.sql("UPDATE provisiond.funding_health SET solvency_halt=false; UPDATE provisiond.rates SET available=true WHERE currency='USD'")


PAYABLES = dict(w6_billing_records=recording)
