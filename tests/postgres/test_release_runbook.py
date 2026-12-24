"""STO-13: the documented offline migration must check every deployment login."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest


RUNBOOK = Path(__file__).resolve().parents[2] / 'docs/release.md'


def shell_block(step, language):
    """Read a complete documented shell block without rewriting its commands."""
    section, = re.findall(rf'^{step}\. .*?(?=^{step + 1}\. )',
                          RUNBOOK.read_text(), re.M | re.S)
    block, = re.findall(rf'^   ```{language}\n(.*?)^   ```$', section, re.M | re.S)
    return textwrap.dedent(block)


class ReleaseRunbook(unittest.TestCase):
    def run_migration(self, *, prepare=False, inventory='app', configured=None,
                      migrate_status=0, journal_status=0):
        with tempfile.TemporaryDirectory(prefix='release-runbook-') as directory:
            root = Path(directory)
            release = root / 'release'
            bin_dir = release / 'bin'
            bin_dir.mkdir(parents=True)
            stubs = root / 'stubs'
            stubs.mkdir()
            migrate = bin_dir / 'migrate'
            migrate.write_text('#!/bin/sh\n'
                               'printf "%s\\n" "$PROVISIOND_APPLICATION_ROLES" > "$ROLE_CAPTURE"\n'
                               'printf "migration progress\\n"\n'
                               'printf "migration diagnostic\\n" >&2\n'
                               f'exit {migrate_status}\n')
            journal = stubs / 'systemd-cat'
            journal.write_text('#!/bin/sh\n'
                               'printf "%s\\n" "$@" > "$JOURNAL_ARGS"\n'
                               'cat > "$JOURNAL_INPUT" || exit\n'
                               f'exit {journal_status}\n')
            migrate.chmod(0o700)
            journal.chmod(0o700)
            # A bare command must never use a real migrator from the host PATH.
            bare_migrate = stubs / 'migrate'
            bare_migrate.write_text('#!/bin/sh\n'
                                    'printf "bare migrate attempted\\n" >> "$BARE_MIGRATE_CAPTURE"\n'
                                    'exit 127\n')
            bare_migrate.chmod(0o700)
            config = root / 'migrator.env'
            config.write_text('# Harmless fixture configuration.\n' + (
                '' if configured is None else f'PROVISIOND_APPLICATION_ROLES={configured}\n'))
            capture = root / 'roles'
            bare_capture = root / 'bare-migrate'
            journal_args, journal_input = root / 'journal-args', root / 'journal-input'
            env = dict(PATH=f'{stubs}{os.pathsep}{os.environ["PATH"]}', HOME=str(root),
                       APP_ROLE='app', MIGRATOR_ENV=str(config), NEW_RELEASE=str(release),
                       ROLE_CAPTURE=str(capture), BARE_MIGRATE_CAPTURE=str(bare_capture),
                       JOURNAL_ARGS=str(journal_args),
                       JOURNAL_INPUT=str(journal_input), TMPDIR=str(root))
            if inventory is not None:
                env['PROVISIOND_APPLICATION_ROLES'] = inventory
            if prepare:
                env.update({name: str(root / name.lower()) for name in (
                    'APP_ENV', 'OPERATOR_SERVICE', 'PRIMARY_DATA',
                    'STANDBY_DATA', 'PRIMARY_LOG', 'STANDBY_LOG')})
                env.update(PRIMARY_SERVER_OPTIONS='', STANDBY_SERVER_OPTIONS='')
            script = (shell_block(1, 'sh') if prepare else '') + shell_block(5, 'bash')
            result = subprocess.run(['bash', '-c', script], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertFalse(bare_capture.exists(), 'migration attempted outside the selected release')
            self.assertTrue(capture.is_file(), 'migration runner was not invoked')
            self.assertEqual(capture.read_text().strip(), inventory or 'app',
                             'full selected deployment inventory must reach migrate')
            self.assertEqual(result.stdout, 'migration progress\n')
            self.assertEqual(result.stderr, '')
            self.assertTrue(journal_args.is_file(), 'journal command was not invoked')
            self.assertEqual(journal_args.read_text().splitlines(),
                             ['--identifier=provisiond-migrate', '--priority=err'])
            self.assertEqual(journal_input.read_text(), 'migration diagnostic\n')
            return result.returncode

    def test_complete_inventory_reaches_migrate(self):
        # Exercise the actual documented sourcing, subshell and redirects.
        # Step 1 must default the single role and preserve an explicit inventory.
        cases = [(False, 'app'), (False, 'app,worker'),
                 (True, None), (True, 'app'), (True, 'app,worker')]
        for prepare, inventory in cases:
            for configured in (None, 'app', 'worker'):
                with self.subTest(prepare=prepare, inventory=inventory,
                                  migrator_roles=configured):
                    self.assertEqual(self.run_migration(prepare=prepare, inventory=inventory,
                                                        configured=configured), 0)

    def test_migration_and_journal_failures_reach_operator(self):
        self.assertEqual(self.run_migration(migrate_status=23), 23)
        self.assertEqual(self.run_migration(journal_status=29), 29)

    def run_roots(self, libraries, *, realise='ln -sfn "$2" "$5"'):
        """Run the documented GC-root block on a release of stub binaries: name -> `ldd` lines."""
        with tempfile.TemporaryDirectory(prefix='release-roots-') as directory:
            root = Path(directory)
            bin_dir, stubs = root / 'release-1/bin', root / 'stubs'
            bin_dir.mkdir(parents=True)
            stubs.mkdir()
            for name, lines in libraries.items():
                (bin_dir / name).write_text(''.join(f'\t{line}\n' for line in lines))
            for name, body in (('ldd', 'cat "$1"; ! grep -q "not a dynamic" "$1"'),
                               ('nix-store', realise)):
                (stubs / name).write_text(f'#!/bin/sh\n{body}\n')
                (stubs / name).chmod(0o700)
            env = dict(PATH=f'{stubs}{os.pathsep}{os.environ["PATH"]}', HOME=str(root),
                       NEW_RELEASE=str(root / 'release-1'))
            result = subprocess.run(['bash', '-c', shell_block(1, 'bash')], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            roots = root / '.local/state/provisiond/gcroots/release-1'
            return result, {link.name: os.readlink(link) for link in roots.iterdir()}

    def test_every_store_path_a_binary_loads_is_rooted(self):
        glibc, lean, loader = (f'/nix/store/{name}' for name in ('a-glibc', 'b-lean4', 'c-glibc'))
        result, roots = self.run_roots({
            'api': ['linux-vdso.so.1 (0x1)', f'libc.so.6 => {glibc}/lib/libc.so.6 (0x1)'],
            'engine': [f'libleanshared.so => {lean}/lib/lean/libleanshared.so (0x1)',
                       f'{loader}/lib/ld.so => {glibc}/lib/ld.so (0x1)']})
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual([line.rsplit('/', 1)[1] for line in result.stdout.splitlines()],
                         ['api', 'engine'])
        self.assertEqual(roots, {Path(path).name: path for path in (glibc, lean, loader)})

    def test_an_unrooted_runtime_stops_the_release(self):
        good = ['libc.so.6 => /nix/store/a-glibc/lib/libc.so.6 (0x1)']
        cases = {
            'missing library': ({'api': good + ['libleanshared.so => not found'], 'zz': good}, {}),
            'unreadable binary': ({'api': ['not a dynamic executable'], 'zz': good}, {}),
            'no store path': ({'api': ['linux-vdso.so.1 (0x1)'], 'zz': good}, {}),
            'library outside the store': (
                {'api': good + ['libleanshared.so => /opt/lean/libleanshared.so (0x1)'], 'zz': good}, {}),
            'library linked by a path outside the store': (
                {'api': good + ['/opt/lean/libleanshared.so (0x1)'], 'zz': good}, {}),
            'loader outside the store': (
                {'api': good + ['/lib64/ld.so => /nix/store/a-glibc/lib/ld.so (0x1)'], 'zz': good}, {}),
            'realise failure': ({'api': good, 'zz': good}, dict(realise='exit 1')),
            'root not created': ({'api': good, 'zz': good}, dict(realise='exit 0')),
            'root of another path': ({'api': good, 'zz': good},
                                     dict(realise='ln -sfn /nix/store/d-lean4 "$5"')),
        }
        for name, (libraries, options) in cases.items():
            with self.subTest(name):
                result, _ = self.run_roots(libraries, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('rooted:', result.stdout)


if __name__ == '__main__':
    unittest.main()
