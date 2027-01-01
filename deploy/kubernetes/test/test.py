# One journey through docs/kubernetes.md and docs/provider-token.md, in its order, with one report: report.json beside the driver's own log.
# `procedure` runs the document's command blocks as they are, so what an operator reads is what is tested.
import base64
import json
import re
import shlex
import sys
import time
from contextlib import contextmanager

sys.path.insert(0, REGTEST)
import hetzner  # noqa: E402

NODE, OUTSIDE, HOST = "192.168.1.1", "192.168.1.2", "shop.test"
KUBECTL = "kubectl -n provisiond "
report = dict(result="fail", steps=[])


@contextmanager
def step(name):
    entry, started = dict(name=name, result="fail"), time.monotonic()
    report["steps"].append(entry)
    try:
        with subtest(name):
            yield entry
        entry["result"] = "pass"
    finally:
        entry["seconds"] = round(time.monotonic() - started)


def until(check, seconds, what):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < end, f"{what}: not in {seconds} s"
        time.sleep(1)


def write(machine, path, text):
    encoded = base64.b64encode(text.encode()).decode()
    machine.succeed(f"mkdir -p $(dirname {path}) && echo {encoded} | base64 -d > {path}")


# The document ------------------------------------------------------------------------------------
def blocks(heading):
    """Each block of commands below a heading: (the bold words before it, its step or 0, the commands)."""
    text = "\n".join(open(document).read() for document in DOCUMENTS)
    section = re.search(rf"^#+ {re.escape(heading)}\n(.*?)(?=^#+ |\Z)", text, re.M | re.S)
    assert section, heading
    found, title, number, code, indent = [], "", 0, None, 0
    for line in section[1].splitlines():
        if code is not None:
            if line.strip() == "```":
                found.append((title, number, "\n".join(code)))
                code = None
            else:
                code.append(line[indent:])
        elif match := re.match(r"( *)```sh$", line):
            code, indent = [], len(match[1])
        elif match := re.match(r"(\d+)\. ", line):
            number = int(match[1])
        elif line and not line.startswith(" "):
            number = 0
            if match := re.match(r"\*\*(.+?)\*\*", line):
                title = match[1]
    return found


def procedure(heading, *steps, title="", before=None, prelude="", pick=None, on=None, swap=("", ""), key=False):
    """Runs the blocks on the node, or `on` the other machine as that user. `pick` is one block by its place."""
    shell = "" if on else "{\n" + blocks("The shell of every procedure")[0][2] + "\n} >&2"
    script = ["set -euo pipefail", shell, "export OVERLAY=~/provisiond-cluster/overlay SECRETS=~/provisiond-secrets", prelude]
    chosen = [b for b in blocks(heading) if (not steps or b[1] in steps) and (not b[0] or b[0].startswith(title))]
    chosen = blocks(heading)[pick:pick + 1] if pick is not None else chosen
    assert chosen, (heading, steps, title)
    for _, number, code in chosen:
        assert swap[0] in code, code
        script += [f"echo '== {heading}: {number}' >&2", (before or {}).get(number, ""), code.replace(*swap) if swap[0] else code]
    machine = outside if on else node
    write(machine, "/tmp/procedure.sh", "\n".join(script) + "\n")
    # What a person pastes when a block asks for the key.
    return machine.succeed(f"su - {on or 'root'} -c '{'cat vault/key |' if key else ''} bash /tmp/procedure.sh'")


def fetch_the_copies():
    folder = procedure("The encrypted copies", pick=0).strip()
    # The timer's key gets the line of the document. The other key is a person's.
    line = re.search(r"^restrict,command=.*$", open(DOCUMENTS[0]).read(), re.M)[0].replace("FOLDER", folder)
    timer = outside.succeed("cat /home/keeper/.ssh/id_ed25519.pub").split()[1]
    write(node, "/root/.ssh/authorized_keys", outside.succeed("cat /home/keeper/.ssh/person.pub") + line.replace("PUBLIC-HALF", timer) + "\n")
    procedure("The encrypted copies", pick=1, on="keeper", prelude=f"TIMER=root@{NODE}")
    return folder


def close_the_incident():
    function = re.search(r"^recovery\(\) \(.*?^\)", next(c for _, n, c in blocks("Restore a dump") if n == 5), re.M | re.S)[0]
    time.sleep(12)
    procedure("Restore a dump", 9, prelude=function)
    procedure("Stop selling at once", 0)


def status():
    code, text = node.execute("curl -s --max-time 10 http://$(" + KUBECTL + "get service status -o jsonpath='{.spec.clusterIP}'):9090/status")
    return json.loads(text) if code == 0 and text else dict(healthy=False, alarms=[], unreadable=["everything"])


def kinds():
    return {a["kind"] for a in status()["alarms"]}


def healthy(seconds=180):
    last = {}

    def check():
        last.update(status())
        return last["healthy"]
    try:
        until(check, seconds, "a healthy status page")
    except AssertionError as error:
        raise AssertionError(f"{error}: {last}") from None
    assert last["alarms"] == [] and last["unreadable"] == [] and last["last_engine_round"] and last["last_good_dump"], last


def sql(text):
    return node.succeed(KUBECTL + "exec database-0 -c primary -- psql -XAtq -v ON_ERROR_STOP=1 -c " + shlex.quote(text)).strip()


# The customer ------------------------------------------------------------------------------------
door = dict(machine=node, base="http://127.0.0.1:8080", options=[])


def call(method, path, body=None, token=None, key=None, *, options=(), at=None):
    at = at or door
    words = ["curl", "-sk", "--max-time", "40", "-X", method, "-w", "\n%{http_code}", *at["options"], *options]
    if token:
        words += ["-H", "Authorization: Bearer " + token]
    if key:
        words += ["-H", "Idempotency-Key: " + key]
    if body is not None:
        words += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    text, _, code = at["machine"].succeed(shlex.join([*words, at["base"] + path])).rpartition("\n")
    try:
        return int(code), json.loads(text or "null")
    except ValueError:
        return int(code), text


def answers(tenant):
    """Waits until the API answers this customer. Behind Traefik, nobody may listen yet."""
    door["machine"].wait_until_succeeds(shlex.join(["curl", "-skf", "-o", "/dev/null", *door["options"], "-H", "Authorization: Bearer "
                                                    + tenant["spending_token"], door["base"] + "/v1/balance"]), timeout=90)


def ask(*arguments, **options):
    code, body = call(*arguments, **options)
    assert code in (200, 202), (arguments[:2], code, body)
    return body


def operator(method, path, body=None):
    token = node.succeed("cat /root/provisiond-secrets/api-credentials/operator-tokens_OPERATOR_TOKEN").strip()
    return ask(method, path, body, token, at=dict(machine=node, base="http://127.0.0.1:8081", options=[]))


def forward():
    """The operator's port-forwards. One ends with the pod that it goes to."""
    for name, target, port in (("door", "service/api", 8080), ("operator", "deployment/api", 8081)):
        node.execute(f"systemctl stop forward-{name}; systemctl reset-failed forward-{name}")
        node.succeed(f"systemd-run --unit=forward-{name} -E KUBECONFIG=$KUBECONFIG -p Restart=always -p RestartSec=1 "
                     f"$(command -v kubectl) -n provisiond port-forward {target} {port}:{port}")
        node.wait_until_succeeds(f"curl -s -o /dev/null http://127.0.0.1:{port}/", timeout=60)


def enrol():
    code = operator("POST", "/v1/invitations", {})["invitation_code"]
    refused = call("POST", "/v1/enrol", dict(admission_token=ask("POST", "/v1/enrol/token", {})["admission_token"]))
    assert refused[1]["error"]["details"]["reason"] == "invitation_required", refused
    return ask("POST", "/v1/enrol", dict(admission_token=ask("POST", "/v1/enrol/token", {})["admission_token"], invitation_code=code))


def sell(most):
    sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"max_servers\":{most}}}'")


def deposit(tenant, key, sats=20_000):
    return ask("POST", "/v1/deposits", dict(amount_sats=sats), tenant["spending_token"], "deposit-" + key)


def pay(made):
    outside.succeed(f"python3 -B {REGTEST}/network.py --dir /var/lib/stand-in/net pay-invoice {made['lightning']['invoice']}")


def credited(tenant, made, sats=20_000):
    until(lambda: ask("GET", "/v1/deposits/" + made["id"], token=tenant["spending_token"])["credited_sats"] == sats, 60, "the credit")


def order(tenant, key):
    outside.succeed(f"rm -f /tmp/{key} && ssh-keygen -q -t ed25519 -N '' -C '' -f /tmp/{key}")
    body = dict(provider_account="hetzner", offer="small", hostname=key, region="hel1", image=None,
                ssh_public_keys=[outside.succeed(f"cat /tmp/{key}.pub").strip()], user_data=None, labels={}, provider_options={},
                runway_seconds=36_000, max_commitment_sats=100_000, acknowledge_purchase=True)
    return call("POST", "/v1/machines", body, tenant["spending_token"], "order-" + key)


def done(tenant, reply, seconds=120):
    assert reply[0] == 202, reply

    def check():
        now = ask("GET", "/v1/operations/" + reply[1]["id"], token=tenant["spending_token"])
        assert now["status"] not in ("failed", "unknown", "cancelled"), now
        return now["status"] == "succeeded" and now
    return until(check, seconds, "the operation")


def machine(tenant, number):
    return ask("GET", "/v1/machines/" + number, token=tenant["spending_token"])


def delete(tenant, number):
    done(tenant, call("POST", f"/v1/machines/{number}/actions/delete", dict(acknowledge_destruction=True),
                      tenant["spending_token"], "delete-" + number))


def cloud(**change):
    data = f"-d {shlex.quote(json.dumps(change))} http://127.0.0.1:4010/control" if change else "http://127.0.0.1:4010/inspect"
    return json.loads(outside.succeed("curl -s " + data))


def in_the_console(resource):
    outside.succeed(f'curl -sf -X DELETE -H "Authorization: Bearer $(cat /etc/provider-token)" http://127.0.0.1:4010/v1/{resource}')


def creates():
    return [r for r in cloud()["requests"] if r["method"] == "POST" and r["path"] == "/v1/servers"]


# The cluster -------------------------------------------------------------------------------------
def cluster_ready():
    node.wait_for_unit("k3s")
    for name in ("coredns", "local-path-provisioner", "traefik"):
        node.wait_until_succeeds(f"kubectl -n kube-system rollout status deployment/{name} --timeout=5s", timeout=300)


def digest(image):
    return open(IMAGES[image] + "/digest").read()


def reach(pod, *targets, container=None):
    """Which of the targets a real pod of the package reaches, from inside its own network."""
    probe = "; ".join(f"timeout 4 bash -c '</dev/tcp/{to.replace(':', '/')}' 2>/dev/null && echo {to} || true" for to in targets)
    if container:
        return set(node.succeed(f"{KUBECTL}exec {pod} -c {container} -- bash -c {shlex.quote(probe)}").split())
    node.succeed(f"{KUBECTL}debug {pod} --image=registry.test/provisiond-database@{digest('database')} --profile=restricted "
                 f"--container=probe -- bash -c {shlex.quote(probe)}")
    node.wait_until_succeeds(f"{KUBECTL}get pod {pod} -o json | jq -e '.status.ephemeralContainerStatuses[0].state.terminated'", timeout=90)
    return set(node.succeed(f"{KUBECTL}logs {pod} -c probe").split())


def pod(component):
    return node.succeed(f"{KUBECTL}get pod -l app.kubernetes.io/component={component} --field-selector=status.phase=Running "
                        "-o jsonpath='{.items[0].metadata.name}'").strip()


def copy_of(component, name, change):
    """A pod like the deployment's, with one change, that runs once. Returns what it wrote, when it has failed."""
    node.succeed(f"""{KUBECTL}get deployment {component} -o json | jq '{{apiVersion:"v1",kind:"Pod",
      metadata:{{name:"{name}",namespace:"provisiond",labels:.spec.template.metadata.labels}},
      spec:(.spec.template.spec|.restartPolicy="Never"|del(.containers[0].livenessProbe,.containers[0].readinessProbe)|{change})}}' |
      kubectl create -f -""")
    node.wait_until_succeeds(f"test $({KUBECTL}get pod {name} -o jsonpath='{{.status.phase}}') = Failed", timeout=90)
    said = node.succeed(f"{KUBECTL}logs {name} -c {component}")
    node.succeed(f"{KUBECTL}delete pod {name}")
    return said


def prepare():
    recipient = procedure("The key", on="keeper").strip().splitlines()[-1]
    outside.succeed("""su - keeper -c 'mkdir vault .ssh && grep AGE-SECRET-KEY provisiond-key/dump.key > vault/key && rm -r provisiond-key &&
      for name in id_ed25519 person; do ssh-keygen -q -t ed25519 -N "" -f .ssh/$name; done' """)
    write(outside, "/home/keeper/.ssh/config", f"StrictHostKeyChecking accept-new\nHost person\n  HostName {NODE}\n  User root\n  IdentityFile ~/.ssh/person\n  IdentitiesOnly yes\n")
    """What the document asks for before step 1: an overlay with this cluster's values, an account, two secrets."""
    net = "/var/lib/stand-in/net"
    rail = json.loads(outside.succeed(f"cat {net}/service/rail-lightning.json"))
    certificate = outside.succeed(f"cat {net}/operator/tls.cert").strip().replace("\n", "\n        ")
    text = open(PACKAGE + "/overlay/kustomization.yaml").read()
    zero = "sha256:" + "0" * 64
    for old, new in {
        f"newName: REPLACE.example/provisiond\n    digest: {zero}": f"newName: registry.test/provisiond\n    digest: {digest('test')}",
        f"newName: REPLACE.example/provisiond-database\n    digest: {zero}":
            f"newName: registry.test/provisiond-database\n    digest: {digest('database')}",
        "REPLACE-10.42.0.0/24": "10.42.0.0/24", "REPLACE-10.42.0.1/32": "10.42.0.1/32",
        "host=REPLACE.example.org": "host=" + HOST, "REPLACE-cluster-issuer": "test", "REPLACE-traefik": "traefik",
        "REPLACE-lnd.lightning.svc.cluster.local:10009": OUTSIDE + ":10001",
        "REPLACE-a-name-in-the-certificate": rail["tls_server_name"], "REPLACE-66-hex-digits": rail["node_key"],
        "REPLACE with the PEM text of the node's tls.cert": certificate,
        "REPLACE-lightning": "lightning", "REPLACE-lnd": "lnd",
        # What is the test's own: another chain and shorter times.
        '"network": "bitcoin"': '"network": "regtest"',
        '"cadence_seconds": 60': '"cadence_seconds": 2', '"listing_refresh_seconds": 300': '"listing_refresh_seconds": 10',
        '"account_sweep_seconds": 60, "rederivation_seconds": 3600': '"account_sweep_seconds": 5, "rederivation_seconds": 5',
        "REPLACE-age1": recipient,
        "components:\n": "components:\n  - ../test\n",
    }.items():
        assert text.count(old) == 1, (old, text.count(old))
        text = text.replace(old, new)
    # No such Secret is made: the images are on the node already.
    text = text.replace("REPLACE-registry", "registry")
    node.succeed(f"cp -r {PACKAGE} /root/provisiond-cluster && chmod -R u+w /root/provisiond-cluster")
    write(node, "/root/provisiond-cluster/overlay/kustomization.yaml", text)
    node.succeed("install -D -m 600 /etc/rancher/k3s/k3s.yaml /root/.kube/provisiond")
    shell = blocks("The shell of every procedure")[0][2]
    node.fail(shell)
    node.succeed("kubectl --kubeconfig /root/.kube/provisiond config rename-context default provisiond", shell)
    write(node, "/root/provisiond-cluster/account.json",
          json.dumps(hetzner.account("http://127.0.0.1:4010", "hetzner", max_servers=1, grace_seconds=259200), indent=1))
    secrets = "/root/provisiond-secrets"
    write(node, secrets + "/api-credentials/rail-lnd", outside.succeed(f"cat {net}/service/credentials/rail-lnd"))
    write(node, secrets + "/engine-credentials/hetzner", outside.succeed("cat /etc/provider-token"))


def journey():
    with step("the cluster, the Lightning network and the stand-ins start"):
        start_all()
        # As if they were pulled: under the name that the overlay has, by digest.
        node.wait_until_succeeds("k3s ctr version", timeout=180)
        load = ["ctr() { k3s ctr -n k8s.io images \"$@\"; }"]
        names = dict(test="provisiond", next="provisiond", real="provisiond", database="provisiond-database")
        for image, name in names.items():
            load.append(f"""(ctr import --base-name registry.test/{image}/{name} {IMAGES[image]}/image.tar >/dev/null
              ctr tag --force "$(ctr ls | awk '$3 == "{digest(image)}" {{print $1; exit}}')" registry.test/{name}@{digest(image)}) &
              jobs="${{jobs-}} $!" """)
        node.succeed("\n".join([*load, "for job in $jobs; do wait $job; done"]))
        for image, name in names.items():
            node.wait_until_succeeds(f"k3s crictl inspecti registry.test/{name}@{digest(image)}", timeout=30)
        outside.wait_until_succeeds("test -s /var/lib/stand-in/net/network.json", timeout=240)
        for address in ("192.168.1.3/24", "192.168.1.4/24", "192.168.1.5/24", "203.0.113.10/32"):
            outside.succeed(f"ip address add {address} dev eth1")
        outside.succeed(f"ip route add 10.42.0.0/16 via {NODE}")
        cluster_ready()
        report.update(k3s=node.succeed("k3s --version").split()[2], images={i: digest(i) for i in IMAGES})
        prepare()

    with step("first deployment by the written procedure"):
        said = [json.loads(line) for line in procedure("First deployment").splitlines() if line.startswith('{"')]
        small = next(line for line in said if line.get("offer") == "small")
        assert small["in_stock"] and small["image_exists"] and small["currency"] == "USD" and said[-1]["project_marked"], said
        healthy(120)
        # Argo CD never prunes or deletes the books: the namespace, both dump volumes and the two of the database.
        read = lambda what: json.loads(node.succeed(KUBECTL + f"get {what} -o json"))
        kept = [read("namespace provisiond"), *read("pvc")["items"]]
        assert len(kept) == 5 and all(k["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "Prune=false,Delete=false" for k in kept), kept
        procedure("The first hour")

    with step("a customer enrols by invitation, pays over Lightning, buys, sees and deletes a machine"):
        # The entrance is off, so this goes through a port-forward: everything but HTTPS is tested.
        forward()
        tenant = enrol()
        first = deposit(tenant, "first")
        pay(first)
        credited(tenant, first)
        bought = done(tenant, order(tenant, "first"))["machine_id"]
        (server,) = cloud()["servers"]
        seen = until(lambda: (m := machine(tenant, bought))["state"] == "running" and m, 60, "a running machine")
        address = server["public_net"]["ipv4"]["ip"]
        assert address in json.dumps(seen), (server, seen)
        (names,) = [code for _, _, code in blocks("An abuse notice")]
        moment = node.succeed("date -u +%FT%TZ").strip()
        assert bought in procedure("1. Find the customer", prelude=names, swap=(
            "-v ip='198.51.100.7' -v at='2026-12-30T06:00:00Z'", f"-v ip='{address}' -v at='{moment}'"))
        delete(tenant, bought)
        until(lambda: not cloud()["servers"] and not cloud()["primary_ips"], 60, "an empty project")

    with step("a test alarm is raised, and clears by itself"):
        command = next(code for _, _, code in blocks("The status page") if "--test-alarm 360" in code)
        node.succeed(command.replace("360", "8"))
        until(lambda: "test_alarm" in kinds(), 7, "the test alarm")
        healthy(30)

    with step("the entrance: HTTPS at Traefik, and no caller chooses the address that is charged"):
        node.succeed("openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=shop.test -keyout /root/tls.key -out /root/tls.crt",
                     f"{KUBECTL}create secret tls api-tls --key=/root/tls.key --cert=/root/tls.crt")
        out = procedure("The public entrance", 1, 2, before={
            2: "sed -i 's|^  # - ../ingress|  - ../ingress|' $OVERLAY/kustomization.yaml"})
        assert out.startswith("Local\n"), out
        door.update(machine=outside, base=f"https://{HOST}", options=["--resolve", f"{HOST}:443:{NODE}"])
        answers(tenant)
        write(outside, "/tmp/load.py", LOAD)
        # 2440 reads from one address, each with another forged address in front: exactly the 2400 of one address pass.
        counts = json.loads(outside.succeed(f"python3 /tmp/load.py limit 192.168.1.4 {NODE} {HOST} 2440"))
        assert counts["429"] == 40 and sum(counts.values()) == 2440, counts
        other = call("GET", "/v1/balance", token=tenant["spending_token"], options=["--interface", "192.168.1.5"])
        assert other[0] == 200, other

    with step("ten customers behind one address, each reading once a second") as entry:
        entry.update(json.loads(outside.succeed(
            f"python3 /tmp/load.py pace 192.168.1.5 {NODE} {HOST} {tenant['spending_token']}")))
        assert entry["statuses"] == {"200": 250} and entry["p95_ms"] < 500, entry
        healthy(10)

    with step("the network policies hold") as entry:
        address = lambda component, port: node.succeed(
            f"{KUBECTL}get pod {pod(component)} -o jsonpath='{{.status.podIP}}'").strip() + f":{port}"
        database, engine, api, page = address("database", 5432), address("engine", 9090), address("api", 8080), address("api", 9090)
        lightning, provider = OUTSIDE + ":10001", OUTSIDE + ":4010"
        https, http, cluster = "203.0.113.10:443", "203.0.113.10:80", "10.43.0.1:443"
        # The engine installs a dedicated server over SSH, at a public address only.
        ssh, private_ssh = "203.0.113.10:22", OUTSIDE + ":22"
        everything = (database, engine, api, page, lightning, provider, https, http, cluster, ssh, private_ssh)
        others = lambda own: [target for target in everything if target not in own]
        assert (got := reach(pod("engine"), *others((engine,)))) == {database, provider, https, ssh}, got
        assert (got := reach(pod("api"), *others((api, page)))) == {database, engine, lightning}, got
        assert (got := reach("database-0", *others((database,)), container="primary")) == set(), got
        # No pod has a token for the cluster's API, and no service account of the namespace could read a Secret with one.
        pods = json.loads(node.succeed(f"{KUBECTL}get pod -o json"))["items"]
        for item in pods:
            assert item["spec"]["imagePullSecrets"] == [dict(name="registry")], item
            assert item["spec"]["automountServiceAccountToken"] is False and "serviceAccountToken" not in json.dumps(item["spec"]["volumes"]), item
        node.fail(f"{KUBECTL}exec database-0 -c primary -- ls /var/run/secrets")
        for account in node.succeed(KUBECTL + "get serviceaccount -o jsonpath='{.items[*].metadata.name}'").split():
            for verb in ("get", "list", "watch"):
                node.fail(f"{KUBECTL}auth can-i {verb} secrets --as=system:serviceaccount:provisiond:{account} "
                          "--as-group=system:serviceaccounts --as-group=system:serviceaccounts:provisiond --as-group=system:authenticated")
        # No container of ours may use the node's swap. One that asks for less than its limit shows that this node gives some.
        limits = dict(requests=dict(memory="64Mi"), limits=dict(memory="128Mi"))
        less = dict(spec=dict(containers=[dict(name="less", image="registry.test/provisiond-database@" + digest("database"),
                                               command=["sleep", "600"], resources=limits)]))
        node.succeed(f"kubectl -n default run less --image=x --overrides={shlex.quote(json.dumps(less))}",
                     "kubectl -n default wait --for=condition=Ready pod/less --timeout=60s")
        swap = lambda selector: node.succeed(f"""for id in $(k3s crictl ps -q --label io.kubernetes.pod.{selector}); do
          cat $(find /sys/fs/cgroup/kubepods.slice -type d -name "*$id.scope")/memory.swap.max
        done""").split()
        allowed = swap("namespace=provisiond"), swap("name=less")
        assert set(allowed[0]) == {"0"} and int(allowed[1][0]) > 0, allowed
        node.succeed("kubectl -n default delete pod less --now")
        # A neighbour of the node that knows the way to the pods.
        for target in (database, engine, api, page):
            outside.fail(f"timeout 4 bash -c '</dev/tcp/{target.replace(':', '/')}'")

    with step("a second engine is refused, and an engine that is deleted during an order buys once"):
        said = copy_of("engine", "second-engine", '(.containers[0].env[]|select(.name=="PROVISIOND_STARTUP_WAIT_MS").value)="500"')
        assert "lock" in said, said
        cloud(faults=[dict(method="POST", path="/v1/servers", kind="hold")])
        before = len(creates())
        reply = order(tenant, "held")
        until(lambda: len(creates()) > before, 60, "the order at the provider")
        node.succeed(f"{KUBECTL}delete pod {pod('engine')}")
        cloud(release=True)
        kept = done(tenant, reply)["machine_id"]
        assert len(cloud()["servers"]) == 1 and len(creates()) == before + 1, cloud()["servers"]

    with step("every pod restarts"):
        node.succeed(f"{KUBECTL}delete pod --all")
        for name in ("statefulset/database", "deployment/engine", "deployment/api"):
            node.succeed(f"{KUBECTL}rollout status {name} --timeout=300s")
        healthy()
        assert machine(tenant, kept)["state"] == "running" and len(cloud()["servers"]) == 1

    with step("the node loses its power and starts again"):
        node.crash()
        node.start()
        cluster_ready()
        healthy(420)
        answers(tenant)
        assert machine(tenant, kept)["state"] == "running" and len(cloud()["servers"]) == 1

    running = lambda: node.succeed(f"{KUBECTL}get pod {pod('engine')} -o jsonpath='{{.spec.containers[0].image}}'")
    with step("an update, and back to the previous image"):
        change = f"sed -i s/{digest('test')}/{digest('next')}/ $OVERLAY/kustomization.yaml"
        procedure("Update", before={2: change})
        healthy()
        assert running().endswith(digest("next"))
        procedure("Back to the previous image", 1, 3, 4)
        healthy()
        assert running().endswith(digest("test"))
        node.succeed(f"grep -q {digest('test')} /root/provisiond-cluster/overlay/kustomization.yaml")

    with step("an update with a migration that the previous image does not know: back through the dump of the update"):
        procedure("Update", before={2: change})
        sql("INSERT INTO provisiond.schema_migrations SELECT (jsonb_populate_record(m,jsonb_build_object('version',m.version+1))).* "
            "FROM provisiond.schema_migrations m ORDER BY version DESC LIMIT 1")
        try:
            procedure("Back to the previous image", 1)
        except Exception:
            node.succeed(f"{KUBECTL}wait --for=condition=failed job/schema-check --timeout=5s")
        else:
            raise AssertionError("the previous image takes a schema that it does not know")
        procedure("Back to the previous image", pick=1)
        for what, at in (("deployment/api", ".spec"), ("deployment/engine", ".spec"), ("cronjob/recovery", ".spec.jobTemplate.spec"), ("cronjob/migrate", ".spec.jobTemplate.spec")):
            found = json.loads(node.succeed(f"{KUBECTL}get {what} -o json | jq -c '[.spec.replicas, {at}.template.spec.containers[0].image]'"))
            assert found[0] in (0, None) and found[1].endswith(digest("test")), (what, found)
        procedure("Back to the previous image", 4)
        procedure("Restore a dump", 1, 2, 3)
        assert "restored:" in procedure("Back to the previous image", pick=2)
        procedure("Restore a dump", 5, 6, 7)
        forward()
        tenant.update(ask("POST", "/v1/recovery/revoke", {}, tenant["recovery_credential"], "after-the-way-back"))
        close_the_incident()
        procedure("First deployment", 8)
        healthy()
        assert running().endswith(digest("test")) and machine(tenant, kept)["state"] == "running"

    with step("the released image: its own schema check passes, and the internal-test profile refuses a wrong configuration"):
        real = f'(.containers[0].image)="registry.test/provisiond@{digest("real")}"'
        node.succeed(f"""{KUBECTL}create job real --from=cronjob/recovery --dry-run=client -o json |
          jq '.spec.template.spec|=(.containers[0].args=["--check-schema"]|{real})' | kubectl create -f -""",
                     f"{KUBECTL}wait --for=condition=complete job/real --timeout=60s", f"{KUBECTL}delete job real")
        profile = '(.containers[0].env)+=[{"name":"PROVISIOND_PROFILE","value":"internal-test"}]'
        kind = "UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{kind}','\"%s\"')"
        refusal = lambda name: copy_of(name, "real-" + name, f"{real}|{profile}")
        # The engine that runs would hold the lock, and the copy would end before it looks at the accounts.
        node.succeed(f"{KUBECTL}scale deployment/engine --replicas=0",
                     f"{KUBECTL}wait --for=delete pod -l app.kubernetes.io/component=engine --timeout=60s")
        sql(kind % "simulator")
        said = refusal("engine")
        assert "internal-test refuses provider account" in said, said
        sql(kind % "hetzner_cloud")
        node.succeed(f"{KUBECTL}scale deployment/engine --replicas=1", f"{KUBECTL}rollout status deployment/engine --timeout=180s")
        said = refusal("api")
        assert "needs invitations and the Lightning rail on bitcoin" in said, said
        healthy()

    with step("stop selling at once, and sell again"):
        procedure("Stop selling at once", 1)
        code, refused = order(tenant, "stopped")
        assert code == 400 and refused["error"]["details"]["sold_out"], refused
        procedure("Stop selling at once", 0)

    with step("each secret is replaced"):
        forward()
        old = node.succeed("cat /root/provisiond-secrets/api-credentials/operator-tokens_OPERATOR_TOKEN").strip()
        procedure("Replace a secret", title="The Lightning macaroon")
        forward()
        code, _ = call("GET", "/v1/invitations", token=old, at=dict(machine=node, base="http://127.0.0.1:8081", options=[]))
        assert code == 401 and operator("GET", "/v1/invitations")["invitations"], code
        procedure("Replace a secret", title="The database passwords")
        healthy()

    with step("the provider's token leaked: it is deleted there first, during an order, and replaced"):
        cloud(faults=[dict(method="POST", path="/v1/servers", kind="hold", answer=True)])
        before = len(creates())
        sell(2)
        reply = order(tenant, "leaked")
        until(lambda: len(creates()) > before, 60, "the order at the provider")
        new = "anothertoken" * 5
        cloud(token=new)
        cloud(release=True)
        until(lambda: "provider_credential_refused" in kinds(), 90, "the alarm of the refused token")
        # As the page says: a new order is refused, and a deletion fails and has to be asked for again.
        code, refused = order(tenant, "refused")
        assert code == 409 and refused["error"]["message"] == "provider account unavailable", refused
        asked = call("POST", f"/v1/machines/{kept}/actions/delete", dict(acknowledge_destruction=True), tenant["spending_token"], "too-early")[1]
        ended = until(lambda: (now := ask("GET", "/v1/operations/" + asked["id"], token=tenant["spending_token"]))["terminal"] and now, 60, "the end")
        assert ended["status"] == "failed" and ended["error"]["details"]["never_sent"], ended
        write(node, "/root/provisiond-secrets/engine-credentials/hetzner", new)
        outside.succeed(f"rm /etc/provider-token && printf %s {new} > /etc/provider-token")
        forward()
        procedure("Replace the token")
        spare = done(tenant, reply)["machine_id"]
        assert len(creates()) == before + 1 and len(cloud()["servers"]) == 2, creates()
        delete(tenant, spare)
        sell(1)
        healthy()

    with step("a dump that is too small fails loudly, and a good one ends the alarm"):
        node.succeed(f"""{KUBECTL}create job small --from=cronjob/dump --dry-run=client -o json | jq '.spec.backoffLimit=0|
          (.spec.template.spec.containers[0].env[]|select(.name=="DUMP_FLOOR_BYTES").value)="1000000000"' | kubectl create -f -""",
                     f"{KUBECTL}wait --for=condition=failed job/small --timeout=60s")
        assert "dump_failed" in kinds()
        assert '"event":"alarm"' in node.succeed(f"{KUBECTL}logs job/small")
        procedure("First deployment", 8)
        healthy()

        # A copy that cannot be encrypted is as loud, and the dump itself stays.
        kept_dumps = lambda: int(node.succeed(f"{KUBECTL}exec database-0 -c primary -- ls /dumps/files | wc -l"))
        before = kept_dumps()
        node.succeed(f"""{KUBECTL}create job unsealed --from=cronjob/dump --dry-run=client -o json | jq '.spec.backoffLimit=0|
          (.spec.template.spec.containers[0].env[]|select(.name=="DUMP_RECIPIENT").value)="age1nobody"' | kubectl create -f -""",
                     f"{KUBECTL}wait --for=condition=failed job/unsealed --timeout=60s")
        assert "dump_failed" in kinds() and kept_dumps() == before + 1
        assert "it could not be encrypted" in node.succeed(f"{KUBECTL}logs job/unsealed")
        # Two at once wait for each other, and both are good.
        for name in ("both-a", "both-b"):
            node.succeed(f"{KUBECTL}create job {name} --from=cronjob/dump")
        node.succeed(f"{KUBECTL}wait --for=condition=complete job/both-a job/both-b --timeout=120s")
        assert "part" not in node.succeed(f"{KUBECTL}exec database-0 -c primary -- ls /dumps/files").split()
        procedure("First deployment", 8)
        healthy()

    with step("another machine fetches an encrypted copy, opens it and finds the same books") as entry:
        for where in (None, "keeper"):
            procedure("Prove that a copy opens", 1, on=where)
        procedure("Prove that a copy opens", 2)
        forward()
        folder = fetch_the_copies()
        # The timer's key reads that folder and does nothing else.
        for wanted in (f"ssh root@{NODE} id", f"rsync vault/key root@{NODE}:planted", f"scp vault/key root@{NODE}:{folder}/planted",
                       f"rsync root@{NODE}:/etc/hostname stolen", f"rsync root@{NODE}:../../../etc/hostname stolen", f"scp root@{NODE}:/etc/hostname stolen"):
            outside.fail(f"su - keeper -c '{wanted}'")
        outside.fail("test -e /home/keeper/stolen")
        node.fail(f"test -e {folder}/planted || test -e /root/planted")
        outside.succeed("su - keeper -c 'scp -q person:books-node.txt person:dump-node.txt .'")
        assert "the copy has the same books" in procedure("Prove that a copy opens", 4, on="keeper", key=True)
        entry["books"] = outside.succeed("grep -E '^(ledger|balances|deposits|machines)[|]' /home/keeper/books-copy.txt").split()
        procedure("Prove that a copy opens", 5, on="keeper")
        healthy()

    # Nothing fills the disk here: this shows that the commands work, and not that they are enough.
    with step("the procedure for a full disk: the dumps are thinned out and the database starts again"):
        procedure("A full disk")
        procedure("First deployment", 8)
        healthy()

    with step("the books are lost: a dump is restored, and the service comes back through the recovery") as entry:
        sell(2)
        late = deposit(tenant, "late")
        procedure("First deployment", 8)
        fetch_the_copies()
        pay(late)
        after = deposit(tenant, "after")
        pay(after)
        credited(tenant, after)
        lost = sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{after['id']}'")
        orphan = done(tenant, order(tenant, "orphan"))
        owner = sql(f"SELECT tenant_id FROM provisiond.operations WHERE id='{orphan['id']}'")
        # Once from the volume `dumps`, and then, as if that volume were gone too, from the copy on the other machine.
        restored = lambda out: next(line for line in out.splitlines() if line.startswith("restored:"))
        # While the database runs, nothing is moved.
        node.succeed(f"{KUBECTL}create job set-aside-early --from=cronjob/set-aside && "
                     f"{KUBECTL}wait --for=condition=failed job/set-aside-early --timeout=60s")
        assert "a server still uses these files" in node.succeed(f"{KUBECTL}logs job/set-aside-early")
        entry["restored"] = restored(procedure("Restore a dump", 1, 2, 3, 4))
        procedure("Restore a dump", 1, 2, 3)
        # A restore whose stream stalls: nothing else restores or opens the login beside it, and it leaves nothing when its stream breaks.
        inside = f"{KUBECTL}exec -i database-0 -c primary --"
        node.succeed(f"systemd-run --unit=stalled -E KUBECONFIG=$KUBECONFIG -E PATH=$PATH bash -c "
                     f"'({inside} bash -c \"cat /dumps/files/*.dump | head -c 20000\" < /dev/null; sleep 600) | {inside} provisiond-db restore -'")
        node.wait_until_fails(f"{inside} flock -n /data/primary/restore.lock true < /dev/null", timeout=30)
        for other in ("restore /dumps/files/$(ls /dumps/files | tail -1)", "app-on"):
            assert "a restore still runs" in node.fail(f"{inside} bash -c 'provisiond-db {other}' < /dev/null 2>&1")
        node.succeed("systemctl stop stalled")
        node.wait_until_succeeds(f"{inside} flock -n /data/primary/restore.lock true < /dev/null", timeout=60)
        assert sql("SELECT count(*) FROM pg_tables WHERE schemaname='provisiond'") == "0"
        assert restored(procedure("From an encrypted copy", on="keeper", prelude="NODE=person", key=True)) == entry["restored"]
        # Somebody starts the engine too early: it cannot log in to the restored books, and `app-on` does not help. It
        # stays on, and works once the incident is recorded.
        touched = lambda: (sql("SELECT generation FROM provisiond.startup_generation"), len(cloud()["requests"]))
        before = touched()
        node.succeed(f"{KUBECTL}scale deployment/engine --replicas=1")
        node.wait_until_succeeds(f"{KUBECTL}logs database-0 -c primary | grep 'role \"app\" is not permitted to log in'", timeout=120)
        assert "run recovery establish first" in node.fail(f"{KUBECTL}exec database-0 -c primary -- provisiond-db app-on 2>&1")
        time.sleep(10)
        assert touched() == before
        procedure("Restore a dump", 5, 6, 7)
        forward()
        assert call("GET", "/v1/balance", token=tenant["spending_token"])[0] == 401
        tenant.update(ask("POST", "/v1/recovery/revoke", {}, tenant["recovery_credential"], "after-the-restore"))
        # Paid after the dump and credited once; made after the dump and unknown; bought after it and reported.
        credited(tenant, late)
        assert call("GET", "/v1/deposits/" + after["id"], token=tenant["spending_token"])[0] == 404
        assert call("GET", "/v1/operations/" + orphan["id"], token=tenant["spending_token"])[0] == 404
        until(lambda: {"recovery_incident_open", "unrecorded_provider_resource"} <= kinds(), 60, "both alarms")
        assert machine(tenant, kept)["state"] == "running" and len(cloud()["servers"]) == 2
        # The two that a person has to find: the payment at the Lightning node, and the server at the provider.
        net = "/var/lib/stand-in/net"
        lncli = f"lncli() {{ command lncli --lnddir={net}/operator --rpcserver=127.0.0.1:10001 --network=regtest \"$@\"; }}"
        procedure("The last hour is missing", 1, on="root", prelude=lncli)
        write(node, "/root/paid-node.txt", outside.succeed("cat /root/paid-node.txt"))
        payment = procedure("The last hour is missing", 2).split()
        assert len(payment) == 3 and payment[:2] == [lost, "20000"], payment
        servers = lambda: procedure("The last hour is missing", 3, swap=("https://api.hetzner.cloud", f"http://{OUTSIDE}:4010")).splitlines()
        found = servers()
        known = sql(f"SELECT external_id FROM provisiond.machines WHERE id='{kept}'")
        assert len(found) == 1 and found[0].split()[1] == orphan["id"] and found[0].split()[0] != known, found
        # Whose they are is in the files that were set aside.
        # A crash leaves the number of its server behind, and that is the number of the running one too.
        node.succeed(f"{inside} bash -c 'for old in /data/primary/aside-*; do echo 1 > $old/postmaster.pid; done' < /dev/null")
        number = found[0].split()[0]
        whose = [line.split("|")[:4] for line in procedure("The last hour is missing", 4, swap=(
            "NUMBERS OPERATIONS PAYMENT-HASHES", f"{number} {orphan['id']} {lost}")).splitlines()]
        assert sorted(whose) == [["deposit", lost, after["id"], owner], ["operation", orphan["id"], number, owner], ["server", number, orphan["id"], owner]], whose
        node.succeed(f"{inside} pg_isready -U app -d postgres -h 127.0.0.1 -p 5432 < /dev/null")
        in_the_console("servers/" + found[0].split()[0])
        # The provider lists a server for a moment after it took the deletion.
        until(lambda: servers() == [], 30, "a list without the deleted server")
        for key in cloud()["ssh_keys"]:
            in_the_console(f"ssh_keys/{key['id']}")
        until(lambda: "unrecorded_provider_resource" not in kinds(), 60, "a project without unknown servers")
        close_the_incident()
        procedure("First deployment", 8)
        healthy()

    with step("only the standby is lost, and it is made again from the primary"):
        procedure("Only the standby is damaged")
        healthy()

    with step("stop everything, and start again"):
        procedure("Stop everything")
        assert len(cloud()["servers"]) == 1
        procedure("Start again")
        healthy()

    with step("the customer deletes the last machine, and nothing that costs money is left"):
        delete(tenant, kept)
        until(lambda: not cloud()["servers"] and not cloud()["primary_ips"] and not cloud()["ssh_keys"], 90, "an empty project")
        healthy()
        assert sql("SELECT count(*) FROM provisiond.ledger_entries WHERE kind='topup'") == "2"

    with step("no secret is in a log or in an object of the cluster but the Secrets"):
        node.succeed("(" + KUBECTL + "get configmap,deployment,statefulset,cronjob,job,pod,event -o yaml; for pod in $(" + KUBECTL
                     + "get pod -o name); do " + KUBECTL + "logs --all-containers $pod; done) > /root/everything")
        # D-210: an idle engine must not push the lines that matter out of the node's log.
        for part in ("api", "engine"):
            said = node.succeed(f"{KUBECTL}logs deployment/{part} -c {part}")
            assert '"event":' in said and '"event":"owner_accepted"' not in said, (part, said[-2000:])
        # The checks of the two servers name a user that may connect: a refused one fills the log.
        node.fail("grep -F 'no pg_hba.conf entry' /root/everything")
        for path in node.succeed("find /root/provisiond-secrets -type f ! -name database-url").split():
            node.fail(f"grep -qF -f {path} /root/everything")
        for secret in (tenant["spending_token"], tenant["recovery_credential"]):
            node.fail(f"grep -qF {secret} /root/everything")
        # The key that opens the copies never came near the node.
        key = outside.succeed("cat /home/keeper/vault/key").strip()
        node.fail(f"grep -rqF {key} /root /tmp /etc/rancher /var/lib/rancher/k3s/storage /var/lib/rancher/k3s/server")


# `limit`: as many reads as the machine can make, each with another forged address. `pace`: 25 seconds of ten readers.
LOAD = r"""
import collections, http.client, json, socket, ssl, sys, time
from concurrent.futures import ThreadPoolExecutor
mode, source, node, host, last = sys.argv[1:]
trust = ssl._create_unverified_context()
def connect():
    connection = http.client.HTTPSConnection(host, timeout=20, context=trust)
    connection.sock = trust.wrap_socket(socket.create_connection((node, 443), 20, (source, 0)), server_hostname=host)
    return connection
def read(connection, headers):
    connection.request('GET', '/v1/balance', headers=headers)
    reply = connection.getresponse()
    reply.read()
    return str(reply.status)
def limit(worker):
    seen = []
    for n in range(int(last) // 8):
        connection = connect()
        seen.append(read(connection, {'X-Forwarded-For': f'198.51.100.{n % 250 + 1}, 10.42.0.{worker + 1}'}))
        connection.close()
    return seen
def pace(worker):
    start, seen = time.monotonic() + worker / 10, []
    for n in range(25):
        time.sleep(max(0, start + n - time.monotonic()))
        at, connection = time.monotonic(), connect()
        seen.append((read(connection, {'Authorization': 'Bearer ' + last}), time.monotonic() - at))
        connection.close()
    return seen
workers = 8 if mode == 'limit' else 10
with ThreadPoolExecutor(workers) as pool:
    seen = [one for some in pool.map(limit if mode == 'limit' else pace, range(workers)) for one in some]
if mode == 'limit':
    print(json.dumps(collections.Counter(seen)))
else:
    times = sorted(t for _, t in seen)
    print(json.dumps(dict(statuses=collections.Counter(s for s, _ in seen), p95_ms=round(1000 * times[int(len(times) * .95)]),
                          slowest_ms=round(1000 * times[-1]))))
"""

try:
    journey()
    report["result"] = "pass"
except BaseException:
    for command in ("get pod,job,pvc -o wide", "get event --sort-by=.lastTimestamp", "logs deployment/api --tail=40",
                    "logs deployment/engine -c engine --tail=40", "logs database-0 -c primary --tail=30",
                    "logs database-0 -c standby --tail=30",
                    "logs -l 'app.kubernetes.io/component in (migrate,recovery,dump,set-aside)' --all-containers --prefix --tail=20"):
        print(node.execute(KUBECTL + command + " 2>&1", timeout=30)[1])
    print(json.dumps(status()))
    raise
finally:
    (node.out_dir / "report.json").write_text(json.dumps(report, indent=1) + "\n")
