"""Prepare and run the bounded local gate with a source-bound Cargo cache."""

import json
from contextlib import suppress
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path('tests/postgres').resolve()))
import oracle
from runner import (BLOCKING_CLEANUP_SECONDS, STALE_BUILD, WARM_BUILD, build_variants, checkout_identity,
                    journey_target, lock_journey_target)

LIMIT = 120
REPORT_SECONDS = 1
EXIT_SECONDS = 0.25
GATE = ['bash', 'tools/check.sh']
UNITS = ['python3', '-m', 'unittest', 'discover', '-s', 'tests/postgres', '-p', 'test_*.py']
SMOKE = ['python3', 'tests/postgres/harness.py', '--phase', 'journey', '--case', 'journey_smoke', '--jobs', '1']


def artifact_state(root):
    files = {}
    for path in root.rglob('*'):
        # Cargo refreshes its compiler probe even on a no-build gate run.
        if path.name not in ('.cargo-lock', '.rustc_info.json') and path.is_file():
            info = path.stat()
            files[str(path.relative_to(root))] = [info.st_mode, info.st_size, info.st_mtime_ns]
    return files


def gate_environment(gate_target):
    return dict(os.environ, CARGO_TARGET_DIR=str(gate_target),
                RUSTC_WRAPPER=str(Path('tools/blocking-rustc.sh').resolve()))


def warm(target, prepared, gate_target):
    with lock_journey_target(target):
        prepared.mkdir(exist_ok=True)
        ready = prepared/'ready.json'
        ready.unlink(missing_ok=True)
        identity = checkout_identity()
        status = subprocess.run(GATE, env=gate_environment(gate_target)).returncode
        if status:
            return status
        # The smoke case replays its books. The model takes longer to compile than the blocking tier may last.
        oracle.build()
        build_variants(prepared, target, ('default',), identity)
        if identity != checkout_identity():
            return refuse('checkout changed during warm-up')
        ready.write_text(json.dumps(dict(source=identity, gate=artifact_state(gate_target),
                                         smoke=artifact_state(prepared/'default'),
                                         build_record=json.loads((prepared/'builds.json').read_text())))+'\n')
    return 0


def refuse(message=STALE_BUILD):
    print(message, file=sys.stderr, flush=True)
    return 1


def cache_is_current(prepared, gate_target):
    try:
        receipt = json.loads((prepared/'ready.json').read_text())
        gate = artifact_state(gate_target)
        smoke = artifact_state(prepared/'default')
        return (receipt['source'] == checkout_identity() and gate and smoke
                and receipt['gate'] == gate and receipt['smoke'] == smoke
                and receipt['build_record'] == json.loads((prepared/'builds.json').read_text()))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def kill_group(pid):
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def gate_and_units(gate_env, end):
    # Unit tests also exercise the harness's port band. Join these two checks
    # before smoke starts its private database and simulators.
    unit_env = dict(os.environ, PROVISIOND_BLOCKING_UNITS='1')
    with subprocess.Popen(GATE, env=gate_env, start_new_session=True) as gate, \
         subprocess.Popen(UNITS, env=unit_env, start_new_session=True) as units:
        try:
            gate_status = gate.wait(timeout=max(0, end-time.monotonic()))
            unit_status = units.wait(timeout=max(0, end-time.monotonic()))
        finally:
            for child in (gate, units):
                if child.poll() is None:
                    kill_group(child.pid)
    print(f'blocking.sh: gate_exit={gate_status} python_exit={unit_status}', flush=True)
    return gate_status or unit_status


def blocking(target, prepared, gate_target, end):
    if not (prepared/'ready.json').is_file():
        return refuse()
    try:
        with lock_journey_target(target, wait=False):
            if not cache_is_current(prepared, gate_target):
                return refuse()
            if end <= time.monotonic():
                return 124
            compile_refused = prepared/'compile-refused'
            compile_refused.unlink(missing_ok=True)
            gate_env = gate_environment(gate_target)
            gate_env['PROVISIOND_BLOCKING_REFUSAL'] = str(compile_refused)
            status = gate_and_units(gate_env, end-2)
            if compile_refused.exists():
                return refuse()
            smoke_end = end-2
            if smoke_end - time.monotonic() <= BLOCKING_CLEANUP_SECONDS:
                return 124
            env = dict(os.environ, PROVISIOND_BLOCKING_SMOKE_END=str(smoke_end))
            smoke_status = subprocess.run(SMOKE, env=env, timeout=max(0, end-1-time.monotonic())).returncode
            print(f'blocking.sh: smoke_exit={smoke_status}', flush=True)
            return smoke_status if smoke_status == 124 else status or smoke_status
    except BlockingIOError:
        return refuse('blocking check cache is busy. Wait for warm-up or the running check.')
    except subprocess.TimeoutExpired:
        return 124


def run_checks(end):
    if end - time.monotonic() <= REPORT_SECONDS:
        return 124
    # Keep the development shell and smoke in a group whose lifetime the
    # caller controls. Smoke gets time to finish its own teardown first.
    command = ['python3', 'tools/blocking.py', 'blocking', str(end - REPORT_SECONDS)]
    if os.environ.get('PROVISIOND_BLOCKING_USE_PATH') != '1':
        command = ['nix', 'develop', '--offline', '--command', *command]
    with subprocess.Popen(command, start_new_session=True) as child:
        try:
            status = child.wait(timeout=max(0, end - REPORT_SECONDS - time.monotonic()))
        except subprocess.TimeoutExpired:
            status = 124
        finally:
            if child.returncode in (None, 124):
                kill_group(child.pid)
    return status


def write_report(fd, message, end):
    # Write directly so an incomplete report cannot be flushed again at exit.
    pending = memoryview(message.encode())
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        while pending:
            if not select.select([], [fd], [], max(0, end-time.monotonic()))[1]:
                return False
            try:
                pending = pending[os.write(fd, pending):]
            except BlockingIOError:
                if time.monotonic() >= end:
                    return False
        return True
    finally:
        os.set_blocking(fd, blocking)


def outer(shell_started):
    request = float(os.environ.get('PROVISIOND_BLOCKING_REQUESTED', shell_started))
    started = time.monotonic() - max(0, time.time() - min(shell_started, request))
    end = started + LIMIT
    status = run_checks(end)
    report = f'blocking.sh: checks_exit={status} wall_seconds={time.monotonic()-started:.3f}\n'
    # Leave time for the deadline diagnostic and for the process to exit.
    reported = write_report(sys.stdout.fileno(), report, end - 2 * EXIT_SECONDS)
    elapsed = time.monotonic() - started
    if not reported or elapsed >= LIMIT or status == 124:
        write_report(sys.stderr.fileno(), 'blocking check exceeded its 120-second deadline\n', end - EXIT_SECONDS)
        return 124
    return status


def main():
    action, *args = sys.argv[1:]
    if action == 'outer':
        return outer(float(args[0]))
    cache = os.environ.get('CARGO_TARGET_DIR') or str(Path('target').resolve())
    os.environ['CARGO_TARGET_DIR'] = cache
    target = journey_target(cache)
    prepared = target/WARM_BUILD
    gate_target = target/'blocking-rust'
    if action == 'blocking':
        return blocking(target, prepared, gate_target, float(args[0]))
    assert action == 'warm'
    requested = float(os.environ.get('PROVISIOND_BLOCKING_REQUESTED', time.time()))
    started = time.monotonic() - max(0, time.time()-requested)
    status = warm(target, prepared, gate_target)
    elapsed = time.monotonic()-started
    print(f'warm.sh: exit_status={status} wall_seconds={elapsed:.3f}', flush=True)
    return status


if __name__ == '__main__':
    sys.exit(main())
