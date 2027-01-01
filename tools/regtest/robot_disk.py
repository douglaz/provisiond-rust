"""The rescue fixture's forced SSH command and fake disk tools."""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import shutil
import sys

SCRIPTS = Path(__file__).resolve().parents[2] / 'src/engine/provider/robot'


def append(folder, event):
    with (folder / 'events').open('a') as stream:
        stream.write(event + '\n')


def rescue(folder):
    command = os.environ.get('SSH_ORIGINAL_COMMAND', '')
    fault = (folder / 'fault').read_text()
    if command == 'date -u +%s':
        append(folder, 'rescue-login')
        print(int(datetime.now(timezone.utc).timestamp()) + (120 if fault == 'clock' else 0))
        return 0
    script = (SCRIPTS / 'install.sh').read_text().replace('@POST_INSTALL@', (SCRIPTS / 'post-install.sh').read_text())
    words = shlex.split(command)
    if len(words) != 5 or words[:4] != ['bash', '-c', script, '--'] or not words[4].isdigit():
        append(folder, 'unexpected-command')
        return 1
    append(folder, 'installation')
    os.environ.update(PATH=f"{folder / 'bin'}:{os.environ['PATH']}", TMPDIR=str(folder / 'scratch'))
    os.execvp('bash', words)


def tools(folder, name, args):
    disk = folder / 'disk'
    fault = (folder / 'fault').read_text()
    if name == 'lsblk':
        if args[0] == '-dnpo':
            print('/dev/sda 549755813888 disk\n/dev/sdb 549755813888 disk')
        else:
            print('/dev/md1 ext4')
    elif name == 'installimage':
        if len(args) != 5 or args[:2] != ['-a', '-c'] or args[3] != '-x' or sys.stdin.read(1):
            append(folder, 'unexpected-installer-input')
            return 1
        # The real installer's system files take this mask; apt and the customer's services must read them.
        assert os.umask(0o022) == 0o022
        config, hook = Path(args[2]), Path(args[4])
        if disk.exists():
            shutil.rmtree(disk)
        (disk / 'root/.ssh').mkdir(parents=True)
        (disk / 'var/lib/cloud/seed').mkdir(parents=True)
        (disk / 'etc/ssh/sshd_config.d').mkdir(parents=True)
        (disk / 'etc/ssh/sshd_config').write_text(
            f'Include {disk}/etc/ssh/sshd_config.d/*.conf\n')
        drop_in = hook.read_text().split("00-provisiond.conf <<'CFG'\n", 1)[1].split('\nCFG\n', 1)[0]
        if fault == 'password':
            drop_in = drop_in.replace('PasswordAuthentication no', 'PasswordAuthentication yes')
        (disk / 'etc/ssh/sshd_config.d/00-provisiond.conf').write_text(drop_in + '\n')
        host_key = max(folder.glob('host-*.pub'), key=lambda key: int(key.stem.removeprefix('host-')))
        shutil.copyfile(host_key.with_suffix(''), disk / 'etc/ssh/ssh_host_ed25519_key')
        (disk / 'etc/ssh/ssh_host_ed25519_key').chmod(0o600)
        (disk / 'installimage.conf').write_bytes(config.read_bytes())
        (disk / 'post-install').write_bytes(hook.read_bytes())
        if fault == 'install':
            return 1
        settings = dict(line.split(maxsplit=1) for line in config.read_text().splitlines() if not line.startswith('PART '))
        assert settings['TAKE_OVER_RESCUE_SYSTEM_SSH_PUBLIC_KEYS'] == 'no'
        assert settings['SWRAIDLEVEL'] == '1'
        shutil.copyfile(settings['SSHKEYS_URL'], disk / 'root/.ssh/authorized_keys')
        if fault != 'hook':
            match = re.search(r'^printf "%s\\n" "([a-zA-Z0-9._-]+)" > /root/post-install-finished$', hook.read_text(), re.M)
            (disk / 'root/post-install-finished').write_text(match[1] + '\n')
    elif name == 'mount':
        if not (disk / 'root').exists():
            return 1
        target = Path(args[-1])
        if args[0] == '--bind':
            assert args[1] == '/dev' and target.resolve() == disk / 'dev'
            (target / 'null').symlink_to('/dev/null')
            return 0
        target.rmdir()
        target.symlink_to(disk, target_is_directory=True)
        seed = disk / 'var/lib/cloud/seed/nocloud/user-data'
        if fault == 'seed' and 'ro,noload' in args and seed.exists():
            seed.write_bytes(b'damaged')
    elif name == 'umount':
        target = Path(args[-1])
        if target.name == 'dev':
            (target / 'null').unlink()
        else:
            assert not (target / 'dev/null').exists()
            target.unlink()
            target.mkdir()
    elif name == 'chroot':
        target = Path(args[0])
        assert args[1:] == ['/usr/sbin/sshd', '-T']
        if not (target / 'dev/null').is_char_device() or not (target / 'run/sshd').is_dir():
            return 1
        os.execvp('sshd', ['sshd', '-T', '-f', str(target / 'etc/ssh/sshd_config'),
                           '-h', str(target / 'etc/ssh/ssh_host_ed25519_key')])
    elif name == 'chown':
        assert args[0] == '0:0' and all(Path(p).is_file() or Path(p).is_dir() for p in args[1:])
    elif name == 'hwclock':
        assert args == ['--systohc', '--utc']
        append(folder, 'utc-clock')
    else:
        return 1
    return 0


def main():
    folder, mode, *args = sys.argv[1:]
    folder = Path(folder)
    if mode == 'rescue':
        return rescue(folder)
    if mode == 'guest':
        # A client may prove its login. Never execute its commands on the fixture host.
        append(folder, 'guest-login')
        return int(os.environ.get('SSH_ORIGINAL_COMMAND', '') != 'true')
    return tools(folder, mode, args)


if __name__ == '__main__':
    sys.exit(main())
