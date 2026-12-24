"""Invocation-local builds and bounded, isolated foreground workers (STO-7/54)."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import tomllib

EXAMPLES=[item['name'] for item in tomllib.loads(Path('Cargo.toml').read_text())['example']]
DEPLOYED=['api','engine','migrate','recovery']
BUILD_OUTPUTS = ('target', 'hooks', 'default', 'candidate', 'candidate-source', 'candidate-target')
WARM_BUILD = 'blocking-warm'
STALE_BUILD = 'blocking check needs current build output. Run bash tools/warm.sh.'
BLOCKING_CLEANUP_SECONDS = 20

PHASES=['w1','checks','commits','regressions','corrections','core','workflow',
        'w5','w6','w7','controls','journey']
DEFAULT_JOBS=6


def source_digest():
    # Include untracked source and exclude evidence from the checkout identity.
    paths = subprocess.check_output(
        ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z']
    ).split(b'\0')
    hashes = {}
    for name in filter(None, paths):
        path = os.fsdecode(name)
        if not path.startswith('evidence/') and Path(path).is_file():
            hashes[path] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(), hashes


def checkout_identity():
    return dict(implementation_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
                tested_source_sha256=source_digest()[0])


def journey_target(cache):
    # Cargo artifacts and warm receipts belong to this checkout and source.
    checkout = os.fsencode(Path.cwd().resolve())
    digest = source_digest()[0].encode()
    key = hashlib.sha256(checkout + b'\0' + digest).hexdigest()
    return (Path(cache) / 'provisiond-journey' / key).resolve()


def port_blocks(base):
    limit = int(os.environ.get('PROVISIOND_HARNESS_PORT_LIMIT', '26000'))
    assert 25500 <= base < limit <= 26000 and base % 10 == limit % 10 == 0, (
        'port bank must start and end on ten-port boundaries inside the allowed range')
    return range(base, limit, 10)


@contextmanager
def port_pool(root,base):
    """Keep idle allocations out of all workers' outgoing ephemeral-port use."""
    from harness import check_port_range
    check_port_range()
    blocks=port_blocks(base);reserved={};allocated=set();cursor=0
    def reserve(candidate):
        sockets=[]
        try:
            for port in range(candidate,candidate+10):
                sock=socket.socket();sockets.append(sock)
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                sock.bind(('127.0.0.1',port))
            return sockets
        except OSError:
            for sock in sockets:sock.close()
            return []
    for candidate in blocks:reserved[candidate]=reserve(candidate)
    server=socket.socket(socket.AF_UNIX);path=root/'ports.sock'
    server.bind(str(path));server.listen();server.settimeout(.2)
    stop=threading.Event()
    def serve():
        nonlocal cursor
        while not stop.is_set():
            try:client,_=server.accept()
            except socket.timeout:continue
            with client:
                request=json.loads(client.makefile('rb').readline())
                selected=None
                if request['action']=='allocate':
                    for step in range(len(blocks)):
                        candidate=blocks[(cursor+step)%len(blocks)]
                        if candidate in allocated:continue
                        if not reserved[candidate]:reserved[candidate]=reserve(candidate)
                        if len(reserved[candidate])!=10:continue
                        for sock in reserved[candidate]:sock.close()
                        reserved[candidate]=[];allocated.add(candidate)
                        selected=candidate;cursor=(cursor+step+1)%len(blocks);break
                    response=dict(base=selected)
                else:
                    selected=request['base']
                    assert selected in allocated
                    allocated.remove(selected);reserved[selected]=reserve(selected)
                    response=dict(released=selected)
                with (root/'ports.jsonl').open('a') as log:
                    log.write(json.dumps(dict(action=request['action'],base=selected,timestamp=time.time()))+'\n')
                client.sendall((json.dumps(response)+'\n').encode())
    thread=threading.Thread(target=serve);thread.start()
    try:yield
    finally:
        stop.set();thread.join();server.close();path.unlink()
        for sockets in reserved.values():
            for sock in sockets:sock.close()


def port_request(root,action,**data):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(root/'ports.sock'))
        client.sendall((json.dumps(dict(action=action,**data))+'\n').encode())
        return json.loads(client.makefile('rb').readline())


def journey_build(command, target, out, err):
    # A journey deadline can interrupt the build. Reap the compiler group
    # before discarding any build tree the invocation owns.
    with subprocess.Popen(command, env=dict(os.environ, CARGO_TARGET_DIR=str(target)),
                          stdout=out, stderr=err, start_new_session=True) as child:
        try:
            return child.wait()
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise


@contextmanager
def lock_journey_target(target, *, wait=True):
    target.mkdir(parents=True, exist_ok=True)
    with (target/'.provisiond-build.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def journey_artifacts(log, target):
    """Use the paths reported by this build, including any configured target triple."""
    binaries = {}
    with log.open() as stream:
        for line in stream:
            if not line.startswith('{'):
                continue
            message = json.loads(line)
            if message['reason'] != 'compiler-artifact' or not message.get('executable'):
                continue
            if Path(message['manifest_path']) != Path.cwd()/'Cargo.toml' or message['target']['kind'] != ['bin']:
                continue
            name = message['target']['name']
            source = Path(message['executable']).resolve(strict=True)
            assert name in DEPLOYED and name not in binaries and source.is_relative_to(target), (
                'journey Cargo build reported an unexpected executable')
            binaries[name] = source
    assert binaries.keys() == set(DEPLOYED), 'journey Cargo build did not report all deployed executables'
    return binaries


def build_variants(owned, target, variants, identity):
    records = []
    for variant in variants:
        features = ['--features', 'store-test-hooks'] if variant == 'hooks' else []
        examples = identity is None and bool(features)
        selectors = ['--bins', *(['--examples'] if examples else [])] if identity is None else [
            arg for name in DEPLOYED for arg in ('--bin', name)]
        command = ['cargo', 'build', *selectors, *features, '--locked', '--jobs', '2']
        started = time.monotonic()
        stdout = owned/(variant+'.stdout')
        with stdout.open('w') as out, (owned/(variant+'.stderr')).open('w') as err:
            if identity is None:
                code = subprocess.run(command, env=dict(os.environ, CARGO_TARGET_DIR=str(target)),
                                      stdout=out, stderr=err).returncode
            else:
                command.append('--message-format=json-render-diagnostics')
                code = journey_build(command, target, out, err)
        record = dict(command=command, exit_status=code, wall_seconds=time.monotonic()-started, variant=variant,
                      **(identity or {}))
        records.append(record)
        build_log = owned/'builds.json'
        build_log.write_text(json.dumps(records, indent=2)+'\n')
        if code:
            raise RuntimeError(f'invocation build failed: {owned}/{variant}.stderr')
        if identity is None:
            names = DEPLOYED + (['examples/'+name for name in EXAMPLES] if examples else [])
            sources = {name: target/'debug'/name for name in names}
        else:
            sources = journey_artifacts(stdout, target)
        for name, source in sources.items():
            dest = owned/variant/name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
        if identity is not None:
            record['artifacts'] = {
                name: dict(cargo_executable=str(source.relative_to(target)),
                           sha256=hashlib.sha256((owned/variant/name).read_bytes()).hexdigest())
                for name, source in sources.items()}
            build_log.write_text(json.dumps(records, indent=2)+'\n')
    return records


def invocation_leftovers(owned):
    return [name for name in (*BUILD_OUTPUTS, 'ports.sock')
            if (owned/name).exists() or (owned/name).is_symlink()]


def copy_prepared_build(target, owned):
    # The blocking process holds this cache's lock until its smoke exits.
    prepared = target/WARM_BUILD
    builds = prepared/'builds.json'
    (record,) = json.loads(builds.read_text())
    assert (record['variant'] == 'default' and record['exit_status'] == 0
            and all(record[key] == value for key, value in checkout_identity().items())
            and set(record['artifacts']) == set(DEPLOYED)), STALE_BUILD
    (owned/'default').mkdir()
    for name in DEPLOYED:
        dest = owned/'default'/name
        shutil.copy2(prepared/'default'/name, dest)
        assert hashlib.sha256(dest.read_bytes()).hexdigest() == record['artifacts'][name]['sha256'], STALE_BUILD
    shutil.copy2(builds, owned/'builds.json')


@contextmanager
def invocation(root, jobs, candidates=False, journey_variant=None, prepared=False):
    from harness import check_port_range
    check_port_range()
    if os.environ.get('PROVISIOND_HARNESS_INVOCATION'):
        assert journey_variant is None, 'journey requires its own invocation'
        yield
        return
    if candidates:
        from historical_inputs import BASE,load_w7_inputs
        historical=load_w7_inputs()
    base=int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])
    assert 1<=jobs<=len(port_blocks(base)), 'worker slots exceed the selected port bank'
    root.mkdir(parents=True,exist_ok=True)
    owned=Path(tempfile.mkdtemp(prefix='invocation-',dir=root))
    previous=dict(os.environ)
    os.environ.update(PROVISIOND_HARNESS_INVOCATION=str(owned),PROVISIOND_HARNESS_JOBS=str(jobs),
                      PROVISIOND_HARNESS_SLOT_BASE=os.environ['PROVISIOND_HARNESS_PORT_BASE'])
    try:
        # Compile sequentially, sharing dependency artifacts; freeze each feature
        # variant before building the next. Workers never write this build tree.
        variants = ('hooks', 'default') if journey_variant is None else (journey_variant,)
        target = owned/'target'
        identity = None
        if journey_variant is not None:
            if cache := os.environ.get('CARGO_TARGET_DIR'):
                target = journey_target(cache)
            identity = checkout_identity()
        if prepared:
            assert journey_variant == 'default' and not candidates
            copy_prepared_build(target, owned)
        else:
            with nullcontext() if journey_variant is None else lock_journey_target(target):
                records = build_variants(owned, target, variants, identity)
        if candidates:
            export=owned/'candidate-source';export.mkdir()
            paths=list(historical['baseline'])
            for path,data in historical['baseline'].items():
                dest=export/path;dest.parent.mkdir(parents=True,exist_ok=True)
                dest.write_bytes(data)
            protected={p:hashlib.sha256((export/p).read_bytes()).hexdigest() for p in paths}
            command=['cargo','build','--manifest-path',str(export/'Cargo.toml'),'--bins','--examples','--features','store-test-hooks','--locked','--jobs','2']
            started=time.monotonic()
            with (owned/'candidate.stdout').open('w') as out,(owned/'candidate.stderr').open('w') as err:
                child=subprocess.run(command,env=dict(os.environ,CARGO_TARGET_DIR=str(owned/'candidate-target')),stdout=out,stderr=err)
            records.append(dict(command=command,exit_status=child.returncode,wall_seconds=time.monotonic()-started,variant='candidate',baseline=BASE))
            (owned/'builds.json').write_text(json.dumps(records,indent=2)+'\n')
            after={p:hashlib.sha256((export/p).read_bytes()).hexdigest() for p in paths}
            assert protected==after,'candidate baseline source changed during build'
            (owned/'candidate-source-proof.json').write_text(json.dumps(dict(baseline=BASE,before=protected,after=after,
                historical_inputs=historical['proof']),indent=2)+'\n')
            if child.returncode:raise RuntimeError(f'candidate build failed: {owned}/candidate.stderr')
            manifest = tomllib.loads(historical['baseline']['Cargo.toml'].decode('utf-8'))
            for name in DEPLOYED + ['examples/'+item['name'] for item in manifest.get('example', [])]:
                dest=owned/'candidate'/name;dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(owned/'candidate-target/debug'/name,dest)
            assert (owned/'candidate/api').read_bytes()!=(owned/'hooks/api').read_bytes(),'candidate build reused current runtime'
            shutil.rmtree(export)
        with port_pool(owned,base):yield owned
    finally:
        # Keep raw build logs and identities; discard only this invocation's binaries.
        for name in BUILD_OUTPUTS:
            shutil.rmtree(owned/name,ignore_errors=True)
        os.environ.clear();os.environ.update(previous)


@contextmanager
def worker_slot(exclusive=False):
    """A single bound across phases, W7 children and expected-negative controls."""
    root=Path(os.environ['PROVISIOND_HARNESS_INVOCATION'])
    jobs=int(os.environ['PROVISIOND_HARNESS_JOBS'])
    base=int(os.environ['PROVISIOND_HARNESS_SLOT_BASE'])
    assert 25500<=base and base+10*jobs<=26000 and base%10==0
    waiting=time.monotonic()
    while True:
        for index in range(1 if exclusive else jobs):
            locks=[]
            for token in (range(jobs) if exclusive else [index]):
                lock=(root/f'slot-{token}.lock').open('w')
                try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    lock.close()
                    for held in locks:held.close()
                    locks=[];break
                locks.append(lock)
            if not locks:continue
            selected=port_request(root,'allocate')['base']
            if selected is None:
                for held in locks:held.close()
                raise RuntimeError('no free private ten-port allocation')
            old=os.environ['PROVISIOND_HARNESS_PORT_BASE']
            os.environ['PROVISIOND_HARNESS_PORT_BASE']=str(selected)
            record=dict(pid=os.getpid(),port_base=selected,tokens=len(locks),exclusive=exclusive)
            def event(kind,**data):
                with (root/'workers.jsonl').open('a') as stream:
                    stream.write(json.dumps(dict(record,event=kind,timestamp=time.time(),**data))+'\n')
            event('worker_started',wait_seconds=time.monotonic()-waiting)
            @contextmanager
            def alone():
                # W6 retains one physical history across its cases. Keep that
                # history's token and port lease while its timed case drains
                # competing workers. Only this serial phase upgrades a slot.
                extra=[]
                try:
                    if not exclusive:
                        while True:
                            for token in range(jobs):
                                if token==index:continue
                                lock=(root/f'slot-{token}.lock').open('w')
                                try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                                except BlockingIOError:
                                    lock.close()
                                    for held in extra:held.close()
                                    extra=[];break
                                extra.append(lock)
                            else:break
                            time.sleep(.05)
                    event('worker_exclusive_started',tokens=jobs,exclusive=True)
                    try:yield
                    finally:event('worker_exclusive_finished',tokens=jobs,exclusive=True)
                finally:
                    for held in extra:held.close()
            try:yield alone
            finally:
                event('worker_finished')
                port_request(root,'release',base=selected)
                os.environ['PROVISIOND_HARNESS_PORT_BASE']=old
                for held in locks:held.close()
            return
        time.sleep(.05)


def reuse_build(h,command):
    if command[:2]!=['cargo','build']:return None
    owned=Path(os.environ['PROVISIOND_HARNESS_INVOCATION'])
    variant=os.environ.get('PROVISIOND_HARNESS_BUILD_VARIANT') or ('hooks' if '--features' in command else 'default')
    target=Path(command[command.index('--target-dir')+1]) if '--target-dir' in command else h.target
    names=[]
    if '--bins' in command:names+=DEPLOYED
    if '--bin' in command:names.append(command[command.index('--bin')+1])
    if '--examples' in command:names+=['examples/'+name for name in EXAMPLES]
    if '--example' in command:names.append('examples/'+command[command.index('--example')+1])
    assert names,command
    identities={}
    for name in names:
        source=owned/variant/name;dest=target/'debug'/name
        dest.parent.mkdir(parents=True,exist_ok=True)
        if dest.exists():dest.unlink()
        os.link(source,dest)
        identities[name]=hashlib.sha256(dest.read_bytes()).hexdigest()
    h.event('invocation_build_reused',requested_command=command,variant=variant,
            build_record=str(owned/'builds.json'),executables=identities)
    return subprocess.CompletedProcess(['invocation-build-reuse',variant,*names],0,'','')


def children(jobs, *, workers=None):
    """Return in inventory order, retaining every true exit and private stream."""
    def run(job):
        command,path,env=job
        started=time.monotonic()
        with path.with_suffix('.stdout').open('w') as out,path.with_suffix('.stderr').open('w') as err:
            result=subprocess.run(command,env=env,stdout=out,stderr=err,check=False)
        return dict(command=command,exit_status=result.returncode,
                    wall_seconds=time.monotonic()-started,path=str(path))
    if workers is None:
        workers = int(os.environ['PROVISIOND_HARNESS_JOBS'])
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(run,jobs))
