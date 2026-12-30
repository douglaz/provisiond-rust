# Replace the provider's token

For the [cluster package](kubernetes.md), in a few minutes. Begin with [the shell of every procedure](kubernetes.md#the-shell-of-every-procedure), so that no other cluster gets the token. Use it when the token may be known to somebody else, when the status page shows `provider_credential_refused`, or as a routine.

## Replace the token

1. **If somebody else may have the token, delete it in the provider's console now,** before anything else. Otherwise the old one stays until step 5.

2. Make a new token in the same project, with **Read & Write**. Write it to `$SECRETS/engine-credentials/hetzner` with an editor, not with a command that has the token in it.

3. Give it to the cluster, and restart the engine. It reads the token once, at its start.

   ```sh
   export SECRETS=~/provisiond-secrets
   (
   set -euo pipefail
   kubectl -n provisiond create secret generic engine-credentials --from-file="$SECRETS/engine-credentials/" --dry-run=client -o yaml | kubectl replace -f -
   )
   kubectl -n provisiond rollout restart deployment/engine
   kubectl -n provisiond rollout status deployment/engine --timeout=180s
   ```

4. Tell the service that the account is healthy again. After one refusal the engine asks the provider nothing more, also after a restart, until this is recorded. Do it after step 3, never before. It needs the operator listener in a second
   terminal: `kubectl -n provisiond port-forward deployment/api 8081:8081`.

   ```sh
   (
   set -euo pipefail
   printf 'Authorization: Bearer %s' "$(cat "$SECRETS/api-credentials/operator-tokens_OPERATOR_TOKEN")" |
     curl -sS --fail-with-body -X POST -H @- -H 'Content-Type: application/json' -H "Idempotency-Key: token-$(date -u +%Y%m%dT%H%M%SZ)" \
       -d "{\"status\":\"healthy\",\"observed_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"operator_ref\":\"token\"}" \
       http://127.0.0.1:8081/v1/provider-accounts/hetzner/actions/record-status
   )
   ```

5. Delete the old token in the console, if step 1 did not.

6. Read [the status page](kubernetes.md#the-status-page): `provider_credential_refused` is gone within a minute. If it comes back, the new token is wrong.
   If it shows `cancellation_unfinished`, a deletion failed meanwhile: [retry it](runbook.md#keep-or-retry-a-delete-episode).

7. After a leak, look at the project in the console, and at the page for `unrecorded_provider_resource`. Before you delete a server, look up its number, with or without a label: whoever had the token can have removed the label.

   ```sh
   kubectl -n provisiond exec database-0 -c primary -- psql -XAtq -v ON_ERROR_STOP=1 -c \
     "SELECT id, tenant_id, state FROM provisiond.machines WHERE external_id = 'NUMBER'"
   ```

   If this prints a line, it is a customer's machine: leave it. If it prints nothing, there is no label `provisiond_operation`, and the books were never restored, the service did not make it: delete it. After a restore,
   ask [the old books](kubernetes.md#the-last-hour-is-missing) first. A key without the label is not the service's either: delete it, but never the one that `project_marker` names. Without that one the account sells nothing.
   A server with the label can be a customer's, for example from the hours that a restore lost. Do not delete it: [find out whose it is](kubernetes.md#the-last-hour-is-missing). A server that the service made and that is gone is found by the engine,
   which ends its meter; tell its customer.

## What happens meanwhile

From the first refusal until step 4 the engine sends nothing to the provider:

- **A new order** is refused with `409`, `provider account unavailable`. The customer can repeat it later, and nothing is charged.
- **An order that the provider already has** waits. After step 4 the engine finds its server and hands it over. It does not order a second one.
- **An order that has not reached the provider** is not sent with the old token. It fails or waits, and is charged only if a machine comes of it.
- **A deletion that a customer asks for** ends as `failed`, and the machine runs on, at the customer's cost. **Tell the customers** to ask again after step 4.
- **A machine whose paid time is over** is not switched off for its [grace](runbook.md#machines-in-a-runway-grace), and runs on at our cost. The status page shows `runway_grace_not_off`. After step 4 the engine switches it off by itself. One that is
  already off, and that its customer renews meanwhile, is not switched on: `runway_revival_failed`. After step 4 the customer has the machine or the money back, and can renew again.
- **A deletion that the engine starts by itself,** because the paid time and its grace are over or a limit is reached, fails too, and is not repeated by itself. The machine then runs on at our cost. The status page shows `cancellation_unfinished`:
  [retry each one](runbook.md#keep-or-retry-a-delete-episode) after step 4.
- **Machines that run** are not touched. Their time is metered as usual.

If the old token still works, steps 2 and 3 only restart the engine, and none of this happens.

## One project for these machines alone

A token reaches everything in its project, and nothing outside it. Give the service [a project of its own](hetzner.md#the-project-and-its-token), with no other server, volume, network or token in it. A token that leaks then costs at most these machines, and everything in
the project that the service did not make is a sign of trouble. Set the provider's own limit on the number of servers as low as the test allows: the service's caps do not bind somebody who has the token.
