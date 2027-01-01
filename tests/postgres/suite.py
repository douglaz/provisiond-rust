"""Run every tests/postgres/test_*.py test in parts that share nothing, at most --jobs at a time.

Each part is one process with its own port bank and its own harness root and temporary directory. A
module whose tests start databases gives one part per test, unless it writes a report on all its
tests; any other module is one part. The parts' tests must add up to exactly the discovered tests.
Unknown options are left for the harness, which tools/iteration.sh starts with the same arguments.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from runner import DEFAULT_JOBS, port_blocks

# test_runner itself reserves two ten-port blocks.
SMALLEST_BANK = 2


def tests_in(suite):
    for item in suite:
        yield from tests_in(item) if isinstance(item, unittest.TestSuite) else [item.id()]


def discover():
    loader = unittest.TestLoader()
    found = sorted(tests_in(loader.discover(str(HERE), pattern='test_*.py')))
    assert found and not loader.errors, loader.errors
    assert len(found) == len(set(found)), 'a test was discovered twice'
    return found


def parts(tests):
    """Map each part's name to its tests."""
    selected = {}
    for test in tests:
        name = test.split('.')[0]
        module = sys.modules[name]
        databases = hasattr(module, 'journey_database') or hasattr(module, 'lnvps_database')
        whole = not databases or hasattr(module, 'tearDownModule')
        selected.setdefault(name if whole else test, []).append(test)
    return selected


def banks(jobs):
    base = int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])
    blocks = list(port_blocks(base))
    size = len(blocks)//jobs
    assert size >= SMALLEST_BANK, f'{jobs} workers need {10*SMALLEST_BANK*jobs} ports from {base}'
    return [(blocks[index*size], blocks[index*size]+10*size) for index in range(jobs)]


class Recorded(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []

    def startTest(self, test):
        self.started.append(test.id())
        super().startTest(test)


def run_part(name, report):
    suite = unittest.defaultTestLoader.loadTestsFromName(name)
    result = unittest.TextTestRunner(verbosity=2, resultclass=Recorded).run(suite)
    Path(report).write_text(json.dumps(dict(
        tests=result.started, passed=result.wasSuccessful(),
        skipped=[test.id() for test, _ in result.skipped]))+'\n')
    return 0 if result.wasSuccessful() else 1


def run(jobs):
    tests = discover()
    selected = parts(tests)
    root = Path(os.environ['PROVISIOND_HARNESS_ROOT'])
    root.mkdir(parents=True, exist_ok=True)
    owned = Path(tempfile.mkdtemp(prefix='suite-', dir=root))
    free = queue.SimpleQueue()
    for bank in banks(jobs):
        free.put(bank)

    def one(numbered):
        number, name = numbered
        folder = owned/str(number)
        (folder/'tmp').mkdir(parents=True)
        first, limit = free.get()
        env = dict(os.environ, PROVISIOND_HARNESS_ROOT=str(folder), TMPDIR=str(folder/'tmp'),
                   PROVISIOND_HARNESS_PORT_BASE=str(first), PROVISIOND_HARNESS_PORT_LIMIT=str(limit))
        report = folder/'report.json'
        started = time.monotonic()
        try:
            with (folder/'output').open('w') as output:
                code = subprocess.run([sys.executable, __file__, '--part', name, '--report', str(report)],
                                      env=env, stdout=output, stderr=subprocess.STDOUT).returncode
        finally:
            free.put((first, limit))
        record = json.loads(report.read_text()) if report.exists() else dict(tests=[], passed=False, skipped=[])
        record.update(part=name, exit_status=code, wall_seconds=round(time.monotonic()-started, 1),
                      ports=[first, limit], complete=sorted(record['tests']) == selected[name])
        print(f"suite: {name} exit_status={code} tests={len(record['tests'])} "
              f"wall_seconds={record['wall_seconds']}", flush=True)
        if code or not record['complete']:
            print((folder/'output').read_text(), file=sys.stderr, flush=True)
            # The root is in memory and goes with the unit, so the end of each log is printed here.
            for log in sorted(p for p in folder.rglob('*') if p.suffix in ('.log', '.stdout', '.stderr')):
                print(f'== {log.relative_to(folder)}', *log.read_text(errors='replace').splitlines()[-40:],
                      sep='\n', file=sys.stderr, flush=True)
        return record

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        records = list(pool.map(one, enumerate(selected)))
    ran = sorted(test for record in records for test in record['tests'])
    failed = [record['part'] for record in records if record['exit_status'] or not record['complete']]
    status = 1 if failed or ran != tests else 0
    (owned/'suite.json').write_text(json.dumps(dict(
        result='fail' if status else 'pass', discovered=tests, parts=records), indent=2)+'\n')
    print(f'suite: {len(ran)} of {len(tests)} tests ran in {len(records)} parts, '
          f"{sum(len(record['skipped']) for record in records)} skipped, failed parts: {failed or 'none'}, "
          f'wall_seconds={round(time.monotonic()-started)}, records {owned}/suite.json', flush=True)
    return status


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--jobs', type=int, default=DEFAULT_JOBS)
    parser.add_argument('--list', action='store_true', help='print the discovered tests, one per line')
    parser.add_argument('--part', help=argparse.SUPPRESS)
    parser.add_argument('--report', help=argparse.SUPPRESS)
    args, _harness_only = parser.parse_known_args()
    if args.part:
        return run_part(args.part, args.report)
    if args.list:
        print('\n'.join(discover()))
        return 0
    return run(args.jobs)


if __name__ == '__main__':
    sys.exit(main())
