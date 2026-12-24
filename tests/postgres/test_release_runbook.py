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

    def root_release(self, root, release, *, prepare=False, rooting=True,
                     realise='ln -sfn "$2" "$5"'):
        """Run the documented GC-root block, after the inventory block if `prepare`."""
        stubs = root / 'stubs'
        stubs.mkdir(exist_ok=True)
        # A stub binary holds the `ldd` lines to report for it.
        for name, body in (('ldd', 'cat "$1"; ! grep -q "not a dynamic" "$1"'),
                           ('nix-store', realise)):
            (stubs / name).write_text(f'#!/bin/sh\n{body}\n')
            (stubs / name).chmod(0o700)
        env = dict(PATH=f'{stubs}{os.pathsep}{os.environ["PATH"]}', HOME=str(root),
                   NEW_RELEASE=str(release))
        env.update({name: 'unused' for name in (
            'APP_ENV', 'MIGRATOR_ENV', 'OPERATOR_SERVICE', 'PRIMARY_DATA', 'STANDBY_DATA',
            'PRIMARY_LOG', 'STANDBY_LOG', 'PRIMARY_SERVER_OPTIONS', 'STANDBY_SERVER_OPTIONS')})
        script = ((shell_block(1, 'sh') if prepare else '') +
                  (shell_block(1, 'bash') if rooting else ''))
        return subprocess.run(['bash', '-c', script], cwd=root, env=env,
                              capture_output=True, text=True, timeout=10)

    def rooted(self, root):
        """Every directory of roots: its path -> the store paths it keeps."""
        gcroots = root / '.local/state/provisiond/gcroots'
        return {str(roots): {link.name: os.readlink(link) for link in roots.iterdir()}
                for roots in (gcroots.iterdir() if gcroots.exists() else ())}

    def run_roots(self, libraries, **options):
        """Root a release of stub binaries: name -> `ldd` lines."""
        with tempfile.TemporaryDirectory(prefix='release-roots-') as directory:
            root = Path(directory).resolve()
            bin_dir = root / 'release-1/bin'
            bin_dir.mkdir(parents=True)
            for name, lines in libraries.items():
                (bin_dir / name).write_text(''.join(f'\t{line}\n' for line in lines))
            result = self.root_release(root, root / 'release-1', **options)
            roots, = self.rooted(root).values()
            return result, roots

    def test_a_pasted_inventory_reports_every_failure(self):
        # An interactive shell goes on after a failed `${NAME:?}`, so only the last status counts.
        with tempfile.TemporaryDirectory(prefix='release-inventory-') as directory:
            root = Path(directory).resolve()
            (root / 'release').mkdir()
            required = ('APP_ENV', 'MIGRATOR_ENV', 'OPERATOR_SERVICE', 'PRIMARY_DATA',
                        'STANDBY_DATA', 'PRIMARY_LOG', 'STANDBY_LOG')
            names = (*required, 'PRIMARY_SERVER_OPTIONS', 'STANDBY_SERVER_OPTIONS')
            inventory = dict({name: 'unused' for name in names}, NEW_RELEASE=str(root / 'release'))

            def paste(settings, home=root):
                result = subprocess.run(
                    ['bash', '--norc', '--noprofile', '-i'], cwd=root, start_new_session=True,
                    input=shell_block(1, 'sh') + 'echo "status=$? release=$NEW_RELEASE"\n',
                    env=dict(settings, PATH=os.environ['PATH'], HOME=str(home)),
                    capture_output=True, text=True, timeout=10)
                return result.stdout.splitlines()[-1]

            self.assertEqual(paste(inventory), f'status=0 release={root}/release')
            missing = f'{root}/missing'
            self.assertEqual(paste(dict(inventory, NEW_RELEASE=missing)), f'status=1 release={missing}')
            for name in inventory:
                with self.subTest(unset=name):
                    status = paste({key: value for key, value in inventory.items() if key != name})
                    self.assertTrue(status.startswith('status=1 '), status)
            for name in required:
                with self.subTest(empty=name):
                    status = paste(dict(inventory, **{name: ''}))
                    self.assertTrue(status.startswith('status=1 '), status)

            blocked = root / 'blocked-state'
            blocked.mkdir()
            (blocked / '.local').write_text('ordinary file')
            status = paste(inventory, home=blocked)
            self.assertTrue(status.startswith('status=1 '), status)

    def test_releases_never_share_a_root_directory(self):
        # Retiring a release removes its directory of roots, so sharing one would unroot the other.
        with tempfile.TemporaryDirectory(prefix='release-roots-') as directory:
            root = Path(directory).resolve()
            releases = [root / name for name in (
                '2025/current', '2026/current', 'a/b-c', 'a-b/c', 'a-' * 90 + '/' + 'b-' * 90, 'release')]
            kept = {}
            for number, release in enumerate([*releases, root / 'release\n']):
                (release / 'bin').mkdir(parents=True)
                (release / 'bin/api').write_text(
                    f'\tlibc.so.6 => /nix/store/{number}-glibc/lib/libc.so.6 (0x1)\n')
            for number, release in enumerate(releases):
                result = self.root_release(root, release)
                self.assertEqual((result.returncode, result.stderr), (0, ''))
                printed = result.stdout.splitlines()[-1].removeprefix(f'GC roots of {release}: ')
                kept[printed] = {f'{number}-glibc': f'/nix/store/{number}-glibc'}
                self.assertEqual(self.rooted(root), kept)
            self.assertEqual(len(kept), len(releases))
            # The inventory replaces a link with the release it names; the rooting block refuses a link.
            link = root / 'active'
            for release in releases[:2]:
                link.unlink(missing_ok=True)
                link.symlink_to(release)
                result = self.root_release(root, link, prepare=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'GC roots of {release}: ', result.stdout)
                self.assertNotEqual(self.root_release(root, link).returncode, 0)
            # The shell drops a trailing newline. That would turn `release\n` into its neighbour and
            # take the link `alias` for the directory `alias\n` it names. An empty path would root /bin.
            (root / 'alias\n/bin').mkdir(parents=True)
            (root / 'two\nlines/bin').mkdir(parents=True)
            (root / 'alias').symlink_to(root / 'alias\n')
            for name in ('release\n', 'alias', 'alias\n', 'two\nlines', 'missing', 'release/bin/api'):
                for prepare in (True, False):
                    with self.subTest(name=name, prepare=prepare):
                        result = self.root_release(root, root / name, prepare=prepare)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn('rooted:', result.stdout)
                # Pasted into a shell, the inventory block must itself end in failure.
                with self.subTest(name=name, inventory=True):
                    self.assertNotEqual(self.root_release(
                        root, root / name, prepare=True, rooting=False).returncode, 0)
            self.assertNotEqual(self.root_release(root, '').returncode, 0)
            self.assertEqual(self.rooted(root), kept)

    def test_every_store_path_a_binary_loads_is_rooted(self):
        glibc, lean, loader = (f'/nix/store/{name}' for name in ('a-glibc', 'b-lean4', 'c-glibc'))
        result, roots = self.run_roots({
            'api': ['linux-vdso.so.1 (0x1)', f'libc.so.6 => {glibc}/lib/libc.so.6 (0x1)'],
            'engine': [f'libleanshared.so => {lean}/lib/lean/libleanshared.so (0x1)',
                       f'{loader}/lib/ld.so => {glibc}/lib/ld.so (0x1)']})
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual([line.rsplit('/', 1)[1] for line in result.stdout.splitlines()[:-1]],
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
