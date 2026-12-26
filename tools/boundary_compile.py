#!/usr/bin/env python3
"""OVR-9/10a, CNF-71/251, D-131: the compiler refuses each forbidden edge between modules.

`boundary_cases.json` gives, for each edge, a forbidden line, the error it must cause and a twin: an
allowed line in the same file. All twins compile together. The forbidden lines are compiled in copies
of `src/`, and every one of them must cause its own error; an error anywhere else is a failure. rustc
reports names (`E0603`) before it checks types, so the lines marked `typed` go into a second copy.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
CASES = json.loads((ROOT/'tools/boundary_cases.json').read_text())


def cargo(*args):
    return subprocess.run(['cargo', *args], cwd=ROOT, check=True, text=True, stdout=subprocess.PIPE).stdout


def dependencies():
    """rustc arguments for the package's direct dependencies, from Cargo's own metadata build."""
    metadata = json.loads(cargo('metadata', '--format-version=1', '--locked', '--all-features'))
    package = next(p['id'] for p in metadata['packages'] if p['name'] == 'provisiond')
    node = next(n for n in metadata['resolve']['nodes'] if n['id'] == package)
    # Two versions of one crate can be built, so match by package and not by name.
    wanted = {d['pkg']: d['name'] for d in node['deps'] if any(k['kind'] is None for k in d['dep_kinds'])}
    built, directories = {}, set()
    for line in cargo('check', '--lib', '--all-features', '--locked', '--quiet', '--message-format=json').splitlines():
        message = json.loads(line)
        if message['reason'] == 'build-script-executed':
            directories.update(p.split('=')[-1] for p in message['linked_paths'])
        if message['reason'] == 'compiler-artifact' and message['package_id'] in wanted:
            for name in message['filenames']:
                if name.endswith(('.rmeta', '.so')):
                    built[wanted[message['package_id']]] = name
    missing = set(wanted.values()) - set(built)
    if missing:
        sys.exit(f'boundary_compile: no compiled metadata for {sorted(missing)}')
    args = ['-L', 'dependency='+str(Path(built['anyhow']).parent)]
    for directory in sorted(directories):
        args += ['-L', 'native='+directory]
    return args + [arg for name in sorted(built) for arg in ('--extern', f'{name}={built[name]}')]


def compile_with(scratch, name, crate, lines, extern):
    """Compile `crate` ('lib' or 'api') with one planted line for each (case number, file, code)."""
    tree = scratch/name
    shutil.copytree(ROOT/'src', tree/'src')
    for entry in ROOT.iterdir():
        if entry.name not in ('src', '.git', 'target'):
            (tree/entry.name).symlink_to(entry)
    planted = {}
    for number, file, code in lines:
        text = (tree/file).read_text().rstrip('\n')+'\n'+code.replace('@', str(number))+'\n'
        (tree/file).write_text(text)
        planted[(tree/file).resolve(), text.count('\n')] = number
    target = tree/('src/lib.rs' if crate == 'lib' else 'src/bin/api.rs')
    run = subprocess.run(
        ['rustc', '--edition', '2024', '--crate-type', 'lib' if crate == 'lib' else 'bin',
         '--crate-name', 'provisiond' if crate == 'lib' else 'api', '--cfg', 'feature="store-test-hooks"',
         '--emit=metadata', '--out-dir', str(tree), '--error-format=json', '-Awarnings', *extern, str(target)],
        cwd=tree, text=True, stderr=subprocess.PIPE)
    errors = []
    for line in run.stderr.splitlines():
        message = json.loads(line) if line.startswith('{') else {'level': 'error', 'message': line, 'spans': [], 'code': None}
        if message['level'] == 'error' and not message['message'].startswith('aborting due to'):
            at = {planted.get((Path(tree, s['file_name']).resolve(), s['line_start']))
                  for s in message['spans'] if s['is_primary']}
            errors.append((at.pop() if len(at) == 1 else None, (message['code'] or {}).get('code'), message['message']))
    if (run.returncode == 0) == bool(errors):
        errors.append((None, None, f'rustc exit {run.returncode} with {len(errors)} errors'))
    return errors


def main():
    extern, wrong = dependencies(), []
    cases = [(n, case, 'api' if case['file'].startswith('src/api/') else 'lib') for n, case in enumerate(CASES)]
    with tempfile.TemporaryDirectory(prefix='boundary-') as scratch:
        scratch = Path(scratch)

        def twins(crate, extra):
            lines = [(n, c['file'], c['twin']) for n, c, owner in cases if owner == crate]
            for number, _, text in compile_with(scratch, crate, crate, lines, extern+extra):
                wrong.append(f'a twin does not compile ({CASES[number]["name"] if number is not None else crate}): {text}')

        def refused(crate, typed, extra):
            chosen = [(n, c) for n, c, owner in cases if owner == crate and c.get('typed', False) == typed]
            errors = compile_with(scratch, f'{crate}-{typed}', crate, [(n, c['file'], c['forbidden']) for n, c in chosen], extern+extra)
            for number, case in chosen:
                mine = [(code, text) for at, code, text in errors if at == number]
                if not mine or any(case['code'] != code and case['code'] not in text for code, text in mine):
                    wrong.append(f'{case["name"]}: expected {case["code"]}, got {mine or "no error"}')
            wrong.extend(f'an error outside the planted lines: {e}' for e in errors if e[0] is None)

        twins('lib', [])
        library = ['--extern', f'provisiond={scratch/"lib/libprovisiond.rmeta"}']
        with ThreadPoolExecutor(5) as pool:
            for job in [pool.submit(twins, 'api', library), *(pool.submit(refused, crate, typed, library if crate == 'api' else [])
                                                             for crate in ('lib', 'api') for typed in (False, True))]:
                job.result()
    for text in wrong:
        print(f'boundary_compile: {text}', file=sys.stderr)
    print(f'boundary_compile: {len(CASES)} forbidden lines, each beside a twin that compiles; {len(wrong)} wrong results')
    return bool(wrong)


if __name__ == '__main__':
    sys.exit(main())
