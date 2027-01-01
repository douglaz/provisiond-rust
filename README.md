# provisiond-rust

A control plane that sells and runs VPS across several providers; dedicated servers are in work. Tenants
pay first, order a machine and delete it when they are done. Operators keep one ledger, one operation
history and one place to stop spending. This is the Rust implementation of the
[provisiond](https://github.com/douglaz/provisiond) specification.

> **Status: working prototype, not a conforming service.** Everything below runs on loopback, against simulated
> providers and payments, or against the real LNVPS software and real Lightning and Bitcoin nodes in regtest.
> Do not expose it publicly, connect real provider accounts or give it real funds. The [launch gate](docs/launch-gate.md) lists what is still open.

## What it gives you

**For tenants**

- **Paid provisioning from start to finish.** Enrol, fund a balance through a deposit, order a machine
  and delete it over HTTP. Deposits credit the amount that actually settled.
- **Safe retries.** After a lost reply, repeat the same create or delete with the same idempotency
  key and you get the original operation back, not a second machine. A settled operation stays
  replayable for its [retention horizon](docs/local-prototype.md#operation-replay-and-retention);
  after that, the same request returns `410 gone` and still buys nothing.

**For operators**

- **Acknowledged work survives losing the primary.** State changes are acknowledged only once the
  designated synchronous PostgreSQL standby has them. If the standby is down, changes wait instead of
  being confirmed on a single copy.
- **Restarts that clean up after themselves.** After a crash the engine reads each provider account in
  full before it orders anything there, then settles interrupted work by searching for what already
  exists. It never repeats a purchase to find out. An interrupted order on a pay-first provider still
  needs an operator.
- **Control over spending and uncertainty.** Cap each provider invoice, day and month on pilot
  accounts, stop new orders, resolve unclear outcomes, and get an alarm when provider records disagree
  with the ledger.

**For contributors**

- **Checks you can rerun.** One command checks formatting, lints and tests without starting a database.
  A second suite runs the real binaries against PostgreSQL 18, with crashes, lost replies, standby
  promotion and deliberate defects that the tests must catch.

[Scope](docs/scope.md) states the exact limits of each claim, and the
[conformance map](docs/conformance-map.md) links requirements to code, tests and recorded evidence.

## Quick start

You need Git and [Nix](https://nixos.org/download/) with flakes enabled. The development shell
supplies Rust, Lean, Python, PostgreSQL and the two regtest nodes.

```sh
git clone https://github.com/douglaz/provisiond-rust.git
cd provisiond-rust
nix develop
```

Inside that shell, run the repository gate and build the binaries:

```sh
bash tools/check.sh
cargo build --locked --bins
```

The gate is the same script CI runs on every pull request. It ends with
`check.sh: all checks passed`.

To watch an order go through (enrol, fund, order, delete, clean up) against real PostgreSQL, set up
the private directories and capped unit in [local tests](docs/testing.md#before-you-start), then run
the [blocking tier](docs/testing.md#blocking-tier). Its smoke journey also needs two things from the
host: `ss` (from iproute2) on `PATH`, which the development shell does not supply, and at least
60 GiB free on `/`.

### Entry points

| Binary | What it does |
|---|---|
| `migrate` | Applies the database schema while every component is stopped |
| `engine` | Places orders, settles results, cleans up and reconciles provider accounts |
| `api` | Serves the customer listener and the optional, separate operator listener |
| `recovery` | Records and closes a recovery incident after a promotion or restore |

`api`, `engine` and `recovery` accept `--check-schema`, which exits 0 only when the database matches
the build. [Local prototype](docs/local-prototype.md#startup-and-settings) lists the settings each one
needs.

### Test commands

| Command | Use it for |
|---|---|
| `bash tools/check.sh` | Every change; needs no database |
| `bash tools/warm.sh`, then `bash tools/blocking.sh` | A quick order journey on real PostgreSQL |
| `bash tools/iteration.sh --jobs 3` | Recovery, defect controls and the multi-provider journey while you iterate |
| `bash tools/postgres.sh` | The full suite, before each pull request |

All but the first need the setup in [local tests](docs/testing.md). Run the last two with the harness
root on [memory-backed storage](docs/testing.md#where-the-harness-root-lives).

## Documentation

**Run it**

- [Regtest](docs/regtest.md): pay a deposit by hand on a private Lightning network, then buy a machine from the real
  LNVPS software, log in to it and delete it; or develop a client against stand-in Hetzner Cloud machines
- [Local prototype](docs/local-prototype.md): settings, database bootstrap, the customer and operator
  APIs, retention and reconciliation behaviour
- [Hetzner Cloud](docs/hetzner.md): sell its servers from one project, with hard limits on what they cost.
  The limits leave out traffic over the allowance and later price rises
- [Hetzner Robot](docs/robot.md): dedicated auction orders, account limits and cancellation
- [Kubernetes](docs/kubernetes.md): run it on a small cluster, step by step, for an internal test
- [Release](docs/release.md): install or upgrade offline, step by step
- [Operator runbook](docs/runbook.md): stop orders, resolve operations, record billing, answer alarms
- [Abuse notices](docs/abuse.md): from an address to a customer, and every machine of that customer deleted
- [Recovery](docs/recovery.md): promotion, restore and connection-exhaustion procedures

**Test it**

- [Local tests](docs/testing.md): harness setup, drills, journeys, the full suite and focused cases

**Judge its readiness**

- [Scope](docs/scope.md): what is implemented, simulator-only, unsupported or not attempted
- [Launch gate](docs/launch-gate.md) and [open items](docs/open-items.md): what must be settled before
  the service goes past its internal pilot
- [Customer terms](docs/customer-terms.md): what the terms must say about charges and a machine's end
- [Outage exposure](docs/exposure.md): what a control-plane outage could cost
- [Rate feed](docs/rate-feed-proposal.md): where the BTC/EUR rate comes from, and what is open before go-live

**Understand or change it**

- [Conformance map](docs/conformance-map.md): requirement, code, test, evidence and status
- [Decisions](docs/decisions.md): choices the specification leaves open, and why
- [`spec-lock.json`](spec-lock.json): the pinned specification commit, which owns every behavioural rule
- [`AGENTS.md`](AGENTS.md): working rules for changes to this repository
