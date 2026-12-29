#!/usr/bin/env python3
"""Everything for one whole purchase on regtest: the nodes, a provider, the service and the payer.

It builds what is missing, starts all of it on loopback, prints where each part is, and runs until Ctrl-C.
Then it stops and removes everything it made. Each start is a new network, provider and ledger."""
import argparse
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

from hetzner import Hetzner
from network import HOST, interrupted, running
import payer
from provider import BUILT, Provider, build
from service import REPOSITORY, Service


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dir', type=Path, required=True, help='a new folder for all of it; this command makes it')
    parser.add_argument('--port', type=int, default=25480, help='the first of 14 free ports (default: 25480)')
    parser.add_argument('--provider', choices=['lnvps', 'hetzner'], default='lnvps',
                        help='the real LNVPS software in a virtual machine (default), or a stand-in for Hetzner Cloud')
    args = parser.parse_args()
    real = args.provider == 'lnvps'
    if args.dir.exists():
        parser.error(f'{args.dir} exists already; name a new folder')
    if real and not Path('/dev/kvm').exists():
        parser.error('this needs KVM: there is no /dev/kvm')
    subprocess.run(['cargo', 'build', '--locked', '--bins'], cwd=REPOSITORY, check=True)
    if real and not BUILT.exists() and build():
        return 1
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    started = time.monotonic()
    folder = args.dir.absolute()
    folder.mkdir(parents=True, mode=0o700)
    provider = service = None
    try:
        with running(folder/'network', args.port, real) as network:
            provider = (Provider(folder/'provider', network, args.port+8) if real else
                        Hetzner(folder/'provider', args.port+9))
            service = Service(folder/'service', network.folder, args.port+10, provider)
            try:
                provider.start()
                # The engine calls the provider at once, so it follows; the database need not wait.
                service.start(provider.ready)
                if real:
                    payer.prepare(folder/'payer', network, service.primary, service.passwords['payer'])
                print(f'ready in {time.monotonic()-started:.0f} s\nservice    http://{HOST}:{service.port}\n'
                      f'operator   http://{HOST}:{service.operator}, with the token in {args.dir}/service/operator-token\n'
                      f'provider   http://{HOST}:{provider.port}'+(
                          f', and `ssh -F {args.dir}/provider/ssh_config provider`\n'
                          f'payer      python3 tools/regtest/payer.py --dir {args.dir}/payer' if real else ''), flush=True)
                priced = time.monotonic()
                while provider.vm.poll() is None and all(child.poll() is None for child in service.children):
                    time.sleep(.5)
                    if not real and time.monotonic() > priced+600:
                        priced = time.monotonic()
                        service.euro_rate()
                print('a part stopped by itself; the end of its output is below', file=sys.stderr)
                print((service.folder/'engine.err').read_text()[-2000:], (service.folder/'api.err').read_text()[-2000:],
                      (provider.folder/'machine.log').read_text()[-1000:], file=sys.stderr)
                return 1
            finally:
                service.stop()
                provider.stop()
    except KeyboardInterrupt:
        print('stopped', flush=True)
        return 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
