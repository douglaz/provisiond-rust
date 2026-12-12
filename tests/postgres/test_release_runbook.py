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
                    'APP_ENV', 'OPERATOR_DATABASE_URL', 'PRIMARY_DATA',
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


if __name__ == '__main__':
    unittest.main()
