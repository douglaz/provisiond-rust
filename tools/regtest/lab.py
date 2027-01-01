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
from robot import RobotLab
import payer
from provider import BUILT, Provider, build
from service import REPOSITORY, Service


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dir', type=Path, required=True, help='a new folder for all of it; this command makes it')
    parser.add_argument('--port', type=int, default=25480, help='first of 14 free ports, or 15 for Robot (default: 25480)')
    parser.add_argument('--provider', choices=['lnvps', 'hetzner', 'robot'], default='lnvps',
                        help='real LNVPS in a virtual machine (default), or a stand-in for Hetzner Cloud or Robot')
    parser.add_argument('--lightning-only', action='store_true', help='use LND gRPC and require invitations')
    args = parser.parse_args()
    real = args.provider == 'lnvps'
    if args.dir.exists():
        parser.error(f'{args.dir} exists already; name a new folder')
    if real and not Path('/dev/kvm').exists():
        parser.error('this needs KVM: there is no /dev/kvm')
    # An ordinary build asks the real Hetzner Cloud and the real exchanges.
    hooks = [] if real else ['--features', 'store-test-hooks']
    subprocess.run(['cargo', 'build', '--locked', '--bins', *hooks], cwd=REPOSITORY, check=True)
    if real and not BUILT.exists() and build():
        return 1
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    started = time.monotonic()
    folder = args.dir.absolute()
    folder.mkdir(parents=True, mode=0o700)
    provider = service = None
    try:
        with running(folder/'network', args.port, real, lightning_only=args.lightning_only) as network:
            service_port = args.port + 10
            if real:
                provider = Provider(folder/'provider', network, args.port+8)
            elif args.provider == 'robot':
                provider = RobotLab(folder/'provider', args.port+9, args.port+8, args.port+10)
                service_port += 1
            else:
                provider = Hetzner(folder/'provider', args.port+9, args.port+8)
            service = Service(folder/'service', network.folder, service_port, provider,
                              lightning_only=args.lightning_only)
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
                while (provider.vm is None or provider.vm.poll() is None) and all(child.poll() is None for child in service.children):
                    time.sleep(.5)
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
