#!/usr/bin/env python3
"""The API and the engine on loopback, with their own PostgreSQL pair, taking deposits through a regtest network.

It needs `network.py start` in another terminal and `cargo build --bins`. It runs until Ctrl-C, and then
stops and removes everything it made. Each start is a new, empty ledger. Started by itself it has no
provider: it is for deposits and balances, and sells no machine. `lab.py` gives it a provider."""
import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time

from hetzner import Hetzner
from robot import RobotLab
from network import HOST, NodeError, die_with_parent, interrupted, private, until
import payer

REPOSITORY = Path(__file__).parents[2]
# OVR-19: every value is stated. They suit one person at a keyboard, and are not a deployment's.
PARAMETERS = dict(
    activation_sats=1000, deposit_seconds=3600, finality_seconds=600, tenant_seconds=10800, pending_limit=64,
    admission_delay_ms=50, admission_validity_seconds=60, admission_capacity=256, source_concurrency=2,
    read_limit=1000, write_limit=1000, created_limit=100, destroyed_limit=100, operator_resolution_limit=100,
    operator_retry_limit=100, operator_keep_limit=100, operator_suspension_limit=100, operator_account_status_limit=100, operator_billing_limit=100,
    spend_limit=1000000, ceiling_seconds=3600, rate_interval_ms=1000, retention_seconds=86400, receipt_seconds=86400,
    listing_age_seconds=3600, listing_refresh_seconds=1800, account_sweep_seconds=5, rederivation_seconds=3600,
    # LDG-40, D-133: no deposit or sale without a recent check of what is owed against what the nodes hold.
    channel_balance_treatment='exclude_encumbered', solvency_check_age_seconds=60,
    lightning_floor_sats=1, onchain_floor_sats=330, confirmation_depth=2,
    rates=dict(sources=[], staleness_seconds=3600, deviation_band_bps=500, cadence_seconds=300, currencies=dict(
        USD=dict(window_seconds=86400, quorum=3, minor_scale=2, haircut_bps=0),
        EUR=dict(window_seconds=86400, quorum=3, minor_scale=2, haircut_bps=0))))
# `fsync = off`: this database is thrown away, and shows nothing about surviving a crash.
SERVER = """listen_addresses = '{host}'
port = {port}
unix_socket_directories = ''
max_connections = 24
fsync = off
synchronous_commit = on
synchronous_standby_names = 'FIRST 1 (provisiond_sync)'
# A refused statement that sets a password is not copied to the log.
log_min_error_statement = panic
"""


class Service:
    def __init__(self, folder, network, port, provider=None, *, lightning_only=False):
        self.folder, self.network, self.port, self.provider = folder.absolute(), network.absolute(), port, provider
        self.lightning_only = lightning_only
        self.primary, self.standby, self.operator = port+1, port+2, port+3
        self.passwords = {role: secrets.token_hex(24) for role in ('administrator', 'replicator', 'migrator', 'app', 'payer')}
        self.children = []
        self.env = dict(os.environ, PGPASSFILE=str(self.folder/'pgpass'), PGCONNECT_TIMEOUT='2')

    def run(self, *command, text=None, env=None):
        result = subprocess.run(command, input=text, env=env or self.env, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise NodeError(f'{Path(command[0]).name}: {result.stderr.strip()[-600:]}')
        return result.stdout.strip()

    def sql(self, text, port=None):
        return self.run('psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-h', HOST, '-p', str(port or self.primary),
                        '-U', 'administrator', '-d', 'postgres', text=text)

    def launch(self, name, command, env=None):
        with (self.folder/f'{name}.out').open('w') as out, (self.folder/f'{name}.err').open('w') as err:
            process = subprocess.Popen(command, env=env or self.env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       preexec_fn=die_with_parent)
        self.children.append(process)
        return process

    def database(self):
        """STO-7: a primary, and the one synchronous standby without which nothing commits."""
        data, password = self.folder/'primary', self.folder/'password'
        password.write_text(self.passwords['administrator'])
        self.run('initdb', '-D', str(data), '-U', 'administrator', f'--pwfile={password}', '--auth=scram-sha-256',
                 '--no-locale', '--encoding=UTF8', '--no-sync')
        password.unlink()
        self.run('postgres', '--single', '-D', str(data), 'postgres',
                 text=f"CREATE ROLE replicator LOGIN REPLICATION PASSWORD '{self.passwords['replicator']}';\n")
        (data/'pg_hba.conf').write_text(f'host replication replicator {HOST}/32 scram-sha-256\n'
                                        f'host all all {HOST}/32 scram-sha-256\n')
        (self.folder/'pgpass').write_text(''.join(f'{HOST}:*:*:{r}:{p}\n' for r, p in self.passwords.items()))
        for name, port in (('primary', self.primary), ('standby', self.standby)):
            folder = self.folder/name
            if name == 'standby':
                source = f'host={HOST} port={self.primary} user=replicator'
                self.run('pg_basebackup', '-d', source+' dbname=postgres', '-D', str(folder), '-X', 'stream',
                         '--checkpoint=fast', '--no-password', '--no-sync')
                (folder/'standby.signal').touch()
                (folder/'postgresql.auto.conf').write_text(
                    f"primary_conninfo = '{source} application_name=provisiond_sync passfile={self.folder}/pgpass'\n")
            (folder/'postgresql.conf').write_text(SERVER.format(host=HOST, port=port))
            self.launch(name, ['postgres', '-D', str(folder)])
            until(lambda: self.sql('SELECT 1', port), 60, f'the {name} starts')
        until(lambda: self.sql("SELECT 1 FROM pg_stat_replication WHERE sync_state='sync'"), 60, 'the standby follows')
        # STO-13: the application may not log in while the schema is made.
        self.sql(f"CREATE ROLE migrator LOGIN PASSWORD '{self.passwords['migrator']}'; "
                 f"CREATE ROLE app NOLOGIN PASSWORD '{self.passwords['app']}';")
        self.sql((REPOSITORY/'tests/postgres/privileges.sql').read_text())
        self.run(self.binary('migrate'), env=self.settings('migrator'))
        self.sql('ALTER ROLE app LOGIN')

    @staticmethod
    def binary(name):
        return str(Path(os.environ.get('CARGO_TARGET_DIR', REPOSITORY/'target'))/'debug'/name)

    def settings(self, role):
        # The address holds this role's own password. The file with every login is not for the service.
        env = {name: value for name, value in self.env.items() if name != 'PGPASSFILE'}
        return dict(env, PROVISIOND_PROFILE='local-simulator', PROVISIOND_APPLICATION_ROLES='app',
                    PROVISIOND_DATABASE_URL=f'host={HOST} port={self.primary} user={role} '
                                            f'password={self.passwords[role]} dbname=postgres sslmode=disable',
                    PROVISIOND_STANDBY_NAME='provisiond_sync', PROVISIOND_STANDBY_ROLE='replicator',
                    PROVISIOND_STANDBY_ADDRESS=HOST)

    def start(self, wait=lambda: None):
        """`wait` is called once the database is there, before the API and the engine."""
        self.folder.mkdir(parents=True, mode=0o700)
        os.umask(0o077)
        self.database()
        wait()
        parameters = self.folder/'parameters.json'
        venues = isinstance(self.provider, (Hetzner, RobotLab))
        settings = dict(PARAMETERS, rates=self.provider.rates()) if venues else PARAMETERS
        if isinstance(self.provider, RobotLab):
            settings = dict(settings, listing_refresh_seconds=5)
        parameters.write_text(json.dumps(settings))
        settings = dict(self.settings('app'), PROVISIOND_LOCAL_PARAMETERS=str(parameters))
        credentials = self.folder/'credentials'
        credentials.mkdir()
        if self.provider is not None:
            self.provider_account(credentials)
        operator = self.operator_settings() if self.provider is not None or self.lightning_only else {}
        rail = (dict(PROVISIOND_RAIL_LIGHTNING=str(self.network/'service/rail-lightning.json'),
                     PROVISIOND_ENROLMENT='invitation') if self.lightning_only
                else dict(PROVISIOND_RAIL_NODES=str(self.network/'service/rail-nodes.json')))
        self.component('api', 'api_listening', dict(
            settings, **operator, **rail, PROVISIOND_API_LISTEN=f'{HOST}:{self.port}',
            CREDENTIALS_DIRECTORY=str(self.network/'service/credentials')))
        self.component('engine', 'restart_pass_complete', dict(
            settings, **(self.provider.engine() if venues else {}), PROVISIOND_STARTUP_WAIT_MS='500', PROVISIOND_PROVIDER_SIMULATOR='',
            CREDENTIALS_DIRECTORY=str(credentials)))
        until(lambda: self.sql('SELECT 1 FROM provisiond.funding_health WHERE solvency_checked_at IS NOT NULL'), 30,
              'the first check of the holdings is complete')
        if venues:
            (currency,) = self.provider.rates()['currencies']
            # It takes `quorum` readings, one each `cadence_seconds`.
            until(lambda: self.sql(f"SELECT 1 FROM provisiond.rate_at('{currency}',now()) WHERE available"),
                  30+4*self.provider.rates()['cadence_seconds'],
                  'there is a price of a bitcoin')

    def component(self, name, ready, env):
        process = self.launch(name, [self.binary(name)], env)

        def started():
            if process.poll() is not None:
                raise SystemExit(f'the {name} did not start: '+(self.folder/f'{name}.err').read_text().strip())
            return ready in (self.folder/f'{name}.out').read_text()
        until(started, 30, f'the {name} starts')

    def provider_account(self, credentials):
        """Install the provider account and its local credential."""
        account = self.provider.account()
        private(credentials/account['credential_name'], self.provider.credential())
        self.sql("INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) "
                 f"VALUES('{self.provider.name}',true,'{json.dumps(account)}')")
        if account['kind'] == 'lnvps':
            self.sql(payer.ROLE.format(password=self.passwords['payer']))

    def operator_settings(self):
        private(self.folder/'operator-token', secrets.token_hex(32))
        authority = self.folder/'operator-authority.json'
        authority.write_text(json.dumps([dict(principal='operator', token_env='OPERATOR_TOKEN', admin=True)]))
        return dict(PROVISIOND_OPERATOR_LISTEN=f'{HOST}:{self.operator}', PROVISIOND_OPERATOR_AUTHORITY=str(authority),
                    OPERATOR_TOKEN=(self.folder/'operator-token').read_text())

    def stop(self):
        for process in reversed(self.children):
            if process.poll() is None:
                process.send_signal(signal.SIGINT if 'postgres' in process.args[0] else signal.SIGTERM)
                try:
                    process.wait(30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--network', type=Path, required=True, help='the folder that `network.py start` was given')
    parser.add_argument('--dir', type=Path, required=True, help='the service\'s own folder; this command makes it')
    parser.add_argument('--port', type=int, default=25490, help='the first of 3 free ports, or 4 with --lightning-only (default: 25490)')
    parser.add_argument('--lightning-only', action='store_true', help='use the shared gRPC rail and require invitations')
    args = parser.parse_args()
    if not (args.network/'network.json').exists():
        parser.error(f'no network runs in {args.network}')
    if args.dir.exists():
        parser.error(f'{args.dir} exists already; name a new folder')
    if not Path(Service.binary('api')).exists():
        parser.error('no binaries; run `cargo build --bins` first')
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    service = Service(args.dir, args.network, args.port, lightning_only=args.lightning_only)
    started = time.monotonic()
    try:
        service.start()
        print(f'ready in {time.monotonic()-started:.0f} s: http://{HOST}:{args.port}', flush=True)
        if args.lightning_only:
            print(f'operator   http://{HOST}:{service.operator}, with the token in {service.folder}/operator-token', flush=True)
        while all(child.poll() is None for child in service.children):
            time.sleep(.5)
        print('a process stopped by itself; see the end of its output below', file=sys.stderr)
        print(*((service.folder/f'{name}.err').read_text()[-2000:] for name in ('api', 'engine')), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('stopped', flush=True)
        return 0
    finally:
        service.stop()
        shutil.rmtree(service.folder, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
