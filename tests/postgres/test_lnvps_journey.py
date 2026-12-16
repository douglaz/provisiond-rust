"""Offline checks for the stop lever and the LNVPS journey."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch
from uuid import UUID

import harness
from harness import Harness, eventually
from journey import Journey, LnvpsJourney, LnvpsWorkflow, appended_ledger
from runner import WARM_BUILD, checkout_identity, invocation, journey_target, worker_slot
from w5 import snapshot
from w6 import deletion, operator
from workflow import Workflow


def paid_reserve_after_worker(w, journey, upstream, expires, payment_hash):
    """OPS-33/LDG-39: continue from the matching paid provisioning step of the Rust case."""
    tenant = journey.tenant
    offer = journey.offer
    body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                max_commitment_sats=15_000)
    before = journey.money_rows()
    w.stop_engine()
    queued = w.request('POST', '/v1/machines', body, tenant, 'paid-gap-create', status=202)
    op = str(UUID(queued['id']))
    # PRV-9: only the first key is attributable to the create.
    upstream.keys.update({1: op, 2: op, 3: 'operator-fixture'})
    reserve = snapshot(w, op)['commitment']
    assert reserve['state'] == 'open' and reserve['reserved_sats'] >= 10_000
    # Age only this fixture's retained evidence past the 120s delivery and 900s negative windows.
    marked = datetime.now(timezone.utc) - timedelta(minutes=20)
    history = dict(ssh_key=dict(id=1), order=dict(vm_id='1', subscription_id='1'), invoice_requested={},
                   invoice=dict(provider_payment_id=payment_hash, decoded=dict(
                       payment_hash=payment_hash, amount_msat=10_000_000, expires_at=expires)),
                   payable=dict(status='payable'),
                   payment=dict(status='paid', payment_hash=payment_hash, amount_msat=10_000_000,
                                read_at=marked.isoformat()),
                   delivery_in_progress=dict(matched_in_progress=True))
    w.h.sql(f"""BEGIN;
        UPDATE provisiond.operations SET status='needs_reconciliation', request=NULL,
          claim_number=1, about_to_order_at='{marked}', mutation_wait_ended_at='{marked}' WHERE id='{op}';
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome,recorded_at)
          SELECT '{op}', key, value, '{marked}' FROM jsonb_each('{json.dumps(history)}'::jsonb);
        COMMIT;""")
    w.start_engine()

    def completed_read(status):
        seen = False
        for event in w.events('engine'):
            if event.get('event') == 'lnvps_request':
                seen |= journey.request_shape(event['request']) == ('GET', '/api/v1/vm/1', status)
            if seen and event.get('event') == 'account_pass_complete':
                return journey.steps_for(op)['resolution_read']

    for stage, code in [('incomplete', 200), ('outage', 503)]:
        upstream.stage = stage
        observed = eventually(lambda: completed_read(code))
        assert observed['matched_in_progress'] is True, f'{stage} cleared the paid match'
        assert snapshot(w, op)['commitment'] == reserve, f'{stage} released the reserve'
        assert journey.money_rows() == before
        assert upstream.deleted_keys == [], "PRV-9 retains a pending create's key"
    upstream.stage = 'delivered'
    eventually(lambda: journey.steps_for(op)['resolution_read'].get('machine', {}).get('expires') == expires)
    w.stop_engine()
    # API-58/OPS-27: the local fixture supplies an existing suspended tenant.
    # Hold the engine down so the settlement transaction alone can enqueue cleanup.
    w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
    path = f'/v1/operations/{op}/actions/resolve'
    body = dict(resolution='observed', external_id='1', operator_ref='paid-gap-fixture')
    response = operator(w, path, body, 'paid-gap-resolution')
    assert operator(w, path, body, 'paid-gap-resolution') == response
    final = snapshot(w, op)
    (debit,) = appended_ledger(before, journey.money_rows())
    assert final['operation']['resolution'] == 'observed'
    assert final['commitment']['state'] == 'open' and final['commitment']['reserved_sats'] == reserve['reserved_sats'] - 10_000
    assert debit['kind'] == 'first_unit_debit' and debit['amount_sats'] == -10_000
    assert final['machines'][0]['first_unit_debit_id'] == debit['id']
    cancellations = w.h.sql(f"""SELECT o.id FROM provisiond.operations o
        JOIN provisiond.episodes e ON e.id=o.episode_id AND e.current_operation_id=o.id
        JOIN provisiond.operations c ON c.machine_id=o.machine_id
        WHERE c.id='{op}' AND o.kind='delete' AND o.status='queued'
          AND o.requested_by='system' AND o.system_reason='tenant_suspended'
          AND e.key='delete' AND e.reasons ? 'tenant_suspended'""").splitlines()
    assert len(cancellations) == 1, 'OPS-27 must enqueue exactly one cancellation on suspended pay-first attach'
    w.h.event('ops33_ldg39_paid_gap', commitment_retained=True, first_unit_debit_sats=debit['amount_sats'])

    # The pinned provider keeps the registration while a VM references it.
    w.start_engine()
    eventually(lambda: upstream.vm_delete_started)
    pass_count = len(w.events('engine', 'account_pass_complete'))
    eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= pass_count + 2)
    assert upstream.deleted_keys == [], 'PRV-9 sweep must retain keys used by the provider VM'

    upstream.stage = 'gone'
    w.wait_status(cancellations[0], 'succeeded')
    pass_count = len(w.events('engine', 'account_pass_complete'))
    eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= pass_count + 2)
    assert upstream.deleted_keys == [1], "PRV-9 must sweep the settled operation's owned key once unbound"
    assert set(upstream.keys) == {2, 3}, 'PRV-9 must retain keys without registration evidence'


iteration_only = unittest.skipIf(os.environ.get('PROVISIOND_BLOCKING_UNITS') == '1',
                                 'real PostgreSQL journey runs in the iteration gate')


@contextmanager
def journey_database():
    cache = journey_target(os.environ.get('CARGO_TARGET_DIR', 'target'))
    ready = cache / WARM_BUILD / 'ready.json'
    prepared = ready.exists() and json.loads(ready.read_text())['source'] == checkout_identity()
    root = Path(os.environ['PROVISIOND_HARNESS_ROOT'])
    unit = os.environ['PROVISIOND_HARNESS_UNIT']
    with patch.multiple(harness, ROOT=root, UNIT=unit), \
            invocation(root, 1, journey_variant='default', prepared=prepared), worker_slot():
        yield Harness('journey', 20261124)


def disable_orders(w, account):
    w.stop_engine()
    w.stop_api()
    w.h.sql(f"""UPDATE provisiond.provider_accounts
        SET descriptor=jsonb_set(descriptor, '{{allow_orders}}', 'false')
        WHERE account='{account}'""")
    # Restart the API with the retained accounts, offers and machine rows.
    Workflow.launch_api(w)
    w.start_engine()


def assert_create_disabled(w, tenant, body):
    result = w.request('POST', '/v1/machines', body, tenant, 'stopped-new', status=501)
    error = result['error']
    assert error['kind'] == 'unsupported' and error['retryable'] is False
    assert error['details'] == dict(provider_account=tenant['account'], capability='provision_virtual')


class LnvpsJourneyTests(unittest.TestCase):
    @iteration_only
    def test_stop_lever_refuses_queued_simulator_order(self):
        # DOM-16 / OPS-43 / CNF-55: change only the persisted opt-in flag.
        with journey_database() as h:
            journey = Journey(h, 'journey_smoke', None, expected_findings=())
            try:
                journey.boot()
                journey.enrol()
                journey.fund()
                journey.order_claim_settlement()
                w, tenant = journey.workflow, journey.tenant
                account = tenant['account']
                observed = snapshot(w, journey.order)['machines'][0]['state_observed_at']
                w.stop_engine()
                body = w.create_body(tenant)
                queued = w.request('POST', '/v1/machines', body, tenant, 'stopped-queued', status=202)
                op = str(UUID(queued['id']))
                before = snapshot(w, op)
                assert before['operation']['status'] == 'queued' and before['operation']['claim_number'] == 0
                assert before['commitment']['state'] == 'open' and before['commitment']['reserved_sats'] > 0

                disable_orders(w, account)
                assert_create_disabled(w, tenant, body)
                assert w.request('POST', '/v1/machines', body, tenant, 'stopped-queued', status=202) == queued
                w.wait_status(op, 'failed')
                w.operation_reads(tenant, op, 'unsupported', details=dict(
                    provider_account=account, capability='provision_virtual'))
                after = snapshot(w, op)
                assert after['operation']['claim_number'] == 1 and after['operation']['about_to_order_at'] is None
                assert after['commitment']['state'] == 'closed' and after['commitment']['reserved_sats'] == 0
                assert not after['ledger'] and not after['machines']
                steps = [e['step'] for e in w.events('engine', 'dispatch_step') if e['operation'] == op]
                assert steps == [1, 2, 3]
                assert not [e for e in w.external()['events'] if e.get('command') == op]

                eventually(lambda: snapshot(w, journey.order)['machines'][0]['state_observed_at'] > observed)
                journey.delete()
                h.event('stop_lever_observed', queued_claim_steps=steps, new_create_refused=True,
                        queued_commitment_released=True, provider_order_count=1, refresh_and_delete=True)
            finally:
                self.assertTrue(journey.cleanup())

    @iteration_only
    def test_paid_reserve_survives_expiry_gap_through_settlement(self):
        expires = (datetime.now(timezone.utc) + timedelta(days=30)).replace(microsecond=0).isoformat()
        payment_hash = 'a' * 64
        upstream = SimpleNamespace(stage='incomplete', keys={}, deleted_keys=[], vm_delete_started=False)
        template = dict(id=1, name='Fixture monthly VM', region=dict(id=1),
                        cost_plan=dict(currency='BTC', amount=10_000_000, interval_amount=1, interval_type='month'))
        payments = dict(data=[dict(id=payment_hash, subscription_id=1, expires=expires, is_paid=True)],
                        total=1, limit=50, offset=0)
        vm = dict(id=1, template=template, image=dict(id=1), ssh_key=dict(id=1), subscription_id=1,
                  created=datetime.now(timezone.utc).isoformat(), mac_address='02:00:00:00:00:01',
                  status=dict(state='running'),
                  ip_assignments=[dict(ip='192.0.2.1/24')])

        class Provider(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_):
                pass

            def reply(self, status, value):
                encoded = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self):
                stage = upstream.stage
                if self.path == '/api/v1/ssh-key':
                    keys = [dict(id=key, name=name, vms=[1] if key == 1 and stage == 'delivered' else [])
                            for key, name in upstream.keys.items()]
                    self.reply(200, dict(data=keys))
                    return
                if self.path == '/api/v1/subscriptions/1/payments':
                    self.reply(200, payments)
                    return
                machine = dict(vm, expires=expires if stage == 'delivered' else None)
                data = {'/api/v1/vm': [machine] if stage == 'delivered' else [],
                        '/api/v1/vm/templates': dict(templates=[template]),
                        '/api/v1/account/credit': dict(balances=[], auto_apply=False),
                        '/api/v1/vm/1': machine if stage != 'gone' else None}.get(self.path)
                status = 503 if self.path == '/api/v1/vm/1' and stage == 'outage' else 200 if data is not None else 404
                self.reply(status, dict(data=data))

            def do_DELETE(self):
                if self.path == '/api/v1/vm/1':
                    upstream.vm_delete_started = True
                    self.reply(200, dict(data=None))
                elif self.path == '/api/v1/ssh-key/1' and upstream.stage == 'delivered':
                    self.reply(409, dict(data=None))
                elif self.path.startswith('/api/v1/ssh-key/'):
                    key = int(self.path.rsplit('/', 1)[1])
                    upstream.keys.pop(key, None)
                    upstream.deleted_keys.append(key)
                    self.reply(200, dict(data=None))
                else:
                    self.reply(404, dict(data=None))

        with journey_database() as h:
            path = h.root / 'fixture-signer'
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
                out.write(secrets.token_hex(32))
            args = SimpleNamespace(smoke=False, key_file=path, run_dir=h.root)
            journey = LnvpsJourney(h, args)
            try:
                h.release_port(h.ports[5])
                with ThreadingHTTPServer(('127.0.0.1', h.ports[5]), Provider) as server:
                    args.base_url = f'http://127.0.0.1:{server.server_port}'
                    thread = Thread(target=server.serve_forever)
                    thread.start()
                    try:
                        Journey.boot(journey)
                        journey.offer, = eventually(lambda: json.loads(h.sql(
                            "SELECT offers::text FROM provisiond.offer_listings WHERE provider_account='lab'") or '[]'))
                        journey.customer()
                        paid_reserve_after_worker(journey.workflow, journey, upstream, expires, payment_hash)
                    finally:
                        server.shutdown()
                        thread.join()
            finally:
                path.unlink(missing_ok=True)
                self.assertTrue(journey.cleanup())

    def test_engine_start_disables_the_simulator(self):
        workflow = LnvpsWorkflow.__new__(LnvpsWorkflow)
        workflow.h = SimpleNamespace(root=Path("fixture"), target=Path("fixture/target"),
                                     env={}, ports=list(range(25500, 25510)),
                                     passwords={"app": "fixture"}, event=Mock(), extra=[])
        workflow.quiesced = False
        workflow.defect = None
        workflow.children = []
        workflow.parameters = workflow.h.root / "parameters"
        workflow.control = workflow.h.root / "control"
        workflow.credentials = workflow.h.root / "credentials"
        workflow.builds = {"engine": {"features": []}}
        workflow.build_identity = Mock(return_value=workflow.builds["engine"])

        with patch.object(Path, "open", mock_open(read_data="restart_pass_complete")), \
                patch("workflow.subprocess.Popen") as launch:
            launch.return_value.poll.return_value = None
            self.assertIs(workflow.start_engine(), launch.return_value)

        launch.assert_called_once()
        env = launch.call_args.kwargs["env"]
        self.assertEqual(env["PROVISIOND_PROVIDER_SIMULATOR"], "")
        self.assertEqual(env["CREDENTIALS_DIRECTORY"], str(workflow.credentials))

    def test_expiry_command_only_gets_provider_identity_and_stage(self):
        journey = LnvpsJourney.__new__(LnvpsJourney)
        journey.args = SimpleNamespace(expire_command=Path(__file__), run_dir=Path.cwd())
        with patch("journey.subprocess.run") as run, \
                patch.dict("os.environ", {"PROVISIOND_HARNESS_UNIT": "fixture.service", "PGPORT": "25500"}):
            journey.move_provider_expiry("23", "stop")
            with self.assertRaises(AssertionError):
                journey.move_provider_expiry("23", "renew")
        run.assert_called_once()
        args, = run.call_args.args
        self.assertEqual(args, [Path(__file__).resolve(), "23", "stop"])
        self.assertNotIn("PGPORT", run.call_args.kwargs["env"])
        self.assertNotIn("PROVISIOND_HARNESS_UNIT", run.call_args.kwargs["env"])

    def test_credit_witness_requires_a_unique_btc_balance_and_opt_out(self):
        record = {"auto_apply": False, "balances": [{"currency": "BTC", "balance": 9_999_902}]}
        self.assertEqual(LnvpsJourney.btc_credit(record), 9_999_902)
        with self.assertRaises(AssertionError):
            LnvpsJourney.btc_credit(dict(record, auto_apply=True))
        with self.assertRaises(ValueError):
            LnvpsJourney.btc_credit(dict(record, balances=record["balances"] * 2))
