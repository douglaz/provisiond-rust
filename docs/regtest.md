# Deposits on a real network, in regtest

This page takes one deposit by hand, from an empty ledger to a balance, through real Lightning and
Bitcoin nodes. The network is regtest: it is private to your machine and its coins have no value. The
service accepts no other network ([D-135](decisions.md#d-135-deposits-through-real-nodes-in-regtest)).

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

It prints `ready` and the API's address. It made its own PostgreSQL pair and an empty ledger. It starts
no engine, so it sells no machine.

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
