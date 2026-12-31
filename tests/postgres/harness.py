#!/usr/bin/env python3
"""STO-7/STO-54: isolated two-node physical replication and archive drill.

All servers are supervised children of this foreground process in its capped cgroup.
No component is started on a promoted or restored history.
"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import tomllib

from runner import BLOCKING_CLEANUP_SECONDS, source_digest

SPEC = 'faa3d3e04c6377ce6ae703a92482a42c6d6a0371'
# The loopback address every fixture node, proxy and component listens on.
LOOPBACK = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, 'big'))
# The caller's capped unit and its private, owned run directory (outside git and /tmp).
ROOT = Path(os.environ['PROVISIOND_HARNESS_ROOT'])
UNIT = os.environ['PROVISIOND_HARNESS_UNIT']
assert ROOT.is_absolute() and not str(ROOT).startswith('/tmp/') and UNIT.endswith('.service')


def cap_check():
    assert Path('/proc/self/cgroup').read_text().strip().endswith('/' + UNIT)
    end = os.environ.get('PROVISIOND_BLOCKING_SMOKE_END')
    timeout = None if end is None else float(end) - BLOCKING_CLEANUP_SECONDS - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise SystemExit(124)
    try:
        r = subprocess.run(['systemctl', '--user', 'show', UNIT, '--property=MemoryMax',
                            '--property=MemorySwapMax', '--property=OOMPolicy'],
                           capture_output=True, text=True, check=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SystemExit(124)
    assert set(r.stdout.splitlines()) == {'MemoryMax=17179869184', 'MemorySwapMax=0',
                                        'OOMPolicy=continue'}, r.stdout


def check_port_range():
    """STO-7 fixture isolation: listener slots must exclude ephemeral ports."""
    first,last=map(int,Path('/proc/sys/net/ipv4/ip_local_port_range').read_text().split())
    if first<=25999 and last>=25500:
        raise ValueError(f'harness ports overlap kernel ephemeral range {first}..{last}; require 25500..25999 outside it')


def free_port(port):
    assert 25500 <= port <= 25999
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('127.0.0.1', port))


def allocation():
    """Required private ten-port allocation, validated before starting any child."""
    check_port_range()
    raw = os.environ.get('PROVISIOND_HARNESS_PORT_BASE', '')
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError('PROVISIOND_HARNESS_PORT_BASE must be an integer')
    base = int(raw)
    if base not in range(25500, 26000, 10):
        raise ValueError('ten harness ports require a slot base in 25500..25990')
    return list(range(base, base + 10))


def preflight_ports():
    ports = allocation()
    for port in ports:
        free_port(port)
    return ports


def eventually(check, seconds=20):
    end = time.monotonic() + seconds
    last = None
    while time.monotonic() < end:
        try:
            last = check()
            if last:
                return last
        except (subprocess.SubprocessError, OSError):
            pass
        time.sleep(.05)
    raise AssertionError(f'condition did not activate within {seconds}s; last={last!r}')


def within(cmd, statement, env, end, workers):
    """Run `cmd` with `statement` on its standard input, waiting until monotonic time `end`
    at most (STO-7 fixture, D-119). Returns the completed process; raises TimeoutExpired.

    No user-space code can promise that nothing happens after a deadline under arbitrary
    descheduling, so the deadline is a decision point, as for `Session::check`'s message:

    - The statement is written only if the worker decided to write it before `end`, under
      `gate`, the lock under which the wait marks itself gone at `end`. Whatever is decided
      after that is never sent. A write decided in time can still happen after `end`.
    - Late results are never counted: a result that arrives at or after `end` is discarded,
      and the wait raises TimeoutExpired.
    - No unbounded wait: `gate` is held only to decide, never across a launch, a write or a
      wait. Immediately before starting a worker, the wait refuses to start it when no time
      is left; it joins it only for the time left after starting it, since starting a thread
      is scheduler latency. Teardown joins workers under a bound (`reap`).

    At `end` the wait kills the child if the worker has registered it. The worker registers
    its child under `gate` as soon as the launch returns and kills it itself if the wait is
    gone, so a child launched late is killed without its statement; the worker reaps it.
    """
    data = statement.encode()
    assert len(data) <= select.PIPE_BUF  # a write this short to an empty pipe never blocks
    gate = threading.Lock()
    shared = dict(state='open', child=None)  # 'open', then 'written' or 'gone', once
    outcome = {}
    def run():
        try:
            read, write = os.pipe()
            try:
                try:
                    child = subprocess.Popen(cmd, stdin=read, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, env=env, text=True)
                finally:
                    os.close(read)
                with gate:
                    shared['child'] = child
                    if shared['state'] == 'open' and time.monotonic() < end:
                        shared['state'] = 'written'
                    written = shared['state'] == 'written'
                if written:
                    try:
                        os.write(write, data)
                    except BrokenPipeError:
                        pass
                else:
                    child.kill()
            finally:
                os.close(write)
            stdout, stderr = child.communicate()
            outcome['result'] = subprocess.CompletedProcess(cmd, child.returncode, stdout, stderr)
        except BaseException as error:
            outcome['error'] = error
        outcome['at'] = time.monotonic()
    worker = threading.Thread(target=run, daemon=True)
    # Checked immediately before the start: building the worker takes time too.
    if end - time.monotonic() <= 0:
        raise subprocess.TimeoutExpired(cmd[0], 0)
    workers.append(worker)
    worker.start()
    worker.join(max(0, end - time.monotonic()))
    if worker.is_alive() or outcome.get('at', end) >= end:
        with gate:
            if shared['state'] == 'open':
                shared['state'] = 'gone'
            child = shared['child']
        if child is not None:
            child.kill()
        raise subprocess.TimeoutExpired(cmd[0], max(0, end - time.monotonic()))
    if 'error' in outcome:
        raise outcome['error']
    return outcome['result']


REAP_SECONDS = 5


def reap(workers):
    """Join the statement workers `within` started, all within REAP_SECONDS; return those
    still running. Each child has finished or was killed at its deadline, so only a worker
    whose launch has not returned can still run; it kills and reaps its child itself."""
    end = time.monotonic() + REAP_SECONDS
    stuck = []
    while workers:
        worker = workers.pop()
        worker.join(max(0, end - time.monotonic()))
        if worker.is_alive():
            stuck.append(worker)
    return stuck


class CommandFailure(AssertionError):
    """A supervised fixture command that exited nonzero (pvr-6qvp).

    `summary` names the program, its port and whether the client failed to
    connect, without statement text or values, so sanitized evidence keeps it.
    """
    def __init__(self, cmd, result):
        super().__init__(f'{cmd[0]} exited {result.returncode}: {result.stderr}')
        port = cmd[cmd.index('-p') + 1] if '-p' in cmd else None
        self.summary = dict(program=Path(cmd[0]).name, exit_status=result.returncode, port=port,
                            connection_failure='connection to server' in result.stderr,
                            connection_timeout='timeout expired' in result.stderr)


class Harness:
    def __init__(self, phase, seed):
        cap_check()
        self.ports = preflight_ports()
        os.umask(0o077)
        ROOT.mkdir(parents=True, exist_ok=True)
        self.phase, self.seed = phase, seed
        self.events, self.commands, self.results, self.nodes = [], [], [], {}
        self.workers = []
        self.retired_authorities = set()
        self.started = time.monotonic()
        self.port_reservations = {}
        self.root = Path(tempfile.mkdtemp(prefix=f'{phase}-', dir=ROOT))
        self.passwords = {r: secrets.token_hex(24) for r in
                          ['replicator', 'administrator', 'migrator', 'app', 'observer', 'denied']}
        self.pgpass = self.root / 'pgpass'
        self.target = self.root/'target'
        self.archive = self.root / 'archive'
        self.env = dict(os.environ, PGPASSFILE=str(self.pgpass), PGCONNECT_TIMEOUT='2', CARGO_TARGET_DIR=str(self.target))
        self.config = dict(synchronous_commit='on', synchronous_standby_names='FIRST 1 (provisiond_sync)',
                           max_connections=24, shared_buffers='32MB', wal_level='replica',
                           archive_mode='on', restart_after_crash='on', ports=self.ports[:3],bootstrap_readiness_seconds=60,postgres_stop_wait_seconds=60,bootstrap_command_seconds=180,
                           authentication='scram-sha-256 loopback only', standby_role='replicator')
        if phase in ('checks','commits','regressions','corrections','core','workflow','default-workflow','w5','w6','w7','journey','regtest','purchase'):
            self.config['store'] = dict(read_pool=1,write_pool=1,statement_ms=1000,lock_ms=500,
                idle_transaction_ms=1000,call_ms=2000,check_ms=3000,checkout_ms=250,
                keepalive_idle_seconds=2,keepalive_interval_seconds=1,keepalive_count=2,
                isolation='read committed',search_path='pg_catalog,fixture',stop_fixture_ms=1000,
                transport='direct TCP; loopback proxy for faults; sslmode=disable')
            self.config['ports'].append(self.ports[3])
        if phase in ('core','workflow','default-workflow','w5','w6','w7','journey','regtest','purchase'):
            self.config['engine']=dict(workers=3,write_pool=3,compatibility_read_pool=1,
                startup_lock_outside_pool=True,startup_wait_ms=500,store_retry_ms=2000,stop_record_ms=1000,
                startup_lock_keepalives=dict(idle_seconds=2,interval_seconds=1,count=2,profile_assignment="shared with pooled local values"),
                runtime_build=dict(features=["store-test-hooks"],target_directory=str(self.target)),
                migration_lock_ms=500,migration_lock_retries=2,schema_version=5,semantic_version=5,notice_cap=16)
        self.pgpass.write_text(''.join(f'127.0.0.1:*:*:{r}:{p}\n' for r, p in self.passwords.items()))
        self.pgpass.chmod(0o600)
        self.archive.mkdir()
        self.event('invocation', seed=seed, specification=SPEC, phase=phase,
                   configuration=json.loads(json.dumps(self.config)),
                   configuration_sha256=hashlib.sha256(json.dumps(self.config, sort_keys=True).encode()).hexdigest())
        self.source = self.run(['git', 'rev-parse', 'HEAD']).stdout.strip()
        self.dirty = bool(self.run(['git','status','--porcelain','--','.',':(exclude)evidence/**']).stdout.strip())
        self.tree, self.source_files = source_digest()
        self.versions = {}
        for name, cmd in {
            'postgres': ['postgres','--version'], 'pg_ctl':['pg_ctl','--version'],
            'pg_basebackup':['pg_basebackup','--version'], 'psql':['psql','--version'],
            'pg_verifybackup':['pg_verifybackup','--version'], 'initdb':['initdb','--version'],
            'nix':['nix','--version'], 'rustc':['rustc','--version'], 'cargo':['cargo','--version'],
            'python':['python3','--version'], 'os':['uname','-sm'],
        }.items():
            self.versions[name] = self.run(cmd).stdout.strip()
        self.versions['crates'] = {p['name']:p['version'] for p in tomllib.loads(Path('Cargo.lock').read_text())['package']}
        self.versions['postgres_path'] = str(Path(shutil.which('postgres')).resolve())
        self.versions['nixpkgs'] = 'aff8a0b28396750446e5537a96461bc4facdb287:postgresql_18'
        # Keep currently unused server slots out of this run's outgoing client
        # source-port selection. No socket listens or impersonates PostgreSQL.
        try:
            for port in self.ports:
                self.reserve_port(port)
        except BaseException:
            for port in list(self.port_reservations):
                self.release_port(port)
            raise
        self.event('allocation_reserved',ports=self.ports)

    def reserve_port(self,port):
        assert port in self.ports
        if port in self.port_reservations:
            return
        reservation=socket.socket()
        try:
            reservation.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            reservation.bind(('127.0.0.1',port))
        except BaseException:
            reservation.close()
            raise
        self.port_reservations[port]=reservation

    def release_port(self,port):
        reservation=self.port_reservations.pop(port,None)
        if reservation:
            reservation.close()

    def event(self, kind, **data):
        e = dict(event=kind, timestamp=time.time(), elapsed=time.monotonic()-self.started, **data)
        self.events.append(e)
        with (self.root / 'events.jsonl').open('a') as f:
            f.write(json.dumps(e, sort_keys=True)+'\n')

    def run(self, cmd, *, sql=None, ok=True, timeout=45, end=None):
        # SQL/passwords are intentionally omitted from command manifests.
        # With `end`, the command runs under `within`, bounded by that monotonic deadline.
        from runner import reuse_build
        cached = reuse_build(self,cmd) if os.environ.get('PROVISIOND_HARNESS_INVOCATION') else None
        if cached is not None:
            self.commands.append(dict(command=cached.args,exit_status=0))
            return cached
        try:
            if end is None:
                r = subprocess.run(cmd, input=sql, env=self.env, capture_output=True, text=True, timeout=timeout)
            else:
                r = within(cmd, sql, self.env, end, self.workers)
        except subprocess.TimeoutExpired:
            self.commands.append(dict(command=cmd, exit_status=None, result='inconclusive',reason='supervised command timed out; its child was killed and is reaped' if end is not None else 'supervised command timed out; subprocess.run killed and waited for its child'))
            raise
        self.commands.append(dict(command=cmd, exit_status=r.returncode))
        with (self.root / 'commands.log').open('a') as f:
            f.write(json.dumps(cmd)+'\n'+r.stdout+r.stderr+f'\nstatus={r.returncode}\n')
        if ok and r.returncode != 0:
            raise CommandFailure(cmd, r)
        return r

    def sql(self, sql, node='primary', role='administrator', ok=True, timeout=12, port=None, end=None):
        # pvr-ytnq: a wait under an absolute limit passes the time left to it as `timeout`.
        # `port` is test setup only: it sends the statement through the harness proxy instead,
        # in plaintext as the proxy requires (the components connect with sslmode=disable too).
        database = 'postgres' if port is None else 'dbname=postgres sslmode=disable gssencmode=disable'
        port = self.nodes[node]['port'] if port is None else port
        return self.run(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1',
                         '-p',str(port),'-U',role,'-d',database], sql=sql, ok=ok, timeout=timeout, end=end).stdout.strip()

    def init(self):
        data = self.root / 'primary'
        pw = self.root / 'init-password'
        pw.write_text(self.passwords['administrator'])
        self.run(['initdb','-D',str(data),'-U','administrator','--pwfile='+str(pw),
                  '--auth=scram-sha-256','--no-locale','--encoding=UTF8'],timeout=self.config['bootstrap_command_seconds'])
        # Offline cluster initialization, before any server accepts connections.
        # Like initdb's catalog initialization, this creates only the replication
        # identity. synchronous_commit stays on; no component or migration exists.
        self.run(['postgres','--single','-D',str(data),'postgres'],
                 sql=f"CREATE ROLE replicator LOGIN REPLICATION PASSWORD '{self.passwords['replicator']}';\n",timeout=self.config['bootstrap_command_seconds'])
        (data / 'pg_hba.conf').write_text(
            'host replication replicator 127.0.0.1/32 scram-sha-256\n'
            'host all all 127.0.0.1/32 scram-sha-256\n')
        self.configure(data, self.ports[0])
        self.nodes['primary'] = dict(data=data, port=self.ports[0])
        self.start('primary')
        self.backup('standby', standby=True)
        self.nodes['standby'] = dict(data=self.root/'standby', port=self.ports[1])
        self.configure(self.root/'standby', self.ports[1])
        self.start('standby')
        eventually(lambda: self.sql("SELECT count(*)=1 FROM pg_stat_replication WHERE application_name='provisiond_sync' AND sync_state='sync' AND state='streaming'")=='t')
        # pvr-7na6: a commit of the preparation waits for the standby, and a full machine can hold that up.
        long = self.config['bootstrap_command_seconds']
        setup = '\n'.join(f"CREATE ROLE {r} LOGIN NOSUPERUSER PASSWORD '{self.passwords[r]}';" for r in self.passwords if r not in ('replicator','administrator'))
        self.sql(setup,timeout=long)
        self.sql('GRANT pg_read_all_stats TO observer;',timeout=long)
        self.identity()
        names=['synchronous_commit','synchronous_standby_names','max_connections','superuser_reserved_connections',
               'wal_level','archive_mode','archive_command','restart_after_crash','listen_addresses','port','shared_buffers',
               'tcp_keepalives_idle','tcp_keepalives_interval','tcp_keepalives_count','lc_messages']
        literals=','.join("'"+name+"'" for name in names)
        observed=json.loads(self.sql(f'SELECT json_object_agg(name,setting)::text FROM pg_settings WHERE name IN ({literals})'))
        observed['archive_command']=observed['archive_command'].replace(str(self.root),'<owned-run>')
        assert observed['synchronous_commit']=='on' and observed['synchronous_standby_names']=='FIRST 1 (provisiond_sync)'
        assert observed['archive_mode']=='on' and observed['restart_after_crash']=='on'
        self.config['effective_primary']=observed
        self.event('effective_configuration_observed',configuration=observed,
                   sha256=hashlib.sha256(json.dumps(observed,sort_keys=True).encode()).hexdigest())
        self.sql('CREATE SCHEMA fixture AUTHORIZATION migrator; GRANT USAGE ON SCHEMA fixture TO app;',timeout=long)
        self.sql('CREATE TABLE fixture.destinations(id integer PRIMARY KEY, destination text NOT NULL); GRANT SELECT, INSERT, UPDATE ON fixture.destinations TO app;',role='migrator',timeout=long)
        self.event('bootstrap_complete', maintenance_mode_exception=False,
                   bootstrap_role='initdb administrator; offline replication identity only',
                   backup_name='bootstrap_backup', designated_name='provisiond_sync')

    def configure(self, data, port):
        (data / 'postgresql.conf').write_text(f"""
listen_addresses = '127.0.0.1'
port = {port}
unix_socket_directories = ''
shared_buffers = '32MB'
max_connections = 24
max_wal_senders = 5
wal_level = replica
wal_keep_size = '128MB'
track_commit_timestamp = on
synchronous_commit = on
synchronous_standby_names = 'FIRST 1 (provisiond_sync)'
restart_after_crash = on
archive_mode = on
archive_command = 'test ! -f {self.archive}/%f && cp %p {self.archive}/%f'
logging_collector = off
log_line_prefix = '%m [%p] '
lc_messages = 'C'
wal_receiver_status_interval = '100ms'
tcp_keepalives_idle = 2
tcp_keepalives_interval = 1
tcp_keepalives_count = 2
""")

    def start(self, name, role='administrator'):
        cap_check()
        assert name not in self.retired_authorities, 'STO-54 old authority launch identity is fenced'
        n = self.nodes[name]
        self.release_port(n['port'])
        free_port(n['port'])
        log = (self.root / f'{name}.log').open('ab', buffering=0)
        readiness_started=time.monotonic()
        n['process'] = subprocess.Popen(['postgres','-D',str(n['data'])], env=self.env,
                                         stdout=log, stderr=log)
        n['command'] = dict(command=['postgres','-D',str(n['data'])],exit_status=None)
        self.commands.append(n['command'])
        log.close()
        eventually(lambda: self.sql('SELECT 1',node=name,role=role,ok=False)=='1',seconds=self.config['bootstrap_readiness_seconds'])
        self.event('server_started', node=name, pid=n['process'].pid, port=n['port'],bootstrap_readiness_seconds=self.config['bootstrap_readiness_seconds'],readiness_elapsed_seconds=time.monotonic()-readiness_started)

    def stop(self, name, mode='fast'):
        n = self.nodes[name]
        if n.get('process') and n['process'].poll() is None:
            self.run(['pg_ctl','-D',str(n['data']),'stop','-m',mode,'-w','-t',str(self.config['postgres_stop_wait_seconds'])],timeout=75)
            status=n['process'].wait(timeout=5)
            n['command']['exit_status']=status
            self.event('server_stopped', node=name, mode=mode,exit_status=status)
        elif n.get('process'):
            status=n['process'].returncode
            n['command']['exit_status']=status
            assert status==0, f'owned server {name} exited unexpectedly: {status}'
        if not any(other['port']==n['port'] and other.get('process') and other['process'].poll() is None for other in self.nodes.values()):
            self.reserve_port(n['port'])

    def crash_backend(self, pid):
        # Harness-only deliberate crash, validated against this owned postmaster.
        parent = int(Path(f'/proc/{pid}/stat').read_text().split(') ',1)[1].split()[1])
        assert parent == self.nodes['primary']['process'].pid
        assert self.sql(f'SELECT count(*) FROM pg_stat_activity WHERE pid={pid}') == '1'
        self.event('fault_requested', fault='owned_backend_crash', pid=pid)
        os.kill(pid, signal.SIGKILL)
        eventually(lambda: self.sql('SELECT 1',ok=False)=='1')
        self.event('fault_activated', fault='owned_backend_crash', pid=pid,
                   postmaster_pid=self.nodes['primary']['process'].pid)

    def backup(self, name, standby=False, source='primary'):
        dest = self.root / name
        assert not dest.exists(), 'backup destination must be fresh and invocation-owned'
        self.owned_extra_paths = getattr(self, 'owned_extra_paths', [])
        self.owned_extra_paths.append(dest)
        source_port = self.nodes[source]['port']
        source_system = self.sql('SELECT system_identifier FROM pg_control_system()', node=source)
        source_timeline = self.sql('SELECT timeline_id FROM pg_control_checkpoint()', node=source)
        started=time.monotonic()
        self.event('backup_requested', destination=name, source=source, source_system_identifier=source_system,
                   source_timeline=source_timeline, wal_mode='stream', application_name='bootstrap_backup',command_bound_seconds=self.config['bootstrap_command_seconds'])
        self.run(['pg_basebackup','-d',f'host=127.0.0.1 port={source_port} user=replicator dbname=postgres application_name=bootstrap_backup',
                  '-D',str(dest),'-X','stream','--checkpoint=fast','--no-password'],timeout=self.config['bootstrap_command_seconds'])
        self.run(['pg_verifybackup',str(dest)],timeout=self.config['bootstrap_command_seconds'])
        provenance=self.root/(name+'-backup-manifest.json')
        provenance.write_bytes((dest/'backup_manifest').read_bytes())
        manifest = json.loads(provenance.read_text())
        assert str(manifest['System-Identifier']) == source_system
        self.event('backup_provenance_retained',path=str(provenance),sha256=hashlib.sha256(provenance.read_bytes()).hexdigest(),
                   source=source, system_identifier=source_system, wal_ranges=manifest['WAL-Ranges'])
        if standby:
            (dest/'standby.signal').touch()
            # Set the final application name and authenticated role before startup.
            (dest/'postgresql.auto.conf').write_text(
                f"primary_conninfo = 'host=127.0.0.1 port={source_port} user=replicator application_name=provisiond_sync passfile={self.pgpass}'\n")
        self.event('backup_complete', destination=name, source=source, verified=True,
                   maintenance_session_closed=True, maintenance_mode_exception=False,
                   elapsed_seconds=time.monotonic()-started)

    def wait_for_standby_flush(self, primary='primary', *, target=None):
        """Wait for the designated standby to report a specified or sampled WAL position (STO-7).

        The same rule as Session::check (D-119): if the first observation falls
        short, flush one WAL message once so a record the target cuts can complete.
        One 20-second deadline, started before the target is sampled, covers the
        sample, the first observation, the message and the later polling. Each
        statement runs under `within` against that deadline: no statement starts after
        it, and the wait stops waiting at it, however long launching psql and killing
        and reaping it take. No observation counts once the deadline has passed, and no
        pause runs past it. A statement that fails or exits nonzero is not an
        observation, and polling goes on.
        """
        end = time.monotonic() + 20
        def left():
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f'standby flush of {target} not observed within 20s')
            return remaining
        def sql(statement):
            left()
            try:
                result = self.sql(statement, node=primary, end=end)
            except subprocess.TimeoutExpired:
                left()
                raise
            left()
            return result
        failed = (subprocess.SubprocessError, OSError, CommandFailure)
        def reached():
            try:
                return sql(f"SELECT count(*)=1 FROM pg_stat_replication WHERE application_name='provisiond_sync' AND usename='replicator' AND client_addr='{LOOPBACK}' AND sync_state='sync' AND flush_lsn >= '{target}'::pg_lsn")=='t'
            except failed:
                return False
        if target is None:
            target = sql('SELECT pg_current_wal_flush_lsn()')
        if not reached():
            try:
                sql("SELECT pg_logical_emit_message(false,'provisiond-fixture',''::text,true)")
            except failed:
                pass
            while not reached():
                time.sleep(min(.05, left()))
        return target

    def identity(self, primary='primary', standby='standby'):
        target = self.wait_for_standby_flush(primary)
        p = self.sql('SELECT system_identifier FROM pg_control_system()', node=primary)
        s = self.sql('SELECT system_identifier FROM pg_control_system()',node=standby)
        assert p == s
        assert self.sql('SELECT pg_is_in_recovery()',node=standby) == 't'
        self.event('identity_catchup', primary=primary, standby=standby, system_identifier=p, sampled_primary_flush=target,
                   standby_system_identifier=s, authenticated_role='replicator',
                   primary_checkpoint=self.sql('SELECT timeline_id, redo_lsn FROM pg_control_checkpoint()', node=primary),
                   standby_checkpoint=self.sql('SELECT timeline_id, redo_lsn FROM pg_control_checkpoint()',node=standby),
                   provenance='verified pg_basebackup from this primary; exclusive run-owned data and credentials')

    def fence_authority(self, name, workflow):
        """STO-54: local-only fence over the complete owned component inventory."""
        node = self.nodes[name]
        connection_log = self.root / (name + '-fence-session.stdout')
        connection_error = self.root / (name + '-fence-session.stderr')
        with connection_log.open('w') as out, connection_error.open('w') as err:
            retained = subprocess.Popen(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1',
                '-p',str(node['port']),'-U','app','-d','postgres'],env=self.env,
                stdin=subprocess.PIPE,stdout=out,stderr=err,text=True)
        self.extra.append(retained)
        retained.stdin.write('SELECT pg_backend_pid();\n'); retained.stdin.flush()
        eventually(lambda: connection_log.read_text().strip())
        workflow.quiesced = True
        inventory = [p for p in self.extra if getattr(p, 'name', None) in ('api', 'engine')]
        assert set(inventory) == {p for p in workflow.children if getattr(p, 'name', None) in ('api', 'engine')}
        for process in inventory:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        assert all(p.poll() is not None for p in inventory)
        # Recovery leaves the public listeners down while checked DB sessions
        # are opened. Keep their ports out of ephemeral client allocation too.
        self.reserve_port(self.ports[4])
        if workflow.operator_env:
            self.reserve_port(self.ports[7])
        self.event('components_quiesced', inventory=[dict(component=p.name, pid=p.pid, exit_status=p.returncode) for p in inventory],
                   restart_prevented=True, complete_inventory=True)
        # STO-7: what was acknowledged before the old authority ends. `retained` compares it.
        import oracle
        self.acknowledged = oracle.translate(oracle.read(self))[0]
        self.stop(name)
        retained.communicate('SELECT 1;\n', timeout=5)
        assert retained.returncode != 0, 'STO-54 existing old-authority session must fail'
        quarantine = self.root / (node['data'].name + '-quarantined')
        assert not quarantine.exists()
        node['data'].rename(quarantine)
        node['data'] = quarantine
        self.retired_authorities.add(name)
        refused = self.run(['psql', '-XAt', '-h', '127.0.0.1', '-p', str(node['port']),
                            '-U', 'app', '-d', 'postgres', '-c', 'SELECT 1'], ok=False)
        assert refused.returncode != 0, 'STO-54 fenced authority must refuse new component connections'
        try:
            self.start(name)
        except AssertionError as error:
            assert str(error) == 'STO-54 old authority launch identity is fenced'
        else:
            raise AssertionError('STO-54 fenced authority must refuse normal relaunch')
        self.event('authority_fenced', node=name, quarantine=str(quarantine), new_connection_exit=refused.returncode,
                   existing_connection_exit=retained.returncode, old_identity_relaunch_refused=True, local_only=True)

    def drill(self):
        self.init()
        self.sql("INSERT INTO fixture.destinations VALUES (1,'archive-before')", role='app')
        eventually(lambda: self.sql('SELECT count(*) FROM fixture.destinations',node='standby')=='1')
        self.stop('standby')
        # Rebuild with no acknowledgement partner and without an ordinary SQL commit.
        self.backup('rebuilt', standby=True)
        self.nodes['retired'] = self.nodes.pop('standby')
        self.nodes['standby'] = dict(data=self.root/'rebuilt',port=self.ports[1])
        self.configure(self.root/'rebuilt',self.ports[1])
        self.start('standby')
        self.identity()
        self.results.append(dict(test='W1-bootstrap-rebuild-replication',result='pass',
                                 establishes='fresh/rebuilt physical standby, authenticated identity/provenance and sampled prefix'))
        self.backup('restore-backup')
        self.sql("INSERT INTO fixture.destinations VALUES (2,'archive-after-unique-fixture')",role='app')
        # This row is outside the base backup: recovery must fetch the archived segment.
        self.sql('SELECT pg_switch_wal()')
        eventually(lambda: self.sql('SELECT archived_count > 0 FROM pg_stat_archiver')=='t')
        self.stop('standby')
        self.stop('primary')
        restore = self.root/'restored'
        shutil.copytree(self.root/'restore-backup',restore)
        # Force archive replay for WAL produced after backup; do not use streaming.
        self.configure(restore,self.ports[2])
        (restore/'postgresql.auto.conf').write_text(f"restore_command = 'cp {self.archive}/%f %p'\n")
        (restore/'standby.signal').touch()
        self.nodes['restored'] = dict(data=restore,port=self.ports[2])
        self.start('restored')
        eventually(lambda: self.sql("SELECT destination FROM fixture.destinations WHERE id=2",node='restored')=='archive-after-unique-fixture')
        self.event('archive_restore_observed', fixture='id=2 created after base backup',
                   replay_lsn=self.sql('SELECT pg_last_wal_replay_lsn()',node='restored'),
                   components='stopped; no incident or product startup claimed')
        self.run(['pg_ctl','-D',str(restore),'promote','-w','-t','15'])
        assert self.sql('SELECT pg_is_in_recovery()',node='restored')=='f'
        self.event('operator_promotion_complete', components='stopped')
        self.results.append(dict(test='W1-archive-restore-operator-promotion',result='pass',
                                 establishes='post-backup fixture recovered from archived WAL; explicit infrastructure-only promotion'))
        import threading
        sys.path.insert(0,'tests/support')
        from pause import Simulator
        for kind in ['provider','rail']:
            simulator=Simulator()
            replies=[]
            worker=threading.Thread(target=lambda:replies.append(simulator.call()))
            worker.start()
            try:
                assert simulator.acceptance.reached.wait(3) and not simulator.accepted
                self.event('simulator_pause_observed',simulator=kind,point='acceptance')
                simulator.acceptance.release.set()
                assert simulator.reply.reached.wait(3) and simulator.accepted and not replies
                self.event('simulator_pause_observed',simulator=kind,point='reply')
            finally:
                simulator.acceptance.release.set()
                simulator.reply.release.set()
                worker.join(timeout=3)
            assert not worker.is_alive() and replies==['simulated reply']
        self.results.append(dict(test='simulator-acceptance-reply-pauses',result='pass',
                                 establishes='deterministic local provider/rail hooks only; no external effects'))


    def cleanup_paths(self):
        paths = {n['data'] for n in self.nodes.values()}
        paths.update(self.root/n for n in ['primary','restored','restore-backup','standby','rebuilt'])
        paths.update(getattr(self,'owned_extra_paths',[]))
        return paths | {self.target, self.archive}

    def tenant_lock_traffic(self):
        """CNF-217, LDG-69: no transaction that holds a tenant's lock (LDG-35) claims an operation, and with it a
        machine (OPS-8). A provider call inside any transaction is refused by the component's one permit (CNF-298)."""
        held,locks,claims,inside=set(),0,0,0
        for event in self.events:
            if event['event']!='send_requested':continue
            query,session=event['query'],event['session']
            if re.match(r'BEGIN|COMMIT|ROLLBACK(?! TO)',query):held.discard(session)
            elif '/* LDG-35 */' in query:held.add(session);locks+=1
            elif query.startswith("UPDATE provisiond.operations SET status='running',claim_number="):
                claims+=1
                inside+=session in held
        self.event('tenant_lock_traffic_observed',tenant_locks=locks,claims=claims,claims_inside=inside)
        return ['CNF-217: a claim inside a transaction that holds a tenant lock'] if inside else []

    def cleanup(self):
        errors=self.tenant_lock_traffic()
        # No fixture statement may outlive its wait into teardown. A worker still launching psql
        # does not hold up server shutdown; it is recorded, and kills its child itself.
        stuck = reap(getattr(self, 'workers', []))
        if stuck:
            self.event('statement_workers_unreaped', count=len(stuck))
            errors.append(f'{len(stuck)} statement worker(s) still launching at teardown')
        if hasattr(self,'probes'):
            from scenarios import cleanup_clients
            errors.extend(cleanup_clients(self))
        for name in list(self.nodes):
            try:
                self.stop(name)
            except Exception as e:
                errors.append(f'{name}: {e}')
        # Remove only explicitly registered data owned by this invocation, after assertions.
        for path in sorted(self.cleanup_paths()):
            if path.exists() and not errors:
                shutil.rmtree(path)
                self.event('cleanup_removed', path=str(path))
        startup_binary=self.config.get('workflow',{}).get('builds',{}).get('default_startup_api')
        if startup_binary:
            startup=Path(startup_binary['executable']).parent.parent
            used=any(e['event']=='workflow_binary_started' and e.get('executable')==str(startup/'debug/api') and e.get('features')==[] for e in self.events)
            removed=not startup.exists() and not self.target.exists()
            self.event('startup_build_cleanup_observed',default_binary_used=used,
                       normal_target_removed=not self.target.exists(),startup_target_removed=not startup.exists())
            if not used or not removed:
                errors.append('isolated startup build output must be used and removed after child completion')
        for path in [self.pgpass,self.root/'init-password']:
            if path.exists():
                path.unlink()
        for port in list(self.port_reservations):
            self.release_port(port)
        self.event('allocation_released',ports=self.ports)
        self.event('cleanup_complete', result='fail' if errors else 'pass', errors=errors,
                   raw_evidence=str(self.root))
        return not errors

    def manifest(self, status, *, journey=None):
        # Raw protocol/application streams stay under the private owned root.
        # The repository receives consequential, credential-redacted observations.
        observations=[]
        for event in self.events:
            if event['event'] in ('send_requested','bytes_transmitted'):
                continue
            value=dict(event)
            if event['event']=='protocol_response':
                if 'store COMMIT' not in event.get('query',''):
                    continue
            if 'query' in value:
                value['statement_kind']='COMMIT' if 'store COMMIT' in value['query'] else 'read-only check' if 'store ' in value['query'] else 'fixture statement'
                del value['query']
            observations.append(value)
        raw=self.root/'events.jsonl'
        manifest=dict(result=status, specification_commit=SPEC, implementation_commit=self.source,
                    tested_source_sha256=self.tree, source_files=self.source_files, source_dirty=self.dirty,
                    seed=self.seed, versions=self.versions, configuration=self.config,
                    configuration_sha256=hashlib.sha256(json.dumps(self.config,sort_keys=True).encode()).hexdigest(),
                    command=['nix','develop','--command','python3',*sys.argv], commands=self.commands,
                    scenarios=self.results, events=observations, raw_evidence=str(self.root),
                    trace=dict(path=str(raw),sha256=hashlib.sha256(raw.read_bytes()).hexdigest()),
                    external_provider_rail_evidence='independent durable W6 simulator evidence; no real effects' if self.phase=='w6' else 'regtest nodes on loopback; coins without value' if self.phase=='regtest' else 'regtest nodes and the real provider software in a closed virtual machine; coins without value' if self.phase=='purchase' else 'simulator only; no real effects' if self.phase in ('core','workflow','default-workflow','journey') else 'not applicable: no external effects',
                    limitations=['local processes only; no separate-host durability or fencing proof',
                                 'no product recovery incidents; W6 simulator reconciliation only; no general meter or production alarms',
                                 'DB-10 full saturation: not run (W8)'])
        if journey is not None:
            manifest['journey'] = journey
        encoded=json.dumps(manifest)
        for password in self.passwords.values():
            encoded=encoded.replace(password,'<redacted>')
        # Repository evidence carries no host-local paths.
        encoded=encoded.replace(str(ROOT),'<run-dir>').replace(str(Path.cwd()),'<repo>')
        return json.loads(encoded)


def main():
    from runner import DEFAULT_JOBS
    from journey import CASES as JOURNEY_CASES, TOOL_DEFECTS as JOURNEY_TOOL_DEFECTS
    REGTEST_CASES = ['regtest_'+name for name in __import__('regtest_journey').CASES]
    PURCHASE_CASES = ['purchase_'+name for name in __import__('purchase_journey').CASES]
    ap=argparse.ArgumentParser()
    ap.add_argument('--phase',choices=['w1','checks','commits','regressions','corrections','core','controls','workflow','default-workflow','w5','w6','w7','journey','regtest','purchase','all','iteration'],default='all')
    ap.add_argument('--case',choices=list(JOURNEY_CASES)+REGTEST_CASES+PURCHASE_CASES+__import__('w7').CASES+__import__('w6').CASES+__import__('w5').CASES+['journey_controls','w7_controls','w6_controls','w5_controls','w4_controls','session','transaction','runtime','cancelled','execute_cancel','checkout','caller_sql','commit_setting','notices','notice_sticky','verify_cancel','partial_record','message_ack','check_message','deposit_cut','message_paused','message_cancelled','message_decided','message_stalled_trace','admission_latency','receiver_slow_exit','migrations','money','claims','generation','stops','external','claim_cancel','defer_cancel','licensing_stop','outcome_stop','replacement_outcome','deadline','lock_observers','terminal_zero','terminal_capacity','loss_stop','queued_claim','queued_claim_pool','displaced_record','surface','predispatch','startup','w4_create_replay','w4_concurrent_admission','w4_drop_reply','w4_atomic','w4_ack','w4_overload','w4_search_error','w4_verify_stop','w4_search_stop','w4_get_stop','w4_lock_dispatch','w4_query','w4_record','w4_default','w4_redaction','w4_ceilings','w4_halt','w4_forward','w4_live_stop','w4_price','w4_empty_data','w4_spend','w4_abandon','w4_unauth','w4_pacing','w4_token_pacing','w4_settlement','w4_watch_expiry','w4_enrolment_limits_expiry','w4_guards','w4_suspended_attach','w4_no_rate','w4_no_rate_absent','w4_stop_cost','w4_regressions','w4_reserve_record','w4_rate_record','w4_conversion_record','w4_offer_record','w4_underpayment','w4_overpayment','w4_operator_hiding','w4_api_startup','w4_api_idle','w4_api_checkout','w4_enrolment_retry','w4_api_commit','w4_observation','w4_preflight','w4_restart_error','w4_stop_error','w4_simulator','w4_expiry','w4_provider_refusal','w4_provider_ambiguity','w4_mixed_pacing','w4_read_deadline','w4_retention','w4_retention_scale','w4_retention_reads','w4_balance_snapshot','w4_pools_engine_periodic','w4_pools_engine_workers','w4_pools_api_write','w4_pools_api_read','w4_pools_api_served_write','w4_pools_api_served_read','w4_pools_housekeeping_lock','w4_api_faults','w4_listing_fresh','w4_listing_publication','w4_listing_stop','w4_listing_setting','w4_listing_pool_workers','w4_listing_pool_held'],help='select one case (required for journey)')
    ap.add_argument('--defect', choices=[*JOURNEY_TOOL_DEFECTS,'execute_cancel','checkout','caller_sql','commit_setting','notices','notice_sticky','verify_cancel','generation','claim_guard','payment_atomic','claim_cancel','defer_cancel','licensing_stop','outcome_stop','replacement_outcome','deadline','lock_observers','surface','predispatch','startup_order','terminal_zero','terminal_capacity','loss_stop','queued_claim','queued_claim_pool','displaced_record','lock_record_reset','w4_atomic','w4_ack','w4_overload','w5_generation','w5_checkout','w5_blind_retry','w5_stop_reset','w5_observer_run','w6_blind_repeat','w6_non_exact','w6_release_timeout','w6_skip_startup','w6_one_channel','w6_incomplete_complete','w7_retry_reset','w7_lossless_restart','w7_no_ack','w7_supersession_inherits','w7_finite_guess'])
    ap.add_argument('--order',choices=list(__import__('w6').ORDERS),default='listed',help='order in which the W6 cases start')
    ap.add_argument('--jobs',type=int,default=DEFAULT_JOBS,help='global isolated worker bound (default: 6)')
    ap.add_argument('--seed',type=int,default=20261105)
    ap.add_argument('--evidence',type=Path)
    args=ap.parse_args()
    if not 1<=args.jobs<=50:ap.error('--jobs must be in 1..50')
    cases={
        'w5':set(__import__('w5').CASES),
        'w6':set(__import__('w6').CASES),
        'w7':set(__import__('w7').CASES),
        'journey':set(JOURNEY_CASES),
        'regtest':set(REGTEST_CASES),
        'purchase':set(PURCHASE_CASES),
        'controls':{'w4_controls','w5_controls','w6_controls','w7_controls','journey_controls'},
        'workflow':{'w4_create_replay','w4_concurrent_admission','w4_drop_reply','w4_atomic','w4_ack','w4_overload','w4_search_error','w4_verify_stop','w4_search_stop','w4_get_stop','w4_lock_dispatch','w4_query','w4_record','w4_default','w4_redaction','w4_ceilings','w4_halt','w4_forward','w4_live_stop','w4_price','w4_empty_data','w4_spend','w4_abandon','w4_unauth','w4_pacing','w4_token_pacing','w4_settlement','w4_watch_expiry','w4_enrolment_limits_expiry','w4_guards','w4_suspended_attach','w4_no_rate','w4_no_rate_absent','w4_stop_cost','w4_regressions','w4_reserve_record','w4_rate_record','w4_conversion_record','w4_offer_record','w4_underpayment','w4_overpayment','w4_operator_hiding','w4_api_startup','w4_api_idle','w4_api_checkout','w4_enrolment_retry','w4_api_commit','w4_observation','w4_preflight','w4_restart_error','w4_stop_error','w4_simulator','w4_expiry','w4_provider_refusal','w4_provider_ambiguity','w4_mixed_pacing','w4_read_deadline','w4_retention','w4_retention_scale','w4_retention_reads','w4_balance_snapshot','w4_pools_engine_periodic','w4_pools_engine_workers','w4_pools_api_write','w4_pools_api_read','w4_pools_api_served_write','w4_pools_api_served_read','w4_pools_housekeeping_lock','w4_api_faults','w4_listing_fresh','w4_listing_publication','w4_listing_stop','w4_listing_setting','w4_listing_pool_workers','w4_listing_pool_held'},
        'checks':{'receiver_slow_exit'},
        'regressions':{'session','transaction','runtime','cancelled'},
        'corrections':{'execute_cancel','checkout','caller_sql','commit_setting','notices','notice_sticky','verify_cancel','partial_record','message_ack','check_message','deposit_cut','message_paused','message_cancelled','message_decided','message_stalled_trace','admission_latency'},
        'core':{'migrations','money','claims','generation','stops','external','claim_cancel','defer_cancel','licensing_stop','outcome_stop','replacement_outcome','deadline','lock_observers','terminal_zero','terminal_capacity','loss_stop','queued_claim','queued_claim_pool','displaced_record','surface','predispatch','startup'},
    }
    if args.case and args.case not in cases.get(args.phase,set()):
        ap.error('--case is incompatible with the selected phase')
    if args.order!='listed' and (args.phase!='w6' or args.case):
        ap.error('--order is for the whole W6 phase')
    defect_cases={
        'w7_retry_reset':('w7','w7_continuation'),
        'w7_lossless_restart':('w7','w7_lossless'),
        'w7_no_ack':('w7','w7_lossless'),
        'w7_supersession_inherits':('w7','w7_supersession'),
        'w7_finite_guess':('w7','w7_reporting'),
        'w6_blind_repeat':('w6','w6_positive'),
        'w6_non_exact':('w6','w6_conflicting'),
        'w6_release_timeout':('w6','w6_empty'),
        'w6_skip_startup':('w6','w6_startup'),
        'w6_one_channel':('w6','w6_channels'),
        'w6_incomplete_complete':('w6','w6_channels'),
        'w5_observer_run':('w5','w5_accounting_failure_run'),
        'w5_stop_reset':('w5','w5_stop_record'),
        'w5_generation':('w5','w5_generation_record'),
        'w5_checkout':('w5','w5_retained_checkouts'),
        'w5_blind_retry':('w5','w5_accepted_lost'),
        **{d:('workflow',d) for d in ('w4_atomic','w4_ack','w4_overload')},
        **{d:('corrections',d) for d in ('execute_cancel','checkout','caller_sql','commit_setting','notices','notice_sticky','verify_cancel')},
        'generation':('core','generation'),'claim_guard':('core','claims'),'payment_atomic':('core','money'),
        **{d:('core',d) for d in ('claim_cancel','defer_cancel','licensing_stop','outcome_stop','replacement_outcome','deadline','lock_observers','surface','predispatch')},
        'startup_order':('core','startup'),
        **{d:('core',d) for d in ('terminal_zero','terminal_capacity','loss_stop')},
        'queued_claim':('core','queued_claim'),
        'queued_claim_pool':('core','queued_claim_pool'),
        'displaced_record':('core','displaced_record'),
        'lock_record_reset':('core','lock_observers'),
    }
    journey_controls = args.phase == 'controls' and args.case == 'journey_controls'
    if args.phase == 'journey' and not args.case:
        ap.error('--phase journey requires --case')
    journey_defect = args.phase == 'journey' and (
        args.case == 'journey_full' and args.defect == 'w6_blind_repeat'
        or args.case == 'journey_smoke' and args.defect in JOURNEY_TOOL_DEFECTS
    )
    if args.defect and not journey_defect and (args.phase,args.case)!=defect_cases.get(args.defect):
        ap.error('--defect requires its exact compatible phase and case')
    from runner import invocation
    cap_check()
    if args.phase == 'journey' or journey_controls:
        from journey import run
        return run(args)
    # Real nodes, in no other suite: they need the node programs and a minute of their own.
    if args.phase == 'regtest':
        from regtest_journey import run
        return run(args)
    # The real provider as well: this also needs KVM and the virtual machine of tools/regtest/provider.py.
    if args.phase == 'purchase':
        from purchase_journey import run
        return run(args)
    if args.phase in ('all','iteration'):
        return dispatch(args)
    with invocation(ROOT,args.jobs,candidates=args.phase=='controls'):
        return dispatch(args)


def failure_summary(path):
    """The failed entries a failed child phase recorded, for the parent manifest.

    A phase records scenarios that pass; the controls aggregate records controls
    and candidate regressions that are expected negative demonstrations.
    """
    try:
        data = json.loads(path.read_text())
        if 'scenarios' in data:
            entries, ok = data['scenarios'], 'pass'
        else:
            entries, ok = data['controls'] + data.get('candidate_regressions', []), 'expected negative demonstration'
        if not isinstance(entries, list):
            raise TypeError('entries are not a list')
        return [e for e in entries if e.get('result') != ok]
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as e:
        return f'child evidence unreadable: {type(e).__name__}'


def dispatch(args):
    if args.phase=='controls':
        from controls import controls
        return controls(args.seed,args.evidence,case=args.case)
    if args.phase in ('all','iteration'):
        from runner import PHASES,children
        cap_check()
        from runner import invocation
        phases=PHASES if args.phase=='all' else ['w7','controls','journey']
        # Keep the original default-build workflow check with the workflow phase.
        suite_phases = [phase for phase in phases if phase != 'journey']
        if 'workflow' in suite_phases:
            suite_phases.insert(suite_phases.index('workflow') + 1, 'default-workflow')
        ROOT.mkdir(parents=True, exist_ok=True)
        root=Path(tempfile.mkdtemp(prefix=args.phase+'-',dir=ROOT))
        def job(phase, *options):
            path=args.evidence.with_name(args.evidence.stem+'-'+phase+'.json') if args.evidence else root/(phase+'.json')
            command=['python3','tests/postgres/harness.py','--phase',phase,*options,
                     '--seed',str(args.seed),'--evidence',str(path)]
            return command,path,dict(os.environ)

        with invocation(ROOT,args.jobs,candidates=True):
            results = dict(zip(suite_phases, children([job(phase) for phase in suite_phases]), strict=True))
        # The journey owns its port pool and frozen build so that it can verify
        # both build provenance and cleanup after the invocation exits.
        (results['journey'],) = children([job('journey', '--case', 'journey_multi_provider', '--jobs', '1')], workers=1)
        # A failed child's reason must survive with the manifest, not only in its own streams.
        for record in results.values():
            if record['exit_status'] != 0:
                record['failed_scenarios'] = failure_summary(Path(record['path']))
        records=[]
        for phase in phases:
            record = results[phase]
            record.update(phase=phase,result='pass' if record['exit_status']==0 else 'fail')
            if phase in ('w5','w6','w7') and record['exit_status']==0:
                child=json.loads(Path(record['path']).read_text())
                if not __import__(phase).inventory_complete(child):
                    record.update(result='fail',reason=f'missing or incomplete {phase} phase inventory')
            if phase == 'workflow':
                default = results['default-workflow']
                record['default_workflow'] = default
                if default['exit_status'] != 0:
                    record['result'] = 'fail'
            records.append(record)
        status=0 if len(records)==len(phases) and all(r['exit_status']==0 and r['result']=='pass' for r in records) else 1
        manifest=dict(result='pass' if status==0 else 'fail',phases=records,
                      jobs=args.jobs)
        if args.evidence:args.evidence.write_text(json.dumps(manifest,indent=2)+'\n')
        print(json.dumps(manifest),flush=True)
        return status
    from runner import worker_slot
    # STO-7/54, PRV-36: isolate recorded fixed-window histories from competing
    # backup I/O. These cases start with all tokens.
    exclusive=(args.phase=='w7' and args.case in ('w7_lossy','w7_lossy_widened','w7_lossy_late_poll','w7_reporting')
        or args.phase=='w6' and args.case=='w6_default_hooks' or args.defect=='w6_non_exact')
    slot=worker_slot(exclusive=exclusive);slot.__enter__()
    try:h=Harness(args.phase,args.seed)
    except BaseException:
        slot.__exit__(None,None,None)
        raise
    h.release_slot=lambda:slot.__exit__(None,None,None)
    h.evidence=args.evidence
    status='fail'
    try:
        if args.phase=='w1':
            h.drill()
        elif args.phase=='checks':
            from scenarios import check_scenarios
            h.run(['cargo','build','--example','store-probe','--features','store-test-hooks','--locked'],timeout=120)
            check_scenarios(h,args.case)
        elif args.phase=='regressions':
            from scenarios import regression_scenarios
            h.run(['cargo','build','--example','store-probe','--features','store-test-hooks','--locked'],timeout=120)
            regression_scenarios(h,args.case)
        elif args.phase=='corrections':
            from corrections import corrections
            h.run(['cargo','build','--example','store-probe','--features','store-test-hooks','--locked'],timeout=120)
            corrections(h,args.case,args.defect)
        elif args.phase=='core':
            from core import core_scenarios
            h.run(['cargo','build','--bins','--examples','--features','store-test-hooks','--locked'],timeout=120)
            core_scenarios(h,args.case,args.defect)
        elif args.phase=='default-workflow':
            from workflow import workflow
            workflow(h,'w4_default')
        elif args.phase=='w7':
            from w7 import w7
            w7(h,args.case,args.defect)
        elif args.phase=='w6':
            from w6 import w6
            w6(h,args.case,args.defect,args.order)
        elif args.phase=='w5':
            from w5 import w5
            w5(h,args.case,args.defect)
        elif args.phase=='workflow':
            from workflow import workflow
            workflow(h,args.case,args.defect)
        elif args.phase=='commits':
            from scenarios import commit_scenarios
            h.run(['cargo','build','--example','store-probe','--features','store-test-hooks','--locked'],timeout=120)
            commit_scenarios(h)
        else:
            raise ValueError('phase not implemented')
        status='pass'
    except BaseException as e:
        h.event('failure',type=type(e).__name__,message=str(e))
        h.results.append(dict(test=args.case or args.phase,result='fail',reason=str(e)))
        traceback.print_exc()
    finally:
        if not h.cleanup():
            status='fail'
        manifest=h.manifest(status)
        (h.root/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
        if args.evidence:
            args.evidence.write_text(json.dumps(manifest,indent=2)+'\n')
        h.release_slot()
        print(json.dumps(dict(result=status,raw_evidence=str(h.root),scenarios=h.results)),flush=True)
    return 0 if status=='pass' else 1

if __name__=='__main__':
    sys.exit(main())
