#!/usr/bin/env python3
"""The real LNVPS software in one disposable virtual machine, which also hosts the machines it sells.

`build` makes the virtual machine from `lnvps/`, once; this is the only step that downloads. `lab.py`
starts it. Its one way out is the RPC port of the provider's own Lightning node on this host. The host
reaches it by SSH, and its API through that. Its disk is made at the start and deleted at the end."""
import argparse
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from urllib.request import urlopen

from network import HOST, NodeError, die_with_parent, private, stop_process, until

FOLDER = Path(__file__).parent/'lnvps'
BUILT = Path(__file__).parents[2]/'run/provider-vm'
# The provider and its machines have new host keys at each start, and are reached on loopback only.
SSH = """Host provider
  HostName {host}
  Port {port}
  User root
  IdentityFile "{key}"
Host 10.77.0.*
  User debian
  ProxyCommand ssh -F "{config}" -W %h:%p provider
Host *
  IdentitiesOnly yes
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  LogLevel ERROR
  ConnectTimeout 5
  BatchMode yes
"""


class Provider:
    name = 'lnvps'

    def __init__(self, folder, network, port):
        """`port` is that of its SSH, and `port+1` that of its API."""
        self.folder, self.network, self.ssh_port, self.port = Path(folder).absolute(), network, port, port+1
        self.config = self.folder/'ssh_config'
        self.vm = self.tunnel = None

    def start(self):
        """Start the virtual machine. `ready` waits for it."""
        self.folder.mkdir(parents=True, mode=0o700)
        credentials = self.folder/'credentials'
        shutil.copytree(self.network.folder/'for-provider', credentials)
        key = self.folder/'operator'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'operator', '-f', str(key)], check=True)
        shutil.copy(self.folder/'operator.pub', credentials/'operator-key')
        private(self.config, SSH.format(host=HOST, port=self.ssh_port, key=key, config=self.config))
        # The launcher would add what these hold to the machine: another network card, or another kernel.
        clean = {k: v for k, v in os.environ.items() if not k.startswith(('QEMU_', 'NIXPKGS_QEMU_'))}
        env = dict(clean, NIX_DISK_IMAGE=str(self.folder/'disk.qcow2'), TMPDIR=str(self.folder), USE_TMPDIR='1',
                   PROVIDER_SSH=str(self.ssh_port), PROVIDER_NODE=str(self.network.provider.rpc),
                   PROVIDER_CREDENTIALS=str(credentials))
        self.vm = self.launch('machine', [str(BUILT/'bin/run-provider-vm')], env)

    def ready(self):
        until(self.active, 300, 'the provider\'s virtual machine starts')
        self.tunnel = self.launch('tunnel', ['ssh', '-F', str(self.config), '-N', '-o', 'ExitOnForwardFailure=yes',
                                             '-L', f'{HOST}:{self.port}:{HOST}:8000', 'provider'])
        self.answering()

    def launch(self, name, command, env=None):
        with (self.folder/f'{name}.log').open('w') as log:
            return subprocess.Popen(command, env=env, cwd=self.folder, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    preexec_fn=die_with_parent)

    def active(self):
        if self.vm.poll() is not None:
            raise SystemExit('the virtual machine stopped: '+(self.folder/'machine.log').read_text()[-2000:])
        for unit in self.ssh('systemctl list-units --failed --plain --no-legend').splitlines():
            raise SystemExit(self.ssh(f'journalctl -u {unit.split()[0]} --no-pager -n 40'))
        return self.ssh('systemctl is-active lnvps', check=False) == 'active'

    def answering(self):
        """Its API lists the machine that it sells."""
        def offers():
            with urlopen(f'http://{HOST}:{self.port}/api/v1/vm/templates', timeout=5) as reply:
                return b'"small"' in reply.read()
        until(offers, 60, 'the provider\'s API answers')

    def ssh(self, command, text=None, check=True):
        result = subprocess.run(['ssh', '-F', str(self.config), 'provider', command], input=text, capture_output=True,
                                text=True, timeout=120)
        if result.returncode and check:
            raise NodeError(f'provider: {command}: {result.stderr.strip()[-400:]}')
        return result.stdout.strip()

    def sql(self, query):
        """Rows of the provider's own database, each a list of its columns."""
        rows = self.ssh('mariadb --batch --skip-column-names lnvps', query)
        return [line.split('\t') for line in rows.splitlines()]

    def machines(self):
        """The hypervisor's own list: the name and state of every machine."""
        lines = self.ssh('virsh -c qemu:///system list --all').splitlines()[2:]
        return {name: state for _, name, state in (line.split(maxsplit=2) for line in lines if line.strip())}

    def refused(self):
        """How many packets tried to leave: from the provider's own machine, and from those it sells."""
        count = lambda name: int(self.ssh(f'nft list counter inet closed {name}').split('packets ')[1].split()[0])
        return count('refused'), count('refused_machines')

    def stop_software(self):
        self.ssh('systemctl stop lnvps')

    def start_software(self):
        self.ssh('systemctl start lnvps')
        self.answering()

    def account(self):
        """The service's description of its account here (D-104). Every bound suits this one machine."""
        return dict(kind='lnvps', allow_orders=True, base_url=f'http://{HOST}:{self.port}', network='regtest',
                    credential_name='lnvps', image_id=1, delivery_seconds=120, delete_seconds=30, meter_seconds=1,
                    call_seconds=5, visibility_seconds=5, resolution_seconds=5, read_seconds=5, hold_seconds=1,
                    margin_seconds=1, margin_bps=0, max_rate_outage_seconds=600, negative_seconds=900,
                    bitcoin_direct=True, traffic_bound={'1': 'unlimited'},
                    cancellation_bound={'1': time.strftime('%Y-%m-%d', time.gmtime())})

    def credential(self):
        """A new account's signing key."""
        return secrets.token_hex(32)

    def stop(self):
        stop_process(self.tunnel)
        stop_process(self.vm)


def build():
    """The virtual machine, linked from `run/`, which also keeps it from being collected as garbage."""
    BUILT.parent.mkdir(exist_ok=True)
    started = time.monotonic()
    code = subprocess.run(['nix', 'build', f'path:{FOLDER}', '--out-link', str(BUILT)]).returncode
    if code == 0:
        print(f'built in {time.monotonic()-started:.0f} s: {BUILT}')
    return code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=['build'], help='build the virtual machine, or build it again after a change')
    parser.parse_args()
    sys.exit(build())
