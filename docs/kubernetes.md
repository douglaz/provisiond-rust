# provisiond on a small Kubernetes cluster

One API, one engine and one database pair on a single node, for the internal test that [scope](scope.md#the-internal-test-profile)
describes. The files are in [deploy/kubernetes/](../deploy/kubernetes/). The reasons are in
[D-191 to D-195](decisions.md#d-191-a-package-for-one-node-with-both-database-servers-in-one-pod).

Every procedure below is a list of steps with literal commands. The test in a virtual machine runs these same blocks from this file, so
a command that does not work fails the test. Stop at the first command that fails, and read what it printed.

- [What runs](#what-runs) · [Secrets](#secrets) · [Who reaches what](#who-reaches-what) · [The status page](#the-status-page)
- [Build the images](#build-the-images) · [First deployment](#first-deployment) · [The first hour](#the-first-hour)
- [Stop selling at once](#stop-selling-at-once) · [Stop everything](#stop-everything) · [Start again](#start-again)
- [Update](#update) · [Back to the previous image](#back-to-the-previous-image) · [Replace a secret](#replace-a-secret)
- [A full disk](#a-full-disk) · [Dumps](#dumps) · [Restore a dump](#restore-a-dump) · [The public entrance](#the-public-entrance)

## What runs

| Object | What it is |
|---|---|
| Deployment `api` | The customer API on port 8080, the operator listener on the pod's loopback, the status page on 9090 |
| Deployment `engine` | Buys, meters and deletes. One, never two: its pod is gone before the next one starts (`Recreate`), and a lock in the database refuses a second one that starts anyway |
| StatefulSet `database` | One pod with two containers: `primary` and `standby`, each with a volume of its own |
| CronJob `dump` | A checked dump to the volume `dumps`, at 03:00, 07:00, 11:00, 15:00, 19:00 and 23:00 UTC |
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
| `engine-credentials` | `database-url` | Address with the role `app` | generated | engine; `recovery` gets this file alone |
| | `hetzner` | The API token of the one [project](hetzner.md#the-project-and-its-token) | whoever holds the provider account | engine |
| `migrate-credentials` | `database-url` | Address with the role `migrator` | generated | `migrate` |

With the entrance on, cert-manager makes one more, `api-tls`, for Traefik.

## Who reaches what

| From | To |
|---|---|
| Traefik's pods | API, port 8080 |
| The node itself | the status page, port 9090 |
| API | database, engine's status port, the Lightning node |
| Engine | database, port 443 of public addresses (the provider and the price venues) |
| `migrate`, `recovery`, dump | database |
| Database | nothing |

Everything else is refused by the policy `nothing-else`. The name server of the cluster answers all but the database.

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
| `last_good_dump` | The last dump that passed its checks. Later than 4 hours and 30 minutes is `dump_late`; a dump that failed is `dump_failed` |
| `unreadable` | The parts that could not be read: `database`, `engine`, `last_engine_round`, `last_good_dump` |

**The package has no reader for this page.** Something on the node must read it at least every five minutes, and tell a person when one of these is true: no answer within ten seconds, which
means that the API is down; a status other than 200; `healthy` is not `true`. It names the entries of `alarms` and `unreadable`, and repeats them until they are gone.

The page names no customer, address, invoice, balance or token. The alarm lines have the
details, and the [runbook](runbook.md#alarms) has the first action for each kind. The node keeps only the last 50 MB of each container's lines, and none of a deleted pod, so save them early:

```sh
kubectl -n provisiond logs deployment/api | grep '"event":"alarm"' || true
kubectl -n provisiond logs deployment/engine | grep '"event":"alarm"' || true
```

One command raises a test alarm for a number of seconds, and it clears by itself. Use it to see that a person gets it:

```sh
kubectl -n provisiond exec deployment/api -- /bin/api --test-alarm 60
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
The project at the provider is [marked](hetzner.md#the-project-and-its-token). The commands run on the node, as an administrator of the cluster, with `kubectl`, `jq`, `openssl` and `curl`.
The node's clock is kept by a time server: with a clock that is late,
the engine refuses the prices of the venues as prices from the future, and nothing is sold.

**Encryption at rest is a condition.** The disk under the database volumes (STO-15) and the cluster's store of Secrets must be encrypted. If one is not, the operator accepts that risk in writing before the first deployment, and for the internal test only:
whoever gets the disk then has the customers' data, the provider's token and the macaroon. `lsblk -s -o NAME,TYPE "$(df --output=source /var/lib/rancher | tail -1)"` shows a line of the type `crypt` for a disk that is
encrypted. Nothing in the package checks this.

1. Name the two folders, and see that nothing was forgotten in the overlay.

   ```sh
   export OVERLAY=~/provisiond-cluster/overlay SECRETS=~/provisiond-secrets
   kubectl kustomize "$OVERLAY" > /tmp/provisiond.yaml
   if grep -n REPLACE /tmp/provisiond.yaml; then echo 'these values are missing' >&2; false; fi
   ```

2. Make the secrets. Put the macaroon in `api-credentials/rail-lnd` and the provider's token in `engine-credentials/hetzner` first, with an editor, not with a
   command that has the secret in it. The folder must not be in a backup that is not encrypted.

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

3. Make the namespace and the Secrets in the cluster.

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

   ```sh
   { printf "\\set descriptor '"; tr -d '\n' < ~/provisiond-cluster/account.json; printf "'\n"
     echo "INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) VALUES('hetzner',true,:'descriptor'::jsonb);"
   } | kubectl -n provisiond exec -i database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1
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

9. See that the network policies are enforced: a pod of another namespace must reach neither the API nor the database. This prints `refused` twice.

   ```sh
   IMAGE=$(kubectl -n provisiond get statefulset database -o jsonpath='{.spec.template.spec.containers[0].image}')
   API=$(kubectl -n provisiond get service api -o jsonpath='{.spec.clusterIP}')
   DATABASE=$(kubectl -n provisiond get service database -o jsonpath='{.spec.clusterIP}')
   kubectl -n default delete pod policy-check --ignore-not-found
   kubectl -n default run policy-check --image="$IMAGE" --restart=Never --command -- bash -c "
     for to in $API/8080 $DATABASE/5432; do
       if timeout 5 bash -c \"</dev/tcp/\$to\" 2>/dev/null; then echo OPEN; else echo refused; fi
     done"
   kubectl -n default wait --for=jsonpath='{.status.phase}'=Succeeded pod/policy-check --timeout=60s
   test "$(kubectl -n default logs policy-check | grep -c refused)" = 2
   kubectl -n default delete pod policy-check
   ```

10. Read [the status page](#the-status-page): `healthy` must be `true` within two minutes. Then go on with [the first hour](#the-first-hour).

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

## Stop everything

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
due. The rest is our loss. If the service stays down for more than a few hours, delete the servers in the provider's console: the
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

The service is down for one to two minutes. Machines run on, and the time is metered afterwards.

1. Keep the overlay that runs now. It is the way back.

   ```sh
   export OVERLAY=~/provisiond-cluster/overlay
   rm -rf ~/provisiond-cluster-previous
   cp -a ~/provisiond-cluster ~/provisiond-cluster-previous
   ```

2. Copy the new release's `deploy/kubernetes/base`, `ingress` and `dump-copy` over the ones in `~/provisiond-cluster`, and write the new digests into
   `overlay/kustomization.yaml`. Read the difference:

   ```sh
   kubectl diff -k "$OVERLAY" || test $? = 1
   ```

3. Make a dump. Without a good one, do not go on.

   ```sh
   kubectl -n provisiond delete job dump-now --ignore-not-found
   kubectl -n provisiond create job dump-now --from=cronjob/dump
   kubectl -n provisiond wait --for=condition=complete job/dump-now --timeout=300s
   ```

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
   IMAGE=$(kubectl kustomize "$PREVIOUS" | grep -o 'image: .*/provisiond@sha256:.*' | head -1 | cut -c8-)
   kubectl -n provisiond delete job schema-check --ignore-not-found
   kubectl -n provisiond create job schema-check --from=cronjob/recovery --dry-run=client -o json |
     kubectl patch --local -f - --type=json -o json -p "[
       {\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/args\",\"value\":[\"--check-schema\"]},
       {\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/image\",\"value\":\"$IMAGE\"}]" |
     kubectl create -f -
   kubectl -n provisiond wait --for=condition=complete job/schema-check --timeout=60s
   ```

2. **If that job fails, there is no way back to this image:** a migration ran, and there is no migration backwards. Read the reason with
   `kubectl -n provisiond logs job/schema-check`. Then either go on with a repaired new image, or [restore](#restore-a-dump) the dump of step 3 of the update with the previous image. The
   restore loses everything after that dump, so take it only when the new version damages money or machines.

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
secret() { kubectl -n provisiond create secret generic "$1" --from-file="$SECRETS/$1/" --dry-run=client -o yaml | kubectl replace -f -; }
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
   kubectl -n provisiond delete job prune-now --ignore-not-found
   kubectl -n provisiond create job prune-now --from=cronjob/dump --dry-run=client -o json |
     kubectl patch --local -f - --type=json -o json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/command","value":["/bin/provisiond-db","prune","6"]}]' |
     kubectl create -f -
   kubectl -n provisiond wait --for=condition=complete job/prune-now --timeout=60s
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

Each dump is written under another name, read back with `pg_restore --list`, looked through for the ledger, compared with a smallest size, and only then renamed. A dump that fails any of these ends the job
with an error, writes an alarm line and raises `dump_failed`; the good ones before it stay. The newest 42 are kept, a week. The one of 03:00 is finished or has failed
by 03:14, in time for the copy of the volumes at 03:30 UTC that takes them off the host. The dumps are not encrypted: they hold every customer's data and
the hashes of their credentials. The macaroon, the provider's token and the passwords are not in them.

**What can be lost:**

- **The database alone:** everything after the last good dump, up to four hours.
- **The disks:** everything after the last nightly copy, up to a day.

Both are accepted for the internal test only. The component `dump-copy` of the overlay copies each dump to a second volume, for example one on another machine, and makes the second case like the first. It is off.

The nightly copy of the two database volumes themselves is no backup: the files change while they are copied. Restore from a dump.

## Restore a dump

For a database that is lost or damaged. When only the standby is damaged, do not restore: see the end of this section.

1. Stop everything that writes, and the timer of the dumps.

   ```sh
   kubectl -n provisiond patch cronjob dump -p '{"spec":{"suspend":true}}'
   kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
   kubectl -n provisiond wait --for=delete pod -l 'app.kubernetes.io/component in (api,engine)' --timeout=60s
   kubectl -n provisiond scale statefulset/database --replicas=0
   kubectl -n provisiond wait --for=delete pod/database-0 --timeout=120s
   ```

2. Move the old files aside. They stay on the volumes for whoever has to look for a payment later. After a loss of the disks, put the copied volume `dumps` back first.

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

4. Restore the newest dump, or name another one. The last line shows how old the books are: write it down.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- ls -l /dumps/files
   DUMP=$(kubectl -n provisiond exec database-0 -c primary -- ls /dumps/files | grep 'dump$' | sort | tail -1)
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db restore "/dumps/files/$DUMP"
   kubectl -n provisiond exec database-0 -c primary -- provisiond-db app-on
   ```

5. Tell the service that its history was replaced ([recovery](recovery.md)). The identifier is made once and used again if this step has to be repeated. If `recovery report` shows that the restored books already had an open incident, put its
   identifier in the place of `none`.

   ```sh
   recovery() { # NAME ARGUMENTS…
     name=recovery-$1; shift
     kubectl -n provisiond delete job "$name" --ignore-not-found
     kubectl -n provisiond create job "$name" --from=cronjob/recovery --dry-run=client -o json |
       kubectl patch --local -f - --type=json -o json -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/args\",\"value\":$(printf '%s\n' "$@" | jq -Rnc '[inputs]')}]" |
       kubectl create -f -
     kubectl -n provisiond wait --for=condition=complete "job/$name" --timeout=60s
     kubectl -n provisiond logs "job/$name"
   }
   test -s ~/provisiond-cluster/incident || cat /proc/sys/kernel/random/uuid > ~/provisiond-cluster/incident
   recovery report report
   recovery establish establish "$(cat ~/provisiond-cluster/incident)" none
   ```

6. Stop selling before anything starts: the books do not know every machine.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- psql -Xq -v ON_ERROR_STOP=1 -c \
     "UPDATE provisiond.provider_accounts SET descriptor = descriptor || '{\"max_servers\": 0}' WHERE account = 'hetzner'"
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

8. Do what [the books do not know](#what-the-restored-books-do-not-know) asks for. Then sell again, as [Stop selling at once](#stop-selling-at-once) says.

9. At least one hour later, close the incident. Until then no machine is deleted for its credit, and `recovery_incident_open` is on the status page. A refusal names what is still missing; wait and repeat.

   ```sh
   recovery close close "$(cat ~/provisiond-cluster/incident)"
   mv ~/provisiond-cluster/incident ~/provisiond-cluster/incident-closed
   ```

### What the restored books do not know

Write to every customer first: each spending token is dead after a restore. The recovery credential makes a new one with `POST /v1/recovery/revoke`.

- **A server that was ordered after the dump.** The status page shows `unrecorded_provider_resource`, and the account sells nothing until it is gone. `SELECT resource_kind, resource_id, details FROM provisiond.cleanup_reports` names it.
  It is never attached to a customer by itself. Its name at the provider begins with the customer's own host name: ask the customers of the test whose it is. Tell that customer to save the data, agree on a time, and
  delete the server and its address in the provider's console, and the SSH key too if there is an alarm `unowned_provider_key`. We bear its cost.
- **A server that was deleted after the dump.** The books say that it runs. Two complete account passes find it gone, and its meter ends at the last proof. The hours between can be charged twice: credit them by hand.
- **A deposit that was made before the dump and paid after it.** The API finds the payment at the Lightning node in step 7 and credits it once.
- **A deposit that was made after the dump.** The books have no trace of it, and the service credits nothing without one. Take the node's settled invoices with the text `provisiond deposit` after the dump's time, on the node itself,
  and compare each payment hash with `SELECT payment_hash FROM provisiond.deposits`. What is left is money of somebody. A customer proves a payment with the invoice and its preimage. Pay it back over Lightning, or keep the
  amount in the incident's record. The folder `aside-…` may still hold the row.
- **Money that was charged after the dump** is charged again for the time that a machine ran, from the books' last mark. Nothing is charged twice in the restored books.

### Only the standby is damaged

The primary still has everything, and nothing commits. Stop the API and the engine, move the standby's files aside inside its volume, and restart the pod. It copies the primary again, and no incident is needed.

```sh
kubectl -n provisiond scale deployment/api deployment/engine --replicas=0
kubectl -n provisiond exec database-0 -c standby -- mv /data/standby/pgdata "/data/standby/aside-$(date -u +%Y%m%dT%H%M%SZ)"
kubectl -n provisiond delete pod database-0
kubectl -n provisiond rollout status statefulset/database --timeout=600s
kubectl -n provisiond scale deployment/api deployment/engine --replicas=1
kubectl -n provisiond rollout status deployment/engine --timeout=180s
kubectl -n provisiond rollout status deployment/api --timeout=180s
```

## The public entrance

The go-live step, and not before it. **It makes the host name public for good:** in the DNS, and in the public logs of certificates. Everything but HTTPS can be tested without it, through the Service `api`.

1. Check that Traefik keeps the caller's address. This must print `Local`; otherwise every caller has the same address and shares one limit.

   ```sh
   kubectl -n kube-system get service traefik -o jsonpath='{.spec.externalTrafficPolicy}{"\n"}'
   ```

2. In the overlay, set `host` and `issuer`, and take the comment sign from `- ../ingress`. Apply it.

   ```sh
   kubectl apply -k "$OVERLAY"
   kubectl -n provisiond get ingress api
   ```

3. Wait for the Secret `api-tls`, and read the API from outside: `curl -i https://YOUR.HOST/v1/offerings`. An answer from the API, also a refusal, shows that the way is open.

To close it again: put the comment sign back, and `kubectl -n provisiond delete ingress api`.
