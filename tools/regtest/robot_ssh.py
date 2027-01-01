"""One unprivileged OpenSSH listener for a fixture server's current boot."""
from base64 import b64decode, b64encode
from hashlib import sha256
from pathlib import Path
import os
import shlex
import shutil
import signal
import subprocess
import sys

SCRIPT = Path(__file__).with_name('robot_disk.py')


class Guest:
    def __init__(self, folder, ip, port, user):
        self.folder = folder
        self.ip, self.port, self.user = ip, port, user
        self.process = None
        self.current_key = None
        self.rescue_key = None
        self.active = False
        self.last = None
        self.boots = 0
        self.activation_fingerprint = None
        for directory in ('bin', 'images', 'scratch'):
            (folder / directory).mkdir(parents=True, mode=0o700)
        (folder / 'images/Ubuntu-24.04-amd64-base.tar.gz').touch()
        for mode in ('rescue', 'guest', 'lsblk', 'installimage', 'mount', 'umount', 'chroot', 'chown', 'hwclock'):
            wrapper = folder / 'bin' / mode
            command = shlex.join([sys.executable, '-B', str(SCRIPT), str(folder), mode])
            # A login session has the server's default path, which need not hold the shell's tools.
            path = f'export PATH={shlex.quote(os.environ["PATH"])}\n' if mode == 'rescue' else ''
            wrapper.write_text(f'#!/bin/sh\n{path}exec {command} "$@"\n')
            wrapper.chmod(0o700)

    def stop(self):
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(3)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(3)
            self.process = None

    def boot(self, fault, keep_active):
        self.stop()
        self.boots += 1
        rescue = self.active
        # An active-but-already-booted rescue record can be held by a fault
        # independently of deciding the system for the next boot.
        self.active = False
        (self.folder / 'fault').write_text(fault or '')
        private = self.folder / f'host-{self.boots}'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(private)],
                       check=True, stdin=subprocess.DEVNULL, timeout=5)
        public = private.with_suffix('.pub')
        fp = b64encode(sha256(b64decode(public.read_text().split()[1])).digest()).decode().rstrip('=')
        if rescue:
            self.rescue_key = private
            self.last = dict(boot_time=str(self.boots), host_key=[
                {'key': dict(type='ED25519', size=256, fingerprint=fp)}
            ] if fault != 'no-fingerprints' else [])
            if fault == 'wrong-fingerprint':
                self.last['host_key'][0]['key']['fingerprint'] = b64encode(bytes(32)).decode().rstrip('=')
        elif fault == 'old-key':
            private = self.rescue_key
        self.current_key = private
        certificate = ''
        if not rescue:  # As a client's first boot may do. The engine's probe must still see the plain key.
            authority = self.folder / 'authority'
            if not authority.exists():
                subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(authority)],
                               check=True, stdin=subprocess.DEVNULL, timeout=5)
            subprocess.run(['ssh-keygen', '-q', '-s', str(authority), '-I', 'guest', '-h', str(private) + '.pub'],
                           check=True, stdin=subprocess.DEVNULL, timeout=5)
            certificate = f'HostCertificate {private}-cert.pub\n'
        self.active = keep_active and not rescue
        if fault == ('no-port' if rescue else 'silent'):
            return
        mode = 'rescue' if rescue else 'guest'
        authorized = (self.folder / 'activation.pub') if rescue else (self.folder / 'disk/root/.ssh/authorized_keys')
        config = self.folder / f'sshd-{self.boots}.conf'
        config.write_text(f"""Port {self.port}
ListenAddress {self.ip}
HostKey {private}
{certificate}PidFile {self.folder / 'sshd.pid'}
AuthorizedKeysFile {authorized}
AllowUsers {self.user}
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
StrictModes no
DisableForwarding yes
PermitTTY no
PermitUserRC no
LogLevel VERBOSE
ForceCommand {shlex.quote(str(self.folder / 'bin' / mode))}
""")
        with (self.folder / f'{mode}-{self.boots}.log').open('w') as log:
            self.process = subprocess.Popen([shutil.which('sshd'), '-D', '-e', '-f', str(config)],
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)

    def activate(self, public, fingerprint):
        self.active = True
        self.activation_fingerprint = fingerprint
        (self.folder / 'activation.pub').write_text(public + '\n')
