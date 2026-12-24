"""CNF-32 (OPS-12, SEC-27, LDG-20, PRV-9; ADR-0059): after a lost reply the system repeats a Lightning
invoice cancellation and an owned key registration's deletion, by exact identifier, and nothing else.

The fixtures count requests as they arrive, by kind and by the identifier each names. This prototype
sends no power call and no attachment release, so those two kinds are not exercised."""
from collections import Counter
import time
import unittest

from harness import eventually
from test_cleanup_journey import cleanup_workflow, hold_sweep, recorded_keys, registrations, settle
from test_lnvps_journey import account_passes, iteration_only, lnvps_database, submit_order
from w4_regressions import funded
from w6 import deletion, operation_state, proof
from workflow import http

PROVIDER_KINDS = {'/order': 'order', '/delete': 'delete_machine', '/keys/delete': 'delete_key'}


def rail_events(w):
    return http(w.h.ports[6], 'GET', '/inspect')[1]['events']


def requests(w):
    """Every counted mutation that reached the provider and the rail, as (kind, identifier)."""
    provider = [(PROVIDER_KINDS[e['path']], e.get('named', e['correlator'])) for e in w.external()['events']
                if e['stage'] == 'request_received' and e['path'] in PROVIDER_KINDS]
    return provider + [('cancel_invoice', e['destination']) for e in rail_events(w)
                       if e['stage'] == 'cancel_requested']


def violations(log, once, repeatable=()):
    """`once` names the requests that must arrive exactly once and `repeatable` the two allowed
    repeats. Any other request, or any other count, fails CNF-32."""
    counts = Counter(log)
    return ([entry for entry in counts if entry not in repeatable and entry not in once]
            + [entry for entry in once if counts[entry] != 1])


def restart_engine(w):
    w.engine.kill()
    w.engine.wait(timeout=5)
    w.start_engine()


@iteration_only
class RepeatJourneyTests(unittest.TestCase):
    def test_ambiguous_order_and_delete_are_sent_once(self):
        with cleanup_workflow() as w:
            hold_sweep(w, False)
            machines = []
            for arm in ('before', 'after'):
                tenant = funded(w, 'delete-' + arm)
                op = w.request('POST', '/v1/machines', w.create_body(tenant), tenant, 'create-' + arm,
                               status=202)['id']
                w.wait_status(op, 'succeeded')
                machines.append((tenant, operation_state(w, op)['machine']))
            buyers = [funded(w, 'order-' + arm) for arm in ('before', 'after')]
            w.stop_engine()
            sent = len(requests(w))
            unknown, once = [], []
            for (tenant, machine), reply in zip(machines, ('unknown', 'drop_reply')):
                op = deletion(w, tenant, machine['id'], 'repeat-delete')
                proof(w, op, delete=reply, direct='failed')
                unknown.append(op)
                once.append(('delete_machine', machine['external_id']))
            for tenant, reply in zip(buyers, ('drop_before_effect', 'drop_reply')):
                op = w.request('POST', '/v1/machines', w.create_body(tenant), tenant, 'repeat-order', status=202)['id']
                proof(w, op, order=reply, search='incomplete')
                unknown.append(op)
                once.append(('order', op))
            w.start_engine()
            for op in unknown:
                w.wait_status(op, 'needs_reconciliation')
            account_passes(w)
            restart_engine(w)
            account_passes(w)
            w.stop_engine()
            self.assertEqual([w.status(op) for op in unknown], ['needs_reconciliation'] * 4)
            # The sweep may delete the settled creates' keys: one unambiguous request each.
            log = [e for e in requests(w)[sent:] if e[0] != 'delete_key']
            self.assertEqual(violations(log, once), [])
            resources = w.external()['resources']
            self.assertEqual([m['external_id'] in resources for _, m in machines], [True, False])
            self.assertEqual([any(r['correlator'] == op for r in resources.values()) for op in unknown[2:]],
                             [False, True], 'one reply is lost on each side of the effect')

    def test_ambiguous_pay_first_invoice_is_requested_once(self):
        for point in ('before', 'after'):
            with self.subTest(point), lnvps_database() as (journey, upstream):
                w = journey.workflow
                invoice = ('GET', '/api/v1/vm/1/renew')
                upstream.invoice_issued, upstream.drop_reply = False, (*invoice, point)
                op = submit_order(journey, 'repeat-invoice')
                w.wait_status(op, 'needs_reconciliation')
                account_passes(w)
                restart_engine(w)
                account_passes(w)
                self.assertEqual(w.status(op), 'needs_reconciliation')
                self.assertEqual(upstream.invoice_issued, point == 'after')
                log = [('pay_first_invoice', '1')] * upstream.received[invoice]
                self.assertEqual(violations(log, [('pay_first_invoice', '1')]), [])

    def test_allowed_repeats_name_the_same_invoice_and_registration(self):
        with cleanup_workflow() as w:
            halt = 'UPDATE provisiond.funding_health SET solvency_halt='

            def rail(**control):
                http(w.h.ports[6], 'POST', '/control', control)

            for arm in ('payment', 'before', 'after'):
                tenant = w.enrol()
                deposit = w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, 'repeat-' + arm)
                invoice, path = deposit['lightning']['invoice'], '/v1/deposits/' + deposit['id']
                payment_hash = w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
                rail(cancel_fault=arm if arm != 'payment' else dict(settlement=dict(
                    rail='lightning', destination=invoice, payment_hash=payment_hash, amount_sats=60, settled=True,
                    preimage_known=True, settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))))
                sent = len(rail_events(w))
                w.h.sql(halt + 'true')
                eventually(lambda: any(e.get('reply_dropped') for e in rail_events(w)[sent:]))
                w.restart_api()
                if arm == 'payment':
                    eventually(lambda: w.request('GET', path, tenant=tenant)['credited_sats'])
                else:
                    eventually(lambda: w.request('GET', path, tenant=tenant)['lightning']['cancelled'])
                view = w.request('GET', path, tenant=tenant)
                paid = arm == 'payment'
                self.assertEqual((view['credited_sats'], view['lightning']['cancelled']), (60 if paid else 0, not paid))
                self.assertEqual(w.h.sql(f"""SELECT (SELECT count(*) FROM provisiond.payments WHERE deposit_id=d.id)
                    ||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id=d.id)
                    FROM provisiond.deposits d WHERE id='{deposit['id']}'"""), '1:1' if paid else '0:0')
                cancels = [e['destination'] for e in rail_events(w)[sent:] if e['stage'] == 'cancel_requested']
                self.assertEqual(violations([('cancel_invoice', i) for i in cancels], [],
                                            {('cancel_invoice', invoice)}), [])
                if not paid:
                    self.assertGreater(len(cancels), 1, 'the watcher repeats the ambiguous cancellation')
                w.h.sql(halt + 'false')

            # PRV-9: the registration survives a delete whose reply was lost, so the next complete pass
            # names it again by the identifier the provider gave it.
            op, _, external = settle(w, 'repeat-key')
            (key,) = registrations(w, op)
            fingerprint = registrations(w)[key]['fingerprint']
            self.assertEqual(recorded_keys(w, op), [key])
            w.provider_control(key_fault='drop_before_delete')
            hold_sweep(w, False)
            eventually(lambda: key not in registrations(w))
            account_passes(w)
            w.stop_engine()
            log = [e for e in requests(w) if e[0] != 'cancel_invoice' or e[1] == invoice]
            self.assertEqual(log.count(('delete_key', key)), 2)
            once = [('order', op)]
            repeatable = {('cancel_invoice', invoice), ('delete_key', key)}
            self.assertEqual(violations(log, once, repeatable), [])

            # Negatives: the counter refuses each forbidden request after the lost reply.
            complete = [*log, ('pay_first_invoice', '1'), ('delete_machine', external)]
            once += complete[-2:]
            self.assertEqual(violations(complete, once, repeatable), [])
            for wrong in (('cancel_invoice', invoice + '-other'), ('delete_key', key + '-other'),
                          ('delete_key', fingerprint), ('order', op), ('pay_first_invoice', '1'),
                          ('delete_machine', external)):
                with self.subTest(wrong=wrong):
                    self.assertEqual(violations([*complete, wrong], once, repeatable), [wrong])


if __name__ == '__main__':
    unittest.main()
