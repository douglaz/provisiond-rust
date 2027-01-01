# provisiond on a small Kubernetes cluster

One API, one engine and one database pair on a single node, for the internal test that [scope](scope.md#the-internal-test-profile)
describes. The files are in [deploy/kubernetes/](../deploy/kubernetes/). The reasons are in
[D-191 to D-195](decisions.md#d-191-a-package-for-one-node-with-both-database-servers-in-one-pod).

Every procedure below is a list of steps with literal commands. The test in a virtual machine runs these same blocks from this file, so
a command that does not work fails the test. Stop at the first command that fails, and read what it printed. A block in parentheses does that by itself, also inside a pipe, and leaves your shell as it was:
if it ends with an error, what it printed or wrote counts for nothing.

**If Argo CD applies the package,** its application has no automatic sync and no finalizer, ever: [the rule, and the command that proves it](#if-argo-cd-applies-the-package).

**Before every procedure:** [the shell that knows the cluster](#the-shell-of-every-procedure).

- [What runs](#what-runs) · [Secrets](#secrets) · [Who reaches what](#who-reaches-what) · [The status page](#the-status-page)
- [Build the images](#build-the-images) · [First deployment](#first-deployment) · [The first hour](#the-first-hour)
- [If Argo CD applies the package](#if-argo-cd-applies-the-package)
- [Stop selling at once](#stop-selling-at-once) · [An abuse notice](#an-abuse-notice) · [Stop everything](#stop-everything) · [Start again](#start-again)
- [Update](#update) · [Back to the previous image](#back-to-the-previous-image) · [Replace a secret](#replace-a-secret)
- [A full disk](#a-full-disk) · [Dumps](#dumps) · [The encrypted copies](#the-encrypted-copies) · [Prove that a copy opens](#prove-that-a-copy-opens)
- [Restore a dump](#restore-a-dump) · [The last hour is missing](#the-last-hour-is-missing) · [The public entrance](#the-public-entrance)

## The shell of every procedure

An administrator's `kubectl` can speak to several clusters, and the one it speaks to by itself can be the wrong one. Make a file `~/.kube/provisiond` once, with this one cluster in it and with the name `provisiond` for its context
(`kubectl config rename-context OLD provisiond`), readable for you alone. Then every procedure of this page, of [the provider's token](provider-token.md) and of [an abuse notice](#an-abuse-notice) begins with this block, in each terminal
that it uses. After it, `kubectl` speaks to this cluster or fails. The second line must show the node that you mean:

```sh
kubectl() { command kubectl --kubeconfig ~/.kube/provisiond --context provisiond "$@"; }
kubectl get node -o wide
```

## What runs

| Object | What it is |
|---|---|
| Deployment `api` | The customer API on port 8080, the operator listener on the pod's loopback, the status page on 9090 |
| Deployment `engine` | Buys, meters and deletes. One, never two: its pod is gone before the next one starts (`Recreate`), and a lock in the database refuses a second one that starts anyway |
| StatefulSet `database` | One pod with two containers: `primary` and `standby`, each with a volume of its own |
| CronJob `dump` | A checked dump each hour to the volume `dumps`, and an encrypted copy of it to `dumps-encrypted` |
| CronJobs `migrate`, `recovery`, `set-aside` | Suspended for ever. An operator starts one by hand |

**What the database pair protects from.** Nothing commits until the standby has it (STO-7), so a primary whose files are damaged leaves
a second copy with every acknowledged commit. Both volumes are on the same disks and in the same pod. The pair does not protect from the loss of the
disks, of the node, or from a wrong statement, which reaches both. The dumps are for that.

**Connections (STO-55).** The database accepts 50, of which 3 are kept for the administrator.

| User | Connections |
|---|---|
| API: 8 reads + 4 writes + 6 | 18 |
| Engine: 1 read, 3 workers + 3 periodic, 4 fixed | 11 |
| Dump | 1 |
| An operator's `psql`, or `migrate` or `recovery` while the two others are stopped | 4 |
| Sum | 34 of 47 |

## Secrets

Four Secrets, made by hand and never by the package. Each pod gets the files of its own row, in the folder that `CREDENTIALS_DIRECTORY` names. None is in an
environment variable, a ConfigMap or an argument.

**Who can read them besides.** No pod has a token for the cluster's API, and no role gives a service account of this namespace the right to read a Secret. The cluster keeps Secrets
readable in its own store unless it was started to encrypt them; k3s does that with `--secrets-encryption`, and `k3s secrets-encrypt status` shows it. No container here gets swap: each asks for as much memory as it may use, and Kubernetes gives such a container none.

| Secret | File | Content | Who makes it | Who gets it |
|---|---|---|---|---|
| `database-passwords` | `replicator-password` | The standby's password | generated | both servers |
| | `app-password`, `migrator-password`, `dumper-password` | One password for each role | generated | the primary; the dump gets `dumper-password` |
| `api-credentials` | `database-url` | Address with the role `app` | generated | API |
| | `operator-tokens_OPERATOR_TOKEN` | The operator's bearer token | generated | API |
| | `rail-lnd` | A macaroon in hexadecimal with [four methods](lightning.md) and no more | the Lightning node's administrator | API |
| `engine-credentials` | `database-url` | Address with the role `app` | generated | engine |
| | `hetzner` | The API token of the one [project](hetzner.md#the-project-and-its-token) | whoever holds the provider account | engine |
| `migrate-credentials` | `database-url` | Address with the role `migrator` | generated | `migrate`, `recovery` |

With the entrance on, cert-manager makes one more, `api-tls`, for Traefik.

A private registry needs one more in this namespace. The overlay names it, in two patches, for every pod. `FILE` is a Docker configuration with an account that can only pull:

```text
kubectl -n provisiond create secret generic NAME --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=FILE
```

The certificate of the Lightning node in the overlay has an end: `openssl x509 -noout -enddate -in tls.cert`. Write the date where you will see it. When the node gets a new one, the API does not reach the node until the overlay has it.

## Who reaches what

| From | To |
|---|---|
| Traefik's pods | API, port 8080. With the entrance on, also cert-manager's pod for the certificate, port 8089 |
| The node itself | the status page, port 9090 |
| API | database, engine's status port, the Lightning node |
| Engine | database, port 443 of public addresses (the provider and the price venues), port 22 of public IPv4 addresses (the installation of a dedicated server) |
| `migrate`, `recovery`, dump | database |
| Database | nothing |

Everything else is refused by the policy `nothing-else`. The name server of the cluster answers all but the database.

The rules for public addresses leave out the private ranges, and k3s takes its pod and service addresses from one of them. If your pods or services have public addresses,
add these to `except` in the policy `engine` of the overlay. No network policy is a sure protection for the SSH port of the node that runs the pod: that takes the node's own firewall.

**The address that a caller is charged for.** Traefik sees the caller's real address if its Service has `externalTrafficPolicy: Local`, and writes it as the last entry of
`X-Forwarded-For`. The API believes that last entry, and only from `PROVISIOND_TRUSTED_PROXIES`. Traefik's pod changes its address with each start, so the
range has to be the node's whole pod range, and other pods share it. The range alone would therefore let any pod choose its address. The network
policy `api` closes that: of the whole range, only Traefik's pods reach the port. Neither is enough alone.

- A caller that sends its own `X-Forwarded-For` changes nothing: Traefik's entry is after it, and no other entry is read.
- A pod that calls through Traefik is charged under its own pod address.
- The node can reach every pod, from an address in the range. Whoever controls the node controls the service anyway.

[First deployment](#first-deployment) checks with a foreign pod that the policy is really enforced. Without that, do not open the entrance.

## The status page

Nothing in the cluster reads log lines, so the open alarms are on one page as JSON. Read it from the node:

```sh
curl -s "http://$(kubectl -n provisiond get service status -o jsonpath='{.spec.clusterIP}'):9090/status"; echo
```

| Field | Meaning |
|---|---|
| `healthy` | `true` only if no alarm is open and every part could be read. Otherwise the reply has the status 503 as well |
| `alarms` | Each kind with its `component`, its `count` and the time of the `oldest`. It stays until its condition is over |
| `last_engine_round` | The last round of the engine without an error. Later than 5 minutes is the alarm `engine_round_late` |
| `last_good_dump` | The last dump that passed its checks. Later than the interval of the dumps and 30 minutes is `dump_late`; a dump or an encrypted copy that failed is `dump_failed` |
| `unreadable` | The parts that could not be read: `database`, `engine`, `last_engine_round`, `last_good_dump` |

**The package has no reader for this page.** Something on the node must read it at least every five minutes, and tell a person when one of these is true: no answer within ten seconds, which
means that the API is down; a status other than 200; `healthy` is not `true`. It names the entries of `alarms` and `unreadable`, and repeats them until they are gone.

The page names no customer, address, invoice, balance or token. The alarm lines have the
details, and the [runbook](runbook.md#alarms) has the first action for each kind. The node keeps only the last 50 MB of each container's lines, and none of a deleted pod. The package
leaves out the lines of each transaction that went well (`PROVISIOND_EVENTS=outcomes`); with `all`, 50 MB are about ten minutes of an idle engine. Save the lines early all the same:

```sh
kubectl -n provisiond logs deployment/api | grep '"event":"alarm"' || true
kubectl -n provisiond logs deployment/engine | grep '"event":"alarm"' || true
```

One command raises a test alarm for a number of seconds, and it clears by itself. Use it to see that a person gets it. Six minutes are longer than the interval of any reader above, so it cannot miss it:

```sh
kubectl -n provisiond exec deployment/api -- /bin/api --test-alarm 360
```

## Build the images

On a machine with nix. The same commit gives the same digests.

```text
nix build .#image           --out-link image            && cat image/digest
nix build .#image-database  --out-link image-database   && cat image-database/digest
skopeo copy --preserve-digests oci-archive:image/image.tar          docker://YOUR.REGISTRY/provisiond:COMMIT
skopeo copy --preserve-digests oci-archive:image-database/image.tar docker://YOUR.REGISTRY/provisiond-database:COMMIT
```

Write both digests into the overlay. `--preserve-digests` makes the registry serve what was built, or fail.
`.#image-test` is for the test alone: it speaks to a stand-in provider and refuses the profile of this package.

## First deployment

Before step 1: copy `deploy/kubernetes` to a private folder, `~/provisiond-cluster`, and replace every `REPLACE` in `overlay/kustomization.yaml`.
The project at the provider is [marked](hetzner.md#the-project-and-its-token), and the [key of the encrypted copies](#the-encrypted-copies) is made. The commands run on the node, as an administrator of the cluster, with `kubectl`, `jq`, `openssl` and `curl`.
The node's clock is kept by a time server: with a clock that is late,
the engine refuses the prices of the venues as prices from the future, and nothing is sold.

**Encryption at rest is a condition.** The disk under the database volumes (STO-15) and the cluster's store of Secrets must be encrypted. If one is not, the operator accepts that risk in writing before the first deployment, and for the internal test only:
whoever gets the disk then has the customers' data, the provider's token and the macaroon. `lsblk -s -o NAME,TYPE "$(df --output=source /var/lib/rancher | tail -1)"` shows a line of the type `crypt` for a disk that is
encrypted. Nothing in the package checks this.

With Argo CD, [the command that proves the rule](#if-argo-cd-applies-the-package) must print nothing before step 1.

1. Name the two folders, and see that nothing was forgotten in the overlay.

   ```sh
   export OVERLAY=~/provisiond-cluster/overlay SECRETS=~/provisiond-secrets
   kubectl kustomize "$OVERLAY" > /tmp/provisiond.yaml
   if grep -n REPLACE /tmp/provisiond.yaml; then echo 'these values are missing' >&2; false; fi
   ```

2. Make the secrets. Put the macaroon in `api-credentials/rail-lnd` and the provider's token in `engine-credentials/hetzner` first, with an editor, not with a
   command that has the secret in it. Make the folder with `mkdir -m 700 ~/provisiond-secrets` before that. It must not be in a backup that is not encrypted.

   ```sh
   umask 077
   cd "$SECRETS"
   mkdir -p database-passwords migrate-credentials
   for role in replicator app migrator dumper; do openssl rand -hex 24 > database-passwords/$role-password; done
   address() { printf 'host=database port=5432 user=%s password=%s dbname=postgres sslmode=disable\n' "$1" "$(cat "database-passwords/$1-password")"; }
   address app > api-credentials/database-url
   address app > engine-credentials/database-url
   address migrator > migrate-credentials/database-url
   openssl rand -hex 32 > api-credentials/operator-tokens_OPERATOR_TOKEN
   test -s api-credentials/rail-lnd
   test -s engine-credentials/hetzner
   ```

3. Make the namespace and the Secrets in the cluster, and the one of a [private registry](#secrets).

   ```sh
   kubectl apply -f "$OVERLAY/../base/namespace.yaml"
   for name in database-passwords api-credentials engine-credentials migrate-credentials; do
     kubectl -n provisiond create secret generic $name --from-file="$SECRETS/$name/"
   done
   ```

4. Start everything but the API and the engine, and wait for both database servers. The first start takes about a minute.

   ```sh
   kubectl apply -k "$OVERLAY" -l 'app.kubernetes.io/component notin (api,engine)'
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   ```

5. Make the roles, and then the tables. `app` cannot log in until the migration is done.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db setup
   kubectl -n provisiond delete job migrate-now --ignore-not-found
   kubectl -n provisiond create job migrate-now --from=cronjob/migrate
   kubectl -n provisiond wait --for=condition=complete job/migrate-now --timeout=120s
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db app-on
   ```

6. Record the provider account. `~/provisiond-cluster/account.json` holds the [descriptor](hetzner.md#the-account) with both caps; begin with `"max_servers": 1`.
   With `grace_seconds`, a machine whose paid time is over is kept for that long, switched off and at our cost, and holds its place under `max_servers`: with a cap of 1, nothing is sold in that time.
   Its `currency` is the one that the provider bills in, and the overlay's `rates` price the same one.

   First [read the project](hetzner.md#read-the-project-before-you-sell) with this descriptor and this token, in a pod like the engine's. It can only read. Each offer must show `in_stock` and `image_exists` as `true` and the price that you expect,
   and the last line no server that you do not know:

   ```sh
   (
   set -euo pipefail
   kubectl -n provisiond delete pod provider-check --ignore-not-found
   kubectl create -k "$OVERLAY" -l 'app.kubernetes.io/component=engine' --dry-run=client -o json |
     jq 'select(.kind == "Deployment") | {apiVersion: "v1", kind: "Pod",
       metadata: {name: "provider-check", namespace: "provisiond", labels: .spec.template.metadata.labels},
       spec: (.spec.template.spec | .restartPolicy = "Never" | .containers |= map(if .name == "engine" then
         del(.livenessProbe, .readinessProbe, .startupProbe) + {args: ["--check-provider", "hetzner"], stdin: true, stdinOnce: true} else . end))}' |
     kubectl create -f -
   kubectl -n provisiond wait --for=condition=Ready pod/provider-check --timeout=120s
   kubectl -n provisiond attach -i provider-check -c engine < ~/provisiond-cluster/account.json > /dev/null
   DONE=0; kubectl -n provisiond wait --for=jsonpath='{.status.phase}'=Succeeded pod/provider-check --timeout=60s || DONE=1
   kubectl -n provisiond logs provider-check -c engine
   kubectl -n provisiond delete pod provider-check
   exit $DONE
   )
   ```

   Then record it:

   ```sh
   (
   set -euo pipefail
   { printf "\\set descriptor '"; tr -d '\n' < ~/provisiond-cluster/account.json; printf "'\n"
     echo "INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) VALUES('hetzner',true,:'descriptor'::jsonb);"
   } | kubectl -n provisiond exec -i database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1
   )
   ```

7. Start the engine and the API.

   ```sh
   kubectl apply -k "$OVERLAY"
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

8. Make the first dump now. Until there is one, the status page is not healthy.

   ```sh
   kubectl -n provisiond delete job dump-now --ignore-not-found
   kubectl -n provisiond create job dump-now --from=cronjob/dump
   kubectl -n provisiond wait --for=condition=complete job/dump-now --timeout=300s
   ```

9. See that the network policies are enforced: a pod of another namespace must reach neither the API nor the database. It first reaches the cluster's own API, which shows that the pod can reach anything at all: one `OPEN`,
   and then `refused` twice. The image is the one that k3s already has for its volumes.

   ```sh
   kubectl -n provisiond wait --for=condition=Ready pod -l 'app.kubernetes.io/component in (api,database)' --timeout=60s
   IMAGE=$(kubectl -n kube-system get configmap local-path-config -o jsonpath='{.data.helperPod\.yaml}' | sed -n 's/^ *image: *//p' | tr -d '"')
   CLUSTER=$(kubectl -n default get service kubernetes -o jsonpath='{.spec.clusterIP}')
   API=$(kubectl -n provisiond get service api -o jsonpath='{.spec.clusterIP}')
   DATABASE=$(kubectl -n provisiond get service database -o jsonpath='{.spec.clusterIP}')
   kubectl -n default delete pod policy-check --ignore-not-found
   kubectl -n default run policy-check --image="$IMAGE" --restart=Never --command -- sh -c "
     for to in '$CLUSTER 443' '$API 8080' '$DATABASE 5432'; do
       if nc -w 5 \$to </dev/null >/dev/null 2>&1; then echo OPEN; else echo refused; fi
     done"
   kubectl -n default wait --for=jsonpath='{.status.phase}'=Succeeded pod/policy-check --timeout=60s
   test "$(kubectl -n default logs policy-check | xargs)" = 'OPEN refused refused'
   kubectl -n default delete pod policy-check
   ```

10. Read [the status page](#the-status-page): `healthy` must be `true` within two minutes. Then go on with [the first hour](#the-first-hour).

11. Before anybody is invited: [prove that a copy opens](#prove-that-a-copy-opens), and see that another machine fetches the copies each hour.

To make an invitation, open the operator listener in a second terminal and use the token from `$SECRETS`:

```text
kubectl -n provisiond port-forward deployment/api 8081:8081
printf 'Authorization: Bearer %s' "$(cat "$SECRETS/api-credentials/operator-tokens_OPERATOR_TOKEN")" |
  curl -s -X POST -H @- -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8081/v1/invitations
```

## The first hour

After every deployment, an update or a way back too. Somebody watches for one hour and looks at these every five minutes:

```sh
kubectl -n provisiond get pods
curl -s "http://$(kubectl -n provisiond get service status -o jsonpath='{.spec.clusterIP}'):9090/status"; echo
```

**Roll back** at once ([Back to the previous image](#back-to-the-previous-image)) if one of these is there after the first five minutes:

- `RESTARTS` of `api` or `engine` goes up between two looks, or one of them is not `READY 1/1`;
- `unreadable` has `database`, `engine` or `last_engine_round` in two looks, one after the other;
- `alarms` has `engine_round_late`, `database_checkout_failing`, `commit_observer_lost`, `standby_not_confirming` in two looks, one after the other;
- `alarms` has `ledger_audit_mismatch`, `meter_quarantine` or `cancellation_unfinished` once, and it was not there before the update. First [stop selling](#stop-selling-at-once).

**Do not roll back** for `lightning_rail_unreachable`, `holdings_unavailable`, `rate_outage`, `rate_source_excluded` or `provider_credential_refused`: they come from outside,
and the previous image has them too. The [runbook](runbook.md#alarms) has the action.

## If Argo CD applies the package

**The application of this package has no automatic sync, from its first day on, and never gets one.** With it, Argo CD would start the engine again in the middle of a stop, an update or a restore.
Without it, Argo CD shows how Git and the cluster differ, and a person applies, with the procedures of this page. The example has generic names. `path` is the folder in Git that has the overlay:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: NAME
  namespace: argocd
  annotations:
    # A parent application neither prunes nor deletes this one.
    argocd.argoproj.io/sync-options: Prune=false,Delete=false
  # No `finalizers`: with resources-finalizer.argocd.argoproj.io, deleting this object deletes what it applied.
spec:
  project: default
  source:
    repoURL: https://git.example.org/cluster.git
    targetRevision: main
    path: provisiond-cluster/overlay
  destination:
    server: https://kubernetes.default.svc
    namespace: provisiond
  # No `syncPolicy.automated`: nothing is applied, started or pruned by itself.
```

- **Before the first deployment, and again before a restore,** this must print nothing. If it prints an automatic sync or a finalizer, correct the application in Git, where its parent takes it from, and repeat it.

  ```sh
  kubectl -n argocd get application NAME -o jsonpath='{.spec.syncPolicy.automated}{.metadata.finalizers}'
  ```

- **Git goes down first and comes up last.** The overlay has the numbers of the API, the engine and the database under `replicas`. Before a procedure stops one of them, commit 0 for what it stops, and sync by hand. When the procedure is over and
  the service is healthy, commit the numbers that run, and sync: that changes nothing. So a sync in the middle can stop something, and never start it. What stays stopped stays at 0 in Git until [Start again](#start-again) is over.
- **A sync that fails because Argo CD cannot read Git has changed nothing.** Repeat it, and go on only when Argo CD says that it is synced to the new commit.
- **Stop nothing before Argo CD has the new commit.** If it cannot read Git after the API and the engine are stopped, the service stays down until it can. Refresh first, and go on when this prints the commit:

  ```sh
  kubectl -n argocd annotate application NAME argocd.argoproj.io/refresh=hard --overwrite
  kubectl -n argocd get application NAME -o jsonpath='{.status.sync.revision}'
  ```

- **A commit and a sync take the place of `kubectl apply`.** Where a procedure applies everything but the API and the engine, commit the new overlay with 0 for both. Where it applies everything, commit 1 for both. The first deployment begins with 0 for both,
  and its sync also brings the Secrets of step 3, if they are sealed in Git.
- **For the way back,** commit the folder that step 1 of the update kept, first with 0 for both. The commit before the present one is not it: that one has the new images already.
- **Afterwards, make Git equal to what runs:** the same digests and the same overlay. With `OVERLAY` as the folder of a fresh checkout, this shows on each object only the annotation
  `argocd.argoproj.io/tracking-id`, which Argo CD writes by itself, and the `generation` with it:

  ```sh
  kubectl diff -k "$OVERLAY"
  ```

The second guard is in the package: the namespace and the four volume claims carry the same annotation, so Argo CD keeps the books and the dumps also when somebody prunes, or deletes the application with everything in it.
The test in the virtual machine has no Argo CD, so it does not run these commands.

## Stop selling at once

1. No order gets a licence after this command, also none that waits. Machines that run go on, and are metered and deleted as usual.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1 -c \
     "UPDATE provisiond.provider_accounts SET descriptor = descriptor || '{\"max_servers\": 0}' WHERE account = 'hetzner'"
   ```

2. An order that had its licence a second before can still be sent. Look at the provider's console once, after a minute.

To take no more money either, stop the API: `kubectl -n provisiond scale deployment/api --replicas=0`. An invoice that a customer already has can still be paid at the
Lightning node until it expires. The API credits it when it runs again.

To sell again, put the number of the account back:

```sh
kubectl -n provisiond exec database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1 -c \
  "UPDATE provisiond.provider_accounts SET descriptor = descriptor || '{\"max_servers\": 1}' WHERE account = 'hetzner'"
```

## An abuse notice

The provider forwards a complaint about one address, with a time by which it wants an answer. Follow [the page about abuse](abuse.md) on the node. It finds the customer and deletes every machine of theirs. Open the operator listener in a second terminal
(`kubectl -n provisiond port-forward deployment/api 8081:8081`), and give the names of that page their meaning in the cluster:

```sh
OP=http://127.0.0.1:8081
HETZNER_TOKEN_FILE=~/provisiond-secrets/engine-credentials/hetzner
auth() { printf 'Authorization: Bearer %s\n' "$(cat ~/provisiond-secrets/api-credentials/operator-tokens_OPERATOR_TOKEN)"; }
psql() { kubectl -n provisiond exec -i database-0 -c primary -- psql "${@/#service=*/dbname=postgres}"; }
```

## Stop everything

With Argo CD, [Git goes down first](#if-argo-cd-applies-the-package).

1. Stop the API and the engine, and see that they are gone.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   ```

2. Only if the node itself goes down: stop the database too. It ends every session and shuts down cleanly.

   ```sh
   kubectl -n provisiond scale statefulset/database --replicas=0
   kubectl -n provisiond wait --for=delete pod/database-0 --timeout=120s
   ```

**What then happens to the rented servers: nothing, and that costs money.** They run on at the provider. Nobody meters them, deletes one whose credit is used up, or stops
one at its traffic limit. When the engine runs again, it charges the time that passed, as far as the credit goes, and deletes what is
due, or first switches it off for its [grace](runbook.md#machines-in-a-runway-grace). The rest is our loss. If the service stays down for more than a few hours, delete the servers in the provider's console: the
engine finds them gone and ends their meters. If the provider's token may have leaked, [replace it](provider-token.md) first.

Never use `kubectl delete -k` or delete the namespace: that deletes the volumes with the books and the dumps.

## Start again

1. Start the database, and then the two others.

   ```sh
   kubectl -n provisiond scale statefulset/database --replicas=1
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

A restart of the node needs none of this: everything comes back by itself. The API and the engine wait until the database answers.

## Update

With Argo CD, [Git goes down first](#if-argo-cd-applies-the-package).
An engine that is started between steps 4 and 5 all the same cannot log in, and `migrate` refuses while one is still connected.

The service is down for one to two minutes. Machines run on, and the time is metered afterwards.

1. Keep the overlay that runs now. It is the way back.

   ```sh
   export OVERLAY=~/provisiond-cluster/overlay
   rm -rf ~/provisiond-cluster-previous
   cp -a ~/provisiond-cluster ~/provisiond-cluster-previous
   ```

2. Copy the new release's `deploy/kubernetes/base` and `ingress` over the ones in `~/provisiond-cluster`, and write the new digests into
   `overlay/kustomization.yaml`. Read the difference:

   ```sh
   kubectl diff -k "$OVERLAY" || test $? = 1
   ```

3. Make a dump. Without a good one, do not go on.

   ```sh
   kubectl -n provisiond delete job dump-now --ignore-not-found
   kubectl -n provisiond create job dump-now --from=cronjob/dump
   kubectl -n provisiond wait --for=condition=complete job/dump-now --timeout=300s
   (
   set -euo pipefail
   kubectl -n provisiond logs job/dump-now | grep -o 'provisiond-[0-9TZ]*\.dump' | tail -1 | tee ~/provisiond-cluster-previous/dump
   )
   ```

   The name of the dump is printed, and kept beside the previous overlay.

4. Stop the API and the engine, and close the application's login.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db app-off
   ```

5. Apply all but the API and the engine, and migrate. A release without a new migration does nothing here.

   ```sh
   kubectl apply -k "$OVERLAY" -l 'app.kubernetes.io/component notin (api,engine)'
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   kubectl -n provisiond delete job migrate-now --ignore-not-found
   kubectl -n provisiond create job migrate-now --from=cronjob/migrate
   kubectl -n provisiond wait --for=condition=complete job/migrate-now --timeout=300s
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db app-on
   ```

6. Start the new engine and the new API.

   ```sh
   kubectl apply -k "$OVERLAY"
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

7. Watch [the first hour](#the-first-hour).

If the migration fails, nothing of it is kept that is not whole. Read `kubectl -n provisiond logs job/migrate-now`, run `app-on` and start the previous image.

## Back to the previous image

1. Ask the previous image whether it can read the database as it is now. It prints nothing and ends well if it can.

   ```sh
   export PREVIOUS=~/provisiond-cluster-previous/overlay
   (
   set -euo pipefail
   IMAGE=$(kubectl kustomize "$PREVIOUS" | grep -o 'image: .*/provisiond@sha256:.*' | head -1 | cut -c8-)
   kubectl -n provisiond delete job schema-check --ignore-not-found
   kubectl -n provisiond create job schema-check --from=cronjob/recovery --dry-run=client -o json |
     kubectl patch --local -f - --type=json -o json -p "[
       {\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/args\",\"value\":[\"--check-schema\"]},
       {\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/image\",\"value\":\"$IMAGE\"}]" |
     kubectl create -f -
   kubectl -n provisiond wait --for=condition=complete job/schema-check --timeout=60s
   )
   ```

2. **If that job fails, there is no way back to this image:** a migration ran, and there is no migration backwards. Read the reason with
   `kubectl -n provisiond logs job/schema-check`. Then either go on with a repaired new image, or restore the dump of step 3 of the update with the previous image. The
   restore loses everything after that dump, so take it only when the new version damages money or machines. For the restore:

   - Put everything of the previous release in place, with the API and the engine stopped. The jobs of the new one do not work on the old books.

     ```sh
     (
     set -euo pipefail
     PREVIOUS=~/provisiond-cluster-previous/overlay
     kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
     kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
     kubectl apply -k "$PREVIOUS" -l 'app.kubernetes.io/component notin (api,engine)'
     kubectl create -k "$PREVIOUS" -l 'app.kubernetes.io/component in (api,engine)' --dry-run=client -o json |
       jq 'if .kind == "Deployment" then .spec.replicas = 0 else . end' | kubectl apply -f -
     kubectl -n provisiond rollout status statefulset/database --timeout=300s
     )
     ```

   - Do step 4 here.
   - Do all steps of [Restore a dump](#restore-a-dump), with this in the place of its step 4:

     ```sh
     kubectl -n provisiond exec database-0 -c primary -- provisiond-db restore "/dumps/files/$(cat ~/provisiond-cluster-previous/dump)"
     ```

3. If it is complete, stop the new version and start the previous one.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   kubectl apply -k "$PREVIOUS"
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

4. `~/provisiond-cluster` still names the refused image, and the next `apply` would start it again. Put the previous folder in its place.

   ```sh
   rm -rf ~/provisiond-cluster-refused
   mv ~/provisiond-cluster ~/provisiond-cluster-refused
   cp -a ~/provisiond-cluster-previous ~/provisiond-cluster
   ```

## Replace a secret

Every case ends with this step, which gives the cluster the new files. `kubectl replace` keeps no second copy, as `kubectl apply` would.

```sh
export SECRETS=~/provisiond-secrets
secret() (
  set -euo pipefail
  kubectl -n provisiond create secret generic "$1" --from-file="$SECRETS/$1/" --dry-run=client -o yaml | kubectl replace -f -
)
```

**The provider's token** has [a page of its own](provider-token.md), for the case that it leaked too.

**The Lightning macaroon, or the operator's token.**

1. Write the new macaroon to `$SECRETS/api-credentials/rail-lnd`, or make a new operator token:

   ```sh
   (umask 077; openssl rand -hex 32 > "$SECRETS/api-credentials/operator-tokens_OPERATOR_TOKEN")
   ```

2. Restart the API:

   ```sh
   secret api-credentials
   kubectl -n provisiond rollout restart deployment/api
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

3. For a macaroon: delete its root key at the node (`lncli deletemacaroonid`). Until then the old one still works. If LND's certificate or address changed too, change them in the overlay and apply it.

**The database passwords,** all four together.

1. Stop the API and the engine, and make the new files.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   cd "$SECRETS"
   (umask 077
    for role in replicator app migrator dumper; do openssl rand -hex 24 > database-passwords/$role-password; done
    address() { printf 'host=database port=5432 user=%s password=%s dbname=postgres sslmode=disable\n' "$1" "$(cat "database-passwords/$1-password")"; }
    address app > api-credentials/database-url
    address app > engine-credentials/database-url
    address migrator > migrate-credentials/database-url)
   for name in database-passwords api-credentials engine-credentials migrate-credentials; do secret $name; done
   ```

2. Wait until the running pod sees the new files, give the roles their new passwords, and restart the database with them.

   ```sh
   until kubectl -n provisiond exec database-0 -c primary -- cat /credentials/app-password | cmp -s - database-passwords/app-password; do sleep 5; done
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db setup
   kubectl -n provisiond rollout restart statefulset/database
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   ```

3. Start the two others.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

## A full disk

The signs: `dump_failed`, `standby_not_confirming` or `database_checkout_failing` on the status page, and `No space left on device` in a log. Nothing that was acknowledged is lost, because a
commit that cannot be written is not acknowledged.

1. See what is full.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- df -h /data/primary /dumps
   kubectl -n provisiond exec database-0 -c primary -- du -sh /data/primary /dumps || true
   kubectl -n provisiond exec database-0 -c standby -- du -sh /data/standby
   ```

2. Stop the API and the engine.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   ```

3. Make room, in this order: unused images and logs of the node (`k3s crictl rmi --prune`), a folder `aside-…` of a finished restore, and then the older dumps. This keeps the newest six:

   ```sh
   (
   set -euo pipefail
   kubectl -n provisiond delete job prune-now --ignore-not-found
   kubectl -n provisiond create job prune-now --from=cronjob/dump --dry-run=client -o json |
     kubectl patch --local -f - --type=json -o json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/command","value":["/bin/provisiond-db","prune","6"]}]' |
     kubectl create -f -
   kubectl -n provisiond wait --for=condition=complete job/prune-now --timeout=60s
   )
   ```

   Never delete anything in a folder `pgdata`, `pg_wal` least of all.

4. Restart the database, and start the rest when both servers are ready.

   ```sh
   kubectl -n provisiond delete pod database-0
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   ```

5. Make a dump as in step 8 of the first deployment, and read the status page.

## Dumps

Each hour, one dump is written under another name, read back to its end with `pg_restore`, looked through for the ledger, compared with a smallest size, and only then renamed. Dumps and prunings, by the clock or by hand, wait for each other. A dump that fails any of these ends the job
with an error, writes an alarm line and raises `dump_failed`; the good ones before it stay. The newest 168 are kept, a week. The one of 03:00 is finished or has failed
by 03:14, in time for the copy of the volumes at 03:30 UTC that takes them off the host. `dump-hours` in the overlay is the one setting for the interval, also for the page's limit.

The volume `dumps` is on the node, and its dumps are not encrypted: they hold every customer's data and
the hashes of their credentials. The macaroon, the provider's token and the passwords are not in them.

**What can be lost:**

- **The database alone:** everything after the last good dump, about an hour.
- **The disks:** everything after the last encrypted copy that another machine has. That is about an hour if one fetches them each hour. **If nobody does, it is a day at best:** then only a nightly copy of the volumes is left, if the node has one that leaves it. The package makes none and does not look for one.

Both are accepted for the internal test only.

The nightly copy of the two database volumes themselves is no backup: the files change while they are copied. Restore from a dump.

## The encrypted copies

Each dump that passed its checks is also written encrypted, to the public key that the overlay names as `dump-recipient`. Nothing in the cluster can open it again.

| | |
|---|---|
| Claim | `dumps-encrypted`, in the namespace `provisiond`. It is `Pending` until the first dump, and Argo CD says `Progressing` so long |
| File | `provisiond-YYYYMMDDTHHMMSSZ.dump.age`, with the UTC time at which the dump started. A file with any other name is not complete |
| Kept there | the last 48 |
| Folder on the node | what the next command prints |

```sh
kubectl get pv "$(kubectl -n provisiond get pvc dumps-encrypted -o jsonpath='{.spec.volumeName}')" -o jsonpath='{.spec.local.path}{.spec.hostPath.path}{"\n"}'
```

**A copy on the cluster's node is not off the host.** A timer on another machine has to fetch it there each hour, and to keep the last 48 and one of each day for 30 days.

Its key can read that one folder, and nothing else. Make one for the timer alone, and put its public half into `/root/.ssh/authorized_keys` on the node, as this one line, with what the command printed in the place of `FOLDER`. `rrsync` comes with rsync:

```text
restrict,command="rrsync -ro FOLDER" ssh-ed25519 PUBLIC-HALF dumps
```

With it the timer gets no shell on the node, writes nothing there, and reads no other folder. `TIMER` is `root@` and the node's address, with the timer's key:

```sh
mkdir -p copies
rsync -rt --ignore-existing --include='provisiond-*.dump.age' --exclude='*' "$TIMER:" copies/
```

To open a copy or to restore one is the work of a person, who reaches the node with an administrator login of their own, never with the timer's key. Below, `NODE` is that login. The timer has to tell a person when its newest file is older than two hours. The status page knows nothing of it.

### The key

Make it once, on a machine that is not of the cluster, with [age](https://age-encryption.org):

```sh
mkdir -m 700 provisiond-key
age-keygen -o provisiond-key/dump.key
age-keygen -y provisiond-key/dump.key
```

The last line is the public half: write it into the overlay as `dump-recipient`. Put the line `AGE-SECRET-KEY-…` of the file into a password vault, read it there once more, and delete the folder. **The private half stays on no machine, and never comes near the
cluster.** Without it no copy can be opened, by anybody. For a new key, change the overlay and apply it; the older copies still need the older key.

## Prove that a copy opens

Before anybody is invited, and again after a new key or a new version of PostgreSQL. It opens one copy on a machine that is not the node, and compares its books with the ones in the cluster. That machine needs `age`, `rsync`,
`ssh` and PostgreSQL 18. Work there as an ordinary user, in an empty folder on an encrypted disk. `NODE` is here your own administrator login on the node.

1. On both machines, write down what is compared: the number of rows of each table, the sum of each kind of entry in the ledger, and the sum of the balances.

   ```sh
   cat > ~/books.sql <<'SQL'
   SELECT format('SELECT %L, count(*) FROM provisiond.%I', tablename, tablename) FROM pg_tables WHERE schemaname = 'provisiond' ORDER BY tablename \gexec
   SELECT 'ledger', kind, count(*), sum(amount_sats) FROM provisiond.ledger_entries GROUP BY kind ORDER BY kind;
   SELECT 'balances', count(*), sum(balance_after) FROM
     (SELECT DISTINCT ON (tenant_id) balance_after FROM provisiond.ledger_entries ORDER BY tenant_id, seq DESC) newest;
   SQL
   ```

2. On the node: stop the two writers for a minute, make a dump, and count.

   ```sh
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   kubectl -n provisiond delete job dump-now --ignore-not-found
   kubectl -n provisiond create job dump-now --from=cronjob/dump
   kubectl -n provisiond wait --for=condition=complete job/dump-now --timeout=300s
   kubectl -n provisiond exec -i database-0 -c primary -- psql -XAtq -v ON_ERROR_STOP=1 < ~/books.sql > ~/books-node.txt
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   kubectl -n provisiond rollout status deployment/api --timeout=180s
   (
   set -euo pipefail
   kubectl -n provisiond logs job/dump-now | grep -o 'provisiond-[0-9TZ]*\.dump' | tail -1 | tee ~/dump-node.txt
   )
   ```

3. On the other machine: fetch the copies as the timer does, [with `TIMER`](#the-encrypted-copies), and with your own login the counts and the name of this dump: `scp "$NODE:books-node.txt" "$NODE:dump-node.txt" .`

4. There, load the copy of this very dump, and no older one, into an empty PostgreSQL that listens on no network, and compare. The block asks for the key: paste its line from the vault. It is not shown, and never in a file.

   ```sh
   (
   set -euo pipefail
   COPY=copies/$(cat dump-node.txt).age
   test -s "$COPY"
   read -rsp 'The key from the vault: ' KEY
   initdb -D check -U postgres --auth=trust --no-locale --encoding=UTF8 > /dev/null
   pg_ctl -D check -w -l check/log -o "-c listen_addresses='' -k $PWD/check" start
   age --decrypt -i <(printf '%s\n' "$KEY") "$COPY" |
     pg_restore -h "$PWD/check" -U postgres -d postgres --no-owner --no-privileges --exit-on-error
   psql -h "$PWD/check" -U postgres -d postgres -XAtq -v ON_ERROR_STOP=1 -f ~/books.sql > books-copy.txt
   diff books-node.txt books-copy.txt
   echo 'the copy has the same books'
   )
   ```

5. Remove the opened books from that machine, also when step 4 failed.

   ```sh
   pg_ctl -D check -m fast stop
   rm -rf check
   ```

## Restore a dump

With Argo CD, [the command that proves the rule](#if-argo-cd-applies-the-package) must print nothing before step 1, and nobody presses Sync until this is over.

For a database that is lost or damaged. When only the standby is damaged, do not restore: see the end of this section.

1. Stop everything that writes, and the timer of the dumps.

   ```sh
   kubectl -n provisiond patch cronjob dump -p '{"spec":{"suspend":true}}'
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   kubectl -n provisiond scale statefulset/database --replicas=0
   kubectl -n provisiond wait --for=delete pod/database-0 --timeout=120s
   ```

2. Move the old files aside. They stay on the volumes for whoever has to look for a payment later. After a loss of the disks there is nothing to move: make the [first deployment](#first-deployment) up to step 4 with the Secrets of the old one, and go on with step 3 here.
   The job refuses, and moves nothing, while a server still uses the files.

   ```sh
   kubectl -n provisiond delete job set-aside-now --ignore-not-found
   kubectl -n provisiond create job set-aside-now --from=cronjob/set-aside
   kubectl -n provisiond wait --for=condition=complete job/set-aside-now --timeout=120s
   ```

3. Start an empty pair, and make its roles.

   ```sh
   kubectl -n provisiond scale statefulset/database --replicas=1
   kubectl -n provisiond rollout status statefulset/database --timeout=300s
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db setup
   ```

4. Restore the newest dump, or name another one. The last line shows how old the books are: write it down. From here to step 6 the API and the engine cannot log in, whoever starts them.
   Only one restore runs at a time: a second one, and `app-on`, refuse until the first has ended.

   ```sh
   (
   set -euo pipefail
   kubectl -n provisiond exec database-0 -c primary -- ls -l /dumps/files
   DUMP=$(kubectl -n provisiond exec database-0 -c primary -- ls /dumps/files | grep 'dump$' | sort | tail -1)
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db restore "/dumps/files/$DUMP"
   )
   ```

   If the volume `dumps` is gone, or its dumps are bad, take [an encrypted copy](#from-an-encrypted-copy) in the place of this step.

5. Tell the service that its history was replaced ([recovery](recovery.md)). The identifier is made once and used again if this step has to be repeated. For another restore it is a new one: delete the file `incident` first. If `recovery report` shows that the restored books already had an open incident, put its
   identifier in the place of `none`.

   ```sh
   recovery() ( # NAME ARGUMENTS…
     set -euo pipefail
     name=recovery-$1; shift
     kubectl -n provisiond delete job "$name" --ignore-not-found
     kubectl -n provisiond create job "$name" --from=cronjob/recovery --dry-run=client -o json |
       kubectl patch --local -f - --type=json -o json -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/args\",\"value\":$(printf '%s\n' "$@" | jq -Rnc '[inputs]')}]" |
       kubectl create -f -
     kubectl -n provisiond wait --for=condition=complete "job/$name" --timeout=60s
     kubectl -n provisiond logs "job/$name"
   )
   test -s ~/provisiond-cluster/incident || cat /proc/sys/kernel/random/uuid > ~/provisiond-cluster/incident
   recovery report report
   recovery establish establish "$(cat ~/provisiond-cluster/incident)" none
   ```

6. Stop selling before anything starts, because the books do not know every machine. Then open the login of the API and the engine. `app-on` refuses if step 5 has not succeeded since this restore.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1 -c \
     "UPDATE provisiond.provider_accounts SET descriptor = descriptor || '{\"max_servers\": 0}' WHERE account = 'hetzner'"
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db app-on
   ```

7. Start the engine, and then the API. The API asks the Lightning node about every invoice in the books before it answers anybody, so the node has to run.
   The line with `until` prints the engine's word that it holds back what the old history had queued. If nothing comes within two minutes, read the engine's log and do not start the API.

   ```sh
   kubectl -n provisiond scale deployment/engine --replicas=1
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   until kubectl -n provisiond logs deployment/engine | grep '"event":"recovery_step_acknowledged".*"step":2'; do sleep 2; done
   kubectl -n provisiond scale deployment/api --replicas=1
   kubectl -n provisiond rollout status deployment/api --timeout=300s
   kubectl -n provisiond patch cronjob dump -p '{"spec":{"suspend":false}}'
   ```

8. Find [what is missing](#the-last-hour-is-missing). Only when every line of it is explained, sell again, as [Stop selling at once](#stop-selling-at-once) says.

9. For an hour after step 7 no machine is switched off or deleted for its credit. After it, what is due goes on, also while the incident is open. Close the incident then. Until it is closed, `recovery_incident_open` is on the status page. A refusal names what is still missing; wait and repeat.

   ```sh
   recovery close close "$(cat ~/provisiond-cluster/incident)"
   mv ~/provisiond-cluster/incident ~/provisiond-cluster/incident-closed
   ```

### From an encrypted copy

In the place of step 4, on the machine that has the copies, by a person: `NODE` is your own administrator login on the node. The block asks for the key: paste its line from the vault. It is not shown, never in a file, and never on the node, which gets the opened dump alone, through ssh.

```sh
(
set -euo pipefail
read -rsp 'The key from the vault: ' KEY
COPY=$(ls copies/provisiond-*.dump.age | sort | tail -1)
age --decrypt -i <(printf '%s\n' "$KEY") "$COPY" |
  ssh "$NODE" kubectl --kubeconfig .kube/provisiond --context provisiond -n provisiond exec -i database-0 -c primary -- provisiond-db restore -
)
```

### The last hour is missing

What happened after the dump is not in the restored books. Step 6 of the restore closed the sale, and **no new order is taken until the node's payments and the provider's servers both agree with the books,** or each difference is
explained in the incident's record.

| What happened after the dump | What the recovery does by itself | What a person does |
|---|---|---|
| A deposit from before the dump was paid | The API finds the payment at the Lightning node at its start, and credits it once | nothing |
| A deposit was made and paid | **Nothing.** The books have no trace of it, and nothing is credited without one | finds it with steps 1, 2 and 4, and pays it back or writes it down |
| A server was ordered | The status page shows `unrecorded_provider_resource`, and the account sells nothing until it is gone. It is never attached to a customer | finds it with step 3 and its owner with step 4, and deletes it only with that owner |
| A server was deleted | Two complete account passes find it gone, and its meter ends at the last proof | credits the hours that were charged twice |
| A machine's time was charged | It is charged again from the books' last mark, and once in these books | nothing |
| A machine's time was extended | **Nothing.** The money is in the customer's balance again, and the machine ends at its older date | tells the customer at once to extend it again: an hour after step 7 of the restore it can be switched off or deleted |

Write to every customer first: each spending token is dead after a restore. The recovery credential makes a new one with `POST /v1/recovery/revoke`.

1. **Payments.** The Lightning node knows them, if its data survived: it is often on the same host. As its administrator, list every paid invoice of the service, and bring the file to the cluster's node:

   ```sh
   (
   set -euo pipefail
   rm -f ~/paid-node.txt
   lncli listinvoices --max_invoices 100000 |
     jq -r 'if (.invoices | length) >= 100000 then error("the list is cut: raise both numbers") else
       .invoices[] | select(.state == "SETTLED" and .memo == "provisiond deposit") | "\(.r_hash) \(.amt_paid_sat) \(.settle_date)" end' |
     sort > ~/paid-node.new
   mv ~/paid-node.new ~/paid-node.txt
   )
   ```

2. On the cluster's node, list the ones that the books do not have, with their satoshis and the time:

   ```sh
   (
   set -euo pipefail
   kubectl -n provisiond exec database-0 -c primary -- psql -XAtq -v ON_ERROR_STOP=1 -c \
     "SELECT d.payment_hash FROM provisiond.payments p JOIN provisiond.deposits d ON d.id = p.deposit_id" | sort > ~/paid-books.txt
   join -v 1 ~/paid-node.txt ~/paid-books.txt
   )
   ```

   Each line is money of somebody. A customer proves a payment with the invoice and its preimage. Pay it back over Lightning, or keep the amount in the incident's record. Step 4 can say whose deposit it was.
   **Do steps 1 and 2 again when more than an hour has passed since the API was stopped** in step 1 of the restore, or was lost. An invoice that the books do not know can be paid until it expires, and that is an hour at most.
   If the node's data is gone too, only the customers can tell: ask all of them.

3. **Servers.** The provider's own list, against the books. The first command after the two lists prints what only the provider has, and the second what only the books have.

   ```sh
   (
   set -euo pipefail
   SECRETS=~/provisiond-secrets
   printf 'Authorization: Bearer %s' "$(cat "$SECRETS/engine-credentials/hetzner")" |
     curl -sS --fail-with-body -H @- 'https://api.hetzner.cloud/v1/servers?per_page=50' |
     jq -r 'if .meta.pagination.next_page then error("more than 50 servers: read the other pages too") else
       .servers[] | "\(.id) \(.labels.provisiond_operation // "no-label") \(.name) \(.created)" end' | sort > ~/servers-provider.txt
   kubectl -n provisiond exec database-0 -c primary -- psql -XAtq -v ON_ERROR_STOP=1 -c \
     "SELECT external_id FROM provisiond.machines WHERE state <> 'deleted'" | sort > ~/servers-books.txt
   join -v 1 ~/servers-provider.txt ~/servers-books.txt
   join -v 2 ~/servers-provider.txt ~/servers-books.txt
   )
   ```

   One that only the books have is gone at the provider: the engine finds that by itself within a few minutes.
   For one that only the provider has, the line shows the provider's number, the operation that ordered it, the name and the time. **The name proves nothing:** two customers can choose the same one.

4. **Whose they are.** The old files say it, if they survived. Give it the payment hashes of step 2, and **both the number and the operation** of each server of step 3. It looks in every folder `aside-…`, and prints for each: what it is, what you gave, what
   belongs to it (the operation of a server, the server of an operation, the deposit of a payment), the tenant and the time. It starts the old database for that, which changes the old files. If the case may need them as evidence, copy the folder first.

   ```sh
   (
   set -euo pipefail
   LOST='NUMBERS OPERATIONS PAYMENT-HASHES'
   kubectl -n provisiond exec -i database-0 -c primary -- bash -s -- $LOST <<'OLD'
   exec 8>/data/primary/aside.lock
   flock -n 8 || { echo 'another lookup still runs' >&2; exit 1; }
   unread=0 old=
   stop() { [ ! -f "$old/postmaster.pid" ] || pg_ctl -D "$old" -s -m fast stop; }
   trap stop EXIT
   for old in /data/primary/aside-*; do
     rm -f "$old/postmaster.pid" # of a crash: its number can be the one of the running database
     pg_ctl -D "$old" -s -w -l /tmp/old.log -o "-p 5440 -k /tmp -c listen_addresses= -c shared_buffers=16MB -c hba_file=/share/provisiond/pg_hba.conf" start ||
       { echo "$old does not start" >&2; unread=1; stop; continue; }
     psql -h /tmp -p 5440 -XAtq -v ON_ERROR_STOP=1 -v lost="$*" <<'SQL' || { echo "$old cannot be read" >&2; unread=1; }
   SELECT 'operation', o.id::text, m.external_id, o.tenant_id, o.created_at FROM provisiond.operations o
     LEFT JOIN provisiond.machines m ON m.id = o.machine_id WHERE o.id::text = ANY(string_to_array(:'lost', ' '))
   UNION ALL SELECT 'server', m.external_id, o.id::text, m.tenant_id, m.created_at FROM provisiond.machines m
     LEFT JOIN provisiond.operations o ON o.machine_id = m.id AND o.kind = 'create' WHERE m.external_id = ANY(string_to_array(:'lost', ' '))
   UNION ALL SELECT 'deposit', payment_hash, id::text, tenant_id, created_at FROM provisiond.deposits WHERE payment_hash = ANY(string_to_array(:'lost', ' '));
   SQL
     stop
   done
   exit $unread
   OLD
   )
   ```

   If it ends with an error, a folder could not be read, and an empty answer proves nothing.
   A label can be changed or removed by whoever has the provider's token; the number cannot. **If the number and the label lead to different operations, delete nothing,** and ask the customers of both.
   If the old files do not know a server, its customer has to prove it: they name its address, and with their SSH key they put a word that you choose where you can read it from outside. A host name is no proof.
   With its owner known, tell them to save the data, agree on a time, and delete the server and its address in the provider's console, and the SSH key too if there is an alarm `unowned_provider_key`. We bear its cost.
   **If nobody proves it, it stays and we pay.** The account sells nothing in that time.

5. Do all of them again. Every line that is left has its explanation in the incident's record. Then go on with step 8 of the restore.

### Only the standby is damaged

The primary still has everything, and nothing commits. Stop everything, move the standby's files aside inside its volume, and start the pair again. The standby copies the primary, and no incident is needed. The job works on the volume alone, so it does not matter whether the standby still starts.

```sh
(
set -euo pipefail
kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
kubectl -n provisiond scale statefulset/database --replicas=0
kubectl -n provisiond wait --for=delete pod/database-0 --timeout=120s
kubectl -n provisiond delete job set-aside-now --ignore-not-found
kubectl -n provisiond create job set-aside-now --from=cronjob/set-aside --dry-run=client -o json |
  kubectl patch --local -f - --type=json -o json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/command","value":["/bin/provisiond-db","set-aside","standby"]}]' |
  kubectl create -f -
kubectl -n provisiond wait --for=condition=complete job/set-aside-now --timeout=120s
kubectl -n provisiond scale statefulset/database --replicas=1
kubectl -n provisiond rollout status statefulset/database --timeout=600s
kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
kubectl -n provisiond rollout status deployment/engine --timeout=180s
kubectl -n provisiond rollout status deployment/api --timeout=180s
)
```

## The public entrance

The go-live step, and not before it. **It makes the host name public for good:** in the DNS, and in the public logs of certificates. Everything but HTTPS can be tested without it, through the Service `api`.

**To let only some addresses in, do steps 1 and 3 only, and this in place of step 2:** its Ingress has no address filter. Leave `- ../ingress` commented out, and put into the overlay an `IngressRoute` for the host that names a `Middleware` with `ipAllowList`, and a
`Certificate` for its Secret, with a copy of `ingress/network.yaml` if the issuer proves the name over HTTP. Do not trust an annotation instead: one that the proxy does not know is ignored without an error, and the entrance is then open to everybody. Traefik reads `traefik.ingress.kubernetes.io/...` only with its
`kubernetesIngress` provider, and not with `kubernetesIngressNGINX`, which serves the class `nginx`; an `IngressRoute` works beside both. Apply it with `kubectl apply -k "$OVERLAY"`, and prove the filter before the name is in the DNS: from an address that is not on the list,
`curl -k --resolve YOUR.HOST:443:NODE-ADDRESS https://YOUR.HOST/v1/balance` must answer 403, also with an `X-Forwarded-For` that names an allowed one. `kubectl -n provisiond get ingress,ingressroute` must show the route and no Ingress.

1. Check that Traefik keeps the caller's address. This must print `Local`; otherwise every caller has the same address and shares one limit.

   ```sh
   kubectl -n kube-system get service traefik -o jsonpath='{.spec.externalTrafficPolicy}{"\n"}'
   ```

2. In the overlay, set `host`, `issuer` and `ingress-class`, and take the comment sign from `- ../ingress`. If the issuer proves the name over HTTP, its solver must name the same class:
   `kubectl get clusterissuer NAME -o jsonpath='{.spec.acme.solvers}'`. Then apply it.

   ```sh
   kubectl apply -k "$OVERLAY"
   kubectl -n provisiond get ingress api
   ```

3. Wait for the Secret `api-tls`, and read the API from outside: `curl -i https://YOUR.HOST/v1/offerings`. An answer from the API, also a refusal, shows that the way is open.

To close it again: take the entrance out of the overlay (the comment sign before `- ../ingress`, or the `IngressRoute` of a filtered one), then delete what the cluster still has. `kubectl -n provisiond delete ingress api --ignore-not-found`, and for a filtered entrance `kubectl -n provisiond delete ingressroute NAME`. `kubectl -n provisiond get ingress,ingressroute` must then show neither: one that stays goes on letting its addresses in.
