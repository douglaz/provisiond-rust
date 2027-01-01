# A real network and a real provider, in regtest

This page has two walks. The first takes one deposit by hand, from an empty ledger to a balance, through real
Lightning and Bitcoin nodes. The second goes on [to a whole purchase](#a-whole-purchase): a machine bought from the
real LNVPS software, used over SSH and deleted. For client work, use the
[Hetzner stand-in lab](#hetzner-cloud-machines-that-do-not-exist). Both labs use a private regtest
network with coins that have no value. The [shared Lightning profile](lightning.md) also supports
test-network deployments.

# A deposit

You need the development shell (`nix develop`) in three terminals, all in the repository's folder, and
about 1 GB of free disk space. Everything listens on loopback, on ports 25480 to 25492.

## 1. Start the network

In the first terminal:

```sh
python3 tools/regtest/network.py --dir run/network start
```

It prints `ready` within about a minute and keeps running. It has a `bitcoind`, the operator's LND, a
customer's LND and one node between them, with channels that carry payments both ways.

## 2. Start the service

In the second terminal:

```sh
cargo build --locked --bins
python3 tools/regtest/service.py --network run/network --dir run/service
```

It prints `ready` and the API's address. It made its own PostgreSQL pair and an empty ledger, and its engine
has compared what is owed with what the nodes hold: no deposit is made without such a check of the last minute.
It has no provider, so it sells no machine.

## 3. Enrol, deposit and pay

In the third terminal, enrol a customer:

```sh
api=http://127.0.0.1:25490
post() { curl -sS -X POST "$api$1" -H 'Content-Type: application/json' -d "$2" "${@:3}"; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
admission=$(post /v1/enrol/token '{}' | field admission_token)
token=$(post /v1/enrol "{\"admission_token\": \"$admission\"}" | field spending_token)
```

Ask for a deposit of 50,000 satoshis:

```sh
post /v1/deposits '{"amount_sats": 50000}' -H "Authorization: Bearer $token" -H 'Idempotency-Key: first-deposit' > run/deposit.json
python3 -m json.tool run/deposit.json
```

The reply has a Lightning invoice (`lnbcrt…`) and an address (`bcrt1p…`) for the same deposit. Pay the
invoice from the customer's node, and read the balance:

```sh
invoice=$(field lightning < run/deposit.json | grep -o 'lnbcrt[a-z0-9]*')
python3 tools/regtest/network.py --dir run/network pay-invoice "$invoice"
sleep 1
curl -sS "$api/v1/balance" -H "Authorization: Bearer $token"
```

The balance is 50,000. Now pay the address as well, with another amount. Nothing is credited until the
payment is in a block and one more block follows it:

```sh
address=$(field onchain < run/deposit.json | grep -o 'bcrt1p[a-z0-9]*')
python3 tools/regtest/network.py --dir run/network pay-address "$address" 30000
python3 tools/regtest/network.py --dir run/network mine 2
sleep 3
curl -sS "$api/v1/balance" -H "Authorization: Bearer $token"
```

The balance is 80,000: both payments count, each for what arrived.

## 4. Compare with the nodes

```sh
python3 tools/regtest/network.py --dir run/network status
```

The operator can now send 5,050,000 sats, which is 50,000 more than at the start, and the deposit
addresses hold 0.00030000 BTC.

## 5. Stop

Press Ctrl-C in the second terminal, then in the first. Each removes its own folder. Always start both
anew: old payments do not belong to the deposits of a new ledger.

## What the service is given

`run/network/service/` holds everything the service knows about the nodes:

| File | What it is |
|---|---|
| `rail-nodes.json` | The nodes' addresses, LND's certificate, the wallet's name and the public descriptor of the deposit addresses |
| `credentials/rail-lnd` | An LND credential that creates, reads and cancels invoices and reads the two balances. It cannot pay, send, sign, or change a channel, a peer or the node |
| `credentials/rail-bitcoind` | A login for five calls that only read. The wallet holds no private key |

The key that could spend the deposits stays in `run/network/cold/`. The service is never told of it.

The automatic cases for the same path are in [local tests](testing.md#deposits-on-real-nodes).

# A whole purchase

One command starts everything: the nodes, with one for the provider; the provider, which is the real LNVPS
software in a virtual machine that also runs the machines it sells; the service with its engine; and the payer's
folder ([D-136](decisions.md#d-136-a-whole-purchase-from-the-real-provider-software-in-regtest)).

You need Linux with KVM and nested virtualization, 8 GB of free memory, 15 GB of free disk space, and the
development shell in two terminals, both in the repository's folder. Everything listens on loopback, on ports
25480 to 25493.

## 1. Start

In the first terminal:

```sh
python3 tools/regtest/lab.py --dir run/lab
```

The first time it builds the virtual machine from pinned public sources: it downloads about 2 GB, and compiles
LNVPS for some minutes. Later starts need no network. It prints `ready` and the addresses within a minute or two,
and keeps running.

## 2. Enrol and deposit

In the second terminal, define the same helpers as above, and a new customer with 50,000 satoshis:

```sh
api=http://127.0.0.1:25490
post() { curl -sS -X POST "$api$1" -H 'Content-Type: application/json' -d "$2" "${@:3}"; }
get() { curl -sS "$api$1" -H "Authorization: Bearer $token" | python3 -m json.tool; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
admission=$(post /v1/enrol/token '{}' | field admission_token)
token=$(post /v1/enrol "{\"admission_token\": \"$admission\"}" | field spending_token)
invoice=$(post /v1/deposits '{"amount_sats": 50000}' -H "Authorization: Bearer $token" \
  -H 'Idempotency-Key: first-deposit' | grep -o 'lnbcrt[a-z0-9]*')
python3 tools/regtest/network.py --dir run/lab/network pay-invoice "$invoice"
sleep 1
get /v1/balance
```

## 3. Order a machine

The provider sells one offer: a small machine for 10,000 sats a month.

```sh
get /v1/providers/lnvps/offers
ssh-keygen -q -t ed25519 -N '' -C customer -f run/lab/key
order=$(post /v1/machines "{\"provider_account\": \"lnvps\", \"offer\": \"1\", \"region\": \"1\",
  \"hostname\": \"first\", \"image\": null, \"user_data\": null, \"labels\": {}, \"provider_options\": {},
  \"ssh_public_keys\": [\"$(cat run/lab/key.pub)\"], \"runway_seconds\": 3600, \"max_commitment_sats\": 15000,
  \"acknowledge_purchase\": true}" -H "Authorization: Bearer $token" -H 'Idempotency-Key: first-machine' | field id)
sleep 3
get /v1/operations/$order
get /v1/balance
```

The operation is `running` and part of the balance is set aside. The service has ordered the machine and
recorded the provider's invoice. It cannot pay it.

## 4. Pay the provider, as the operator

```sh
python3 tools/regtest/payer.py --dir run/lab/payer
```

It reads the invoice at the operator's node, checks it, and shows the operation with what the node read: the amount,
the node that is paid, the expiry and the payment hash. Type the first 8 characters of the hash to approve that exact
invoice. If the service has withdrawn or changed it meanwhile, nothing is paid; otherwise it is paid once. The payer's
record is `run/lab/payer/payments.jsonl`. The invoice is good for ten minutes. If you leave it unpaid, the operation
becomes `needs_reconciliation`, and the customer has their money back once an operator resolves it as `absent`
([runbook](runbook.md)), or after 15 minutes without one.

To see that a second approval pays nothing, name the same operation and hash again:

```sh
hash=$(grep -o '"payment_hash": "[0-9a-f]*' run/lab/payer/payments.jsonl | head -1 | cut -d'"' -f4)
python3 tools/regtest/payer.py --dir run/lab/payer --approve "$order" "$hash"
```

## 5. Use the machine

It is delivered about 15 seconds after the payment, and answers SSH about half a minute later:

```sh
sleep 45
get /v1/operations/$order
get /v1/machines
machine=$(get /v1/machines | field machines | grep -o "'id': '[0-9a-f-]*" | cut -d"'" -f4)
address=$(get /v1/machines | grep -o '10\.77\.0\.[0-9]*' | head -1)
ssh -n -F run/lab/provider/ssh_config -i run/lab/key debian@"$address" 'id; uname -a'
get /v1/balance
```

The balance is 40,000. The machine's state is `cancellation_scheduled` because nothing renews it: it ends with the
month that was paid. It has no way out to the internet, and neither has the provider.

## 6. Delete it

```sh
deletion=$(post "/v1/machines/$machine/actions/delete" '{"acknowledge_destruction": true}' \
  -H "Authorization: Bearer $token" -H 'Idempotency-Key: first-delete' | field id)
sleep 5
get /v1/operations/$deletion
get /v1/machines/$machine
```

The operation is `succeeded` and the machine `deleted`: the provider was asked again until it said that the
machine is gone.

## 7. Compare the four records

```sh
get /v1/balance
python3 tools/regtest/network.py --dir run/lab/network status
ssh -n -F run/lab/provider/ssh_config provider 'virsh -c qemu:///system list --all
  mariadb lnvps -e "SELECT id, deleted+0 FROM vm; SELECT hex(id), amount, payment_type, is_paid+0 FROM subscription_payment;
  SELECT currency, balance FROM account_credit"'
printf 'Authorization: Bearer %s\n' "$(cat run/lab/service/operator-token)" |
  curl -sS -H @- http://127.0.0.1:25493/v1/provider-accounts/lnvps/billing | python3 -m json.tool
```

The operator's token goes to `curl` through standard input, because other users of the machine can read a program's
arguments.

- **The ledger:** the customer has 40,000 sats.
- **The operator's node:** it gained the 50,000 that were deposited, less 10,000 for the provider and the routing fee
  that the payer named (about 1 sat).
- **The provider's database:** the machine is deleted, one purchase is paid, and a `Refund` row of type 3 records the
  unused time as the provider's own credit. That credit belongs neither to the customer nor to the operator's
  income, and nothing here spends it.
- **The hypervisor:** no machine is left.

The billing read shows that the service has seen the node's real balance (`held_sats`) and needs 40,000 of it
(`required_sats`).

## 8. Stop

Press Ctrl-C in the first terminal. It stops everything and removes `run/lab`. The built virtual machine stays, linked
from `run/provider-vm`; remove that link and run `nix-collect-garbage` to free its space. After a change below
`tools/regtest/lnvps/`, build it again with `python3 tools/regtest/provider.py build`.

The automatic cases for the same purchase are in [local tests](testing.md#a-purchase-from-the-real-provider-software).


## Lightning-only lab

Add `--lightning-only` to `lab.py` to run the same purchase lab with an invitation-only customer API
and gRPC to the operator's LND. The operator's REST port stays closed. Use the printed operator
listener to [create an invitation](invitations.md). The [client API notes](client-funding.md)
give the same request fields and view shape used by the shared rail.

For a deposit-only lab, pass `--lightning-only` to both `network.py … start` and `service.py`.
For the Farseed purchase flow, use the combined Hetzner stand-in command below.

# Hetzner Cloud machines that do not exist

For work on a client: the same customer API and the same regtest Lightning, with a stand-in for the Hetzner Cloud API in place of a provider
([D-151](decisions.md#d-151-a-driver-for-hetzner-cloud)). It needs no KVM and downloads nothing:

```sh
python3 tools/regtest/lab.py --dir run/lab --provider hetzner --lightning-only
```

Wait for `ready`. The customer API is `http://localhost:25490`, and the lab runs until Ctrl-C.
[Create an invitation](invitations.md) at the printed operator listener and set the shell variable
`invitation` to its code. Save the enrolment reply in a private file. The reply holds both customer
credentials. Pay the deposit and check the balance before ordering a machine.

```sh
api=http://localhost:25490
post() (
  path=$1
  body=$2
  shift 2
  curl -fsS -X POST "$api$path" -H 'Content-Type: application/json' -d "$body" "$@"
)
get() { curl -fsS "$api$1" -H "Authorization: Bearer $token" | python3 -m json.tool; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

umask 077
admission=$(post /v1/enrol/token '{}' | field admission_token)
post /v1/enrol "$(printf '{"admission_token":"%s","invitation_code":"%s"}' "$admission" "$invitation")" > run/lab/customer.json
token=$(field spending_token < run/lab/customer.json)
invoice=$(post /v1/deposits '{"amount_sats":50000}' -H "Authorization: Bearer $token" \
  -H 'Idempotency-Key: first-deposit' | field lightning | grep -o 'lnbcrt[a-z0-9]*')
python3 tools/regtest/network.py --dir run/lab/network pay-invoice "$invoice"
get /v1/balance
```

After the balance is credited, order a machine.

```sh
get /v1/providers/hetzner/offers
ssh-keygen -q -t ed25519 -N '' -C customer -f run/lab/key
order=$(post /v1/machines "{\"provider_account\": \"hetzner\", \"offer\": \"small\", \"region\": \"hel1\",
  \"hostname\": \"first\", \"image\": null, \"user_data\": \"#cloud-config\", \"labels\": {}, \"provider_options\": {},
  \"ssh_public_keys\": [\"$(cat run/lab/key.pub)\"], \"runway_seconds\": 86400, \"max_commitment_sats\": 5000,
  \"acknowledge_purchase\": true}" -H "Authorization: Bearer $token" -H 'Idempotency-Key: first-machine' | field id)
sleep 8
get /v1/operations/$order
get /v1/machines
```

The machine is `running` about five seconds after the order, with addresses from the ranges for documentation. Nothing listens there. The project is billed in
dollars. Their price comes from stand-ins for three exchanges, at about 45,000 euros a bitcoin and 1.06 dollars a euro. The lab builds the service with its test hooks, because an ordinary build asks only the real
provider and the real exchanges. Usage is charged each second, and no invoice of the provider has to be paid.

The stand-in shows what it holds, and does what a real project does by chance. `traffic` moves a server's counter: at half of its 20 TB, which the provider counts in units of 2^40 bytes, the service deletes the machine.
`stock` empties a server type, `refuse_token` refuses the service's token, `status` switches a server on or off as
somebody in the console would, `ignores_shutdown` makes one ignore a shutdown, and `faults` loses or delays one reply:

```sh
curl -sS http://localhost:25489/inspect | python3 -m json.tool
control() { curl -sS -o /dev/null http://localhost:25489/control -d "$1"; }
control '{"stock": {"cpx22": false}}'
control '{"faults": [{"method": "POST", "path": "/v1/servers", "kind": "lose"}]}'
server=$(curl -sS http://localhost:25489/inspect | python3 -c 'import json, sys; print(json.load(sys.stdin)["servers"][0]["id"])')
control "{\"traffic\": {\"$server\": 10995116277760}}"
sleep 15
get /v1/machines
```

The last read shows the machine `deleted`, with `end_reason` `traffic_limit`. All controls are described at `Cloud.control` in
[`hetzner.py`](../tools/regtest/hetzner.py). After `refuse_token` only a new start sells again.

## Dedicated servers in the Robot stand-in

Use the same lab command with Robot selected. Choose fifteen free ports starting at the given
base. The lab uses OpenSSH and PostgreSQL from the development shell.

```sh
python3 tools/regtest/lab.py --dir run/robot --port 25500 --provider robot --lightning-only
```

Use the service and operator addresses printed by the lab. Create an invitation, enrol and fund
a tenant as above, with `run/robot` in place of `run/lab`: the operator's token is in
`run/robot/service/operator-token`, and `network.py --dir run/robot/network` pays. The dedicated offers appear at
`/v1/providers/robot/offers?include_kinds=bare_metal`. Send the offer's `id`, its region,
`provider_account: "robot"`, your hostname and public SSH key, and a `ready_by` UTC timestamp
at least one hour ahead, with some minutes to spare: the service checks the hour again just before
it orders. Select `image: "ubuntu-24.04"` or leave it null. Poll the operation
until it succeeds, then read the machine for its main IPv4.

The fixture's SSH port is the base plus eight. The account name for SSH is the local user who
started the lab. Under `run/robot/provider/servers/`, find the server whose `sshd-*.conf`
has the machine's IPv4 as its `ListenAddress`. Use the `host-*.pub` matching the highest
configuration number. Put that public key and the address and port in a private known-hosts
file, then connect using the private half of the customer key you submitted.
The forced command accepts `true` as a login check. The fixture stores the seed on its simulated
disk and executes no first-boot payload on the lab host. Cancel the machine using the same
delete route as for a cloud machine and poll the deletion until it succeeds.
