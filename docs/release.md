# Offline local release

STO-12/13, STO-7, STO-55, CNF-57 and ADR-0048 own this procedure. Use the release's
`deploy/systemd/provisiond-engine@.service` and `provisiond-api@.service` with systemd 260,
one engine and one API, one primary and its designated synchronous standby. The [recorded W8 local journey](../evidence/w8/live.json) exercised schema 5. Completed canonical validation failed in W5 fixture startup; the separate unchanged-source W5
follow-up passed. [Validation](../evidence/w8/validation.json) retains both results. Never advance after a failed command or an uncertain migration.

Before this procedure, or any start of a component, uses a database that a build from before D-87 (commit `79df133` or earlier, or any build D-92 counts as before D-87) has ever written, read the condition in [D-92](decisions.md#d-92-no-stored-row-needs-the-pre-d-87-correlation-id-redaction-while-no-kept-database-predates-d-87): that data is owed the redaction D-92 describes before any build serves it.

1. **Prepare the inventory and private configuration.** In a shell with `psql`, `pg_ctl` and
   the release binaries available, assign these absolute paths and the exact owned unit names:

   ```sh
   export ENGINE_UNIT=provisiond-engine@local.service
   export API_UNIT=provisiond-api@local.service
   export ENGINE_EVENTS="$HOME/.local/state/provisiond/local-engine-events.jsonl"
   export API_EVENTS="$HOME/.local/state/provisiond/local-api-events.jsonl"
   export APP_ROLE=app
   # Local default; preserve an explicitly configured deployment inventory.
   export PROVISIOND_APPLICATION_ROLES="${PROVISIOND_APPLICATION_ROLES-$APP_ROLE}"
   # For multiple logins, for example: export PROVISIOND_APPLICATION_ROLES=app,worker
   # Set NEW_RELEASE to the installed release directory containing bin/.
   # Set APP_ENV and MIGRATOR_ENV to private shell-compatible KEY=value files.
   # Set OPERATOR_SERVICE to the libpq service name of the bootstrap administrator connection,
   # and STANDBY_OPERATOR_SERVICE to the standby administrator connection's service name.
   # Set PRIMARY_DATA, STANDBY_DATA, PRIMARY_LOG, STANDBY_LOG to owned paths.
   # One chain: pasted into a shell, it ends in failure if any part of it fails.
   install -d -m 0700 "$HOME/.local/state/provisiond" &&
   : "${NEW_RELEASE:?}" "${APP_ENV:?}" "${MIGRATOR_ENV:?}" &&
   : "${OPERATOR_SERVICE:?}" "${PRIMARY_DATA:?}" "${STANDBY_DATA:?}" &&
   : "${PRIMARY_LOG:?}" "${STANDBY_LOG:?}" &&
   # Preserve the exact original postmaster options from the owned inventory.
   # Define empty strings only when every setting is already in postgresql.conf.
   : "${PRIMARY_SERVER_OPTIONS?}" "${STANDBY_SERVER_OPTIONS?}" &&
   # Every later step uses the release's own path, never a link that can move to another release.
   # `$(...)` drops trailing newlines, so a resolved path that contains a newline is refused.
   {
     release=$(realpath -e -- "$NEW_RELEASE") &&
     [ -d "$release" ] && [ "$release" -ef "$NEW_RELEASE" ] &&
     [ "$(realpath -e -- "$release" | wc -l)" -eq 1 ] &&
     NEW_RELEASE=$release || {
       echo "NEW_RELEASE is not an existing directory with a one-line path: stop here" >&2
       false
     }
   }
   ```

   Define each service (host, port, dbname, user) in `~/.pg_service.conf` and keep its password
   in `~/.pgpass` with mode `0600`, or use peer authentication on the local socket. The service
   name carries no secret. Use only ASCII letters, digits, `-` and `_` in service names used by
   the release and recovery commands. If an existing name uses other characters, add a service
   entry with the same connection settings under a conforming name and use that name in the
   inventory. Keep the shell quotes around `"service=$OPERATOR_SERVICE"` and
   `"service=$STANDBY_OPERATOR_SERVICE"`. Never pass a password-bearing connection URL to `psql` as an
   argument: while it runs, its arguments are visible to every local user.

   OVR-18/19 and STO-55: high-volume events go to per-instance append files to avoid
   journald's per-user rate limit suppressing alarms and fatal/refusal diagnostics on stderr.
   The mode-0700 state directory must exist before either unit starts; for another instance,
   change both unit names and event filenames to match the templates' `%i` specifier.

   Template configuration files are `%h/.config/provisiond/local-engine.env` and
   `local-api.env`. In the engine's `PROVISIOND_LOCAL_PARAMETERS` JSON file, set
   `account_sweep_seconds` to a positive whole number of seconds (OVR-19,
   OPS-32, LDG-74). Use `1` for the existing local profile. The engine refuses
   startup before acquiring its lock if the value is missing or invalid.

   Add `operator_suspension_limit` to the same file before an upgrade to a release that suspends tenants. The API and the
   engine need it and it has no default: see [operator ceilings](runbook.md#operator-ceilings).

   Both shipped systemd units set `LEAN_ABORT_ON_PANIC=1`. Set it in `APP_ENV` for manual
   invocations, including the `--check-schema` runs in step 6 and in [recovery](recovery.md).
   The engine and API require it before they open PostgreSQL.

   **Keep the Nix runtime of every release you may run.** The release's binaries, `migrate` and
   `recovery` included, load `libleanshared.so` and their other shared libraries from the Nix store
   paths they were linked against. Installing `bin/` copies none of them, and a Nix garbage
   collection deletes any that no GC root holds; the binaries then fail to start. Before step 2, on
   each host, root the exact runtime of the new release:

   ```bash
   (
     set -euo pipefail
     if [ ! -d "$NEW_RELEASE" ] || [ "$(realpath -e -- "$NEW_RELEASE")" != "$NEW_RELEASE" ] ||
        [ "$(realpath -e -- "$NEW_RELEASE" | wc -l)" -ne 1 ]; then
       echo "NEW_RELEASE is not a resolved release path: run the first block again" >&2
       exit 1
     fi
     # Keyed by the whole path: no two releases may share a directory.
     key=$(printf '%s' "$NEW_RELEASE" | sha256sum)
     release_roots="$HOME/.local/state/provisiond/gcroots/${key%% *}"
     install -d -m 0700 "$release_roots"
     for binary in "$NEW_RELEASE"/bin/*; do
       libraries=$(ldd "$binary")
       case $libraries in
         *'not found'*) echo "$binary: copy its runtime closure to this host first" >&2; exit 1 ;;
       esac
       # Only the kernel's own linux-vdso, which has no file, may lie outside the Nix store.
       store='/nix/store/[^ ]+'
       allowed="linux-vdso\.so\.1|(([^/ ]+|$store) => )?$store"
       if outside=$(grep -vE "^[[:space:]]*($allowed) \(0x[0-9a-f]+\)\$" <<<"$libraries"); then
         printf '%s: not from the Nix store, so no root can keep it:\n%s\n' "$binary" "$outside" >&2
         exit 1
       fi
       paths=$(grep -o '/nix/store/[^/ ]*' <<<"$libraries" | sort -u)
       for path in $paths; do
         nix-store --realise "$path" --indirect --add-root "$release_roots/${path##*/}" >/dev/null
       done
       # Every store path this binary loads must have its own root, naming exactly that path.
       for path in $paths; do
         [ "$(readlink "$release_roots/${path##*/}")" = "$path" ] ||
           { echo "$binary: $path has no root" >&2; exit 1; }
       done
       echo "rooted: $binary"
     done
     echo "GC roots of $NEW_RELEASE: $release_roots"
   )
   ```

   Require exit 0, one `rooted:` line for every binary and the final `GC roots of` line. The block stops at the first failure:
   copy a missing path from the build host with `nix copy`, then run it again. A binary that loads a
   library or its loader from outside the Nix store is refused: rebuild it in the development shell.
   Each root keeps its path's whole closure, and each release has its own directory of roots. Record
   the final line with the release: the directory's name is a hash of the release's path, so it does
   not show which release it serves. Keep the roots of the active release and of every release kept
   for rollback, and remove a release's directory of roots only with that release.

   The units take the database address (`PROVISIOND_DATABASE_URL`, which can carry the password)
   only as a systemd credential, never from those files (SEC-3, pvr-w6nq). Put each component's
   address alone in `%h/.config/provisiond/local-engine-database-url` and
   `local-api-database-url`, mode 0600, written with an editor or a command that does not print
   it (under `umask 077`, never with shell tracing); one trailing newline is ignored. Each unit's
   `LoadCredential=database-url:...` copies its file into the unit's credentials directory, where
   the component reads it. A missing file fails the start with `status=243/CREDENTIALS`. A
   component that finds the address both in its environment and as the credential refuses to
   start and names the setting, never its value. `APP_ENV` and `MIGRATOR_ENV` below are sourced
   by the shell, not by systemd, and keep their addresses.

   Operator tokens are used only when the operator listener is on (`PROVISIOND_OPERATOR_LISTEN`);
   each entry of the `PROVISIOND_OPERATOR_AUTHORITY` file names its token by `token_env` (API-4).
   Under these units each token is a file in the mode-0700 directory
   `%h/.config/provisiond/local-api-operator-tokens/`, named exactly after its `token_env` (ASCII
   letters, digits and `_`, not starting with a digit), mode 0600, holding the token alone and
   written as the address above, without printing it. One trailing newline is ignored. A
   `token_env` that is not such a name is read from the environment only. The API unit's
   `LoadCredential=operator-tokens:...` delivers each file unparsed as
   `operator-tokens_<token_env>`. Create the directory even when the listener is off, and leave it
   empty then: a missing directory fails the API start with `status=243/CREDENTIALS`. The API
   refuses to start, naming the setting and never the token, when a token is shorter than 24
   bytes, is not valid UTF-8 text, cannot be read, is set both in the environment and as a file,
   or equals another identity's token, when a token file's token ends with white space (a second
   newline or a carriage return included) or holds a line break (CR or LF) anywhere else, which no
   request can carry, and when a file in the directory matches no authority entry's setting name.
   The environment stays a source for a start whose supervisor delivers no credential files
   (development and tests); under these units, use the directory.

   **The rail for deposits.** `local-api.env` sets `PROVISIOND_RAIL_SIMULATOR`, or for the regtest nodes
   `PROVISIOND_RAIL_NODES` with the absolute path of a JSON file; the API refuses both and neither. The file
   holds exactly `network` (`regtest`, the only one accepted), `lnd_url`, `lnd_certificate` (the PEM text),
   `bitcoind_url` (loopback), `wallet` and `descriptor`. The descriptor is not a secret that can spend, but it
   shows every deposit address (SEC-52): give the file mode 0600. The two credentials come from a drop-in of the
   API unit, one file each, mode 0600:

   ```ini
   [Service]
   LoadCredential=rail-lnd:%h/.config/provisiond/%i-api-rail-lnd
   LoadCredential=rail-bitcoind:%h/.config/provisiond/%i-api-rail-bitcoind
   ```

   The dual-rail regtest profile uses a hexadecimal `rail-lnd` macaroon for its six SEC-48 operations
   and a read-only `rail-bitcoind` login. [network.py](../tools/regtest/network.py) prepares those
   credentials. Start its nodes before the API.

   The [shared Lightning profile](lightning.md) uses its four named LND methods. Use
   `lncli printmacaroon` to verify the exact method grant at issuance. The startup probes check
   selected allowed and forbidden methods. On intact history the shared API can start while LND is
   unreachable and resumes deposit minting after successful verification.

   Every component reads a credential only from the absolute directory systemd names in
   `CREDENTIALS_DIRECTORY`. An empty or relative value is treated as unset (pvr-qe54): the database
   address and the operator tokens are then read from the environment, never from files in the
   working directory.

   Keep every secret out of the `.env` files. systemd parses them before provisiond starts and
   writes a line it refuses or skips into its journal, value included: a value that is not valid
   UTF-8 text (`<file>:<line>: invalid UTF-8 value for key <name>: '<value>', ignoring.`) and an
   assignment whose name is not valid (`Ignoring invalid environment assignment '<line>'`).
   provisiond cannot change or redact those messages.

   **Moving operator tokens out of the environment file** (tokens in `local-api.env`):
   1. Do all of this with the API unit stopped, before the first start of the new release, a start
      that fails included. For each `token_env` in the authority file, put its token in its file in
      the token directory as above, copied as the value systemd decodes (as for the address). A
      token whose line systemd refused or skipped never reached provisiond and is disclosed: do not
      copy it, give it a new value (step 3).
   2. Remove every operator token assignment from every environment file systemd parses for the
      API unit (`local-api.env` and any `EnvironmentFile=` a drop-in adds), every line of it by the
      rules below, malformed lines included, and every other line systemd refuses or skips. The
      API's refusal of a name set both ways runs only after systemd has parsed the file, so it
      cannot protect a line systemd logs. Comments and blank lines need no action.
   3. Search the journal for tokens already exposed, with this command and the same without
      `--user` where you can read it, for lines that name an API environment file:

      ```sh
      journalctl --user --grep 'invalid UTF-8 value for key|Ignoring invalid environment assignment'
      ```

      Every token that was on such a line is
      disclosed whether or not it moves now: replace it with a new random value in its file and give
      the new value to its users. Tokens are read only at startup, so the old value stays valid on
      every API instance that started with it: restart or stop each one.
   4. Mind retention and forwarding: the journal keeps an entry until rotation removes it, the
      on-disk journal can be readable by groups such as `wheel` or `adm`, and anything forwarded to
      syslog or a remote collector keeps its own copy, which this procedure cannot remove. A
      disclosed token stays disclosed while any copy exists.
   5. Remove the old values from everything a restart or a rollback can read again: older `.env`
      copies, backups and the previous release's configuration. A rollback to a release that reads
      tokens only from the environment needs them back in `local-api.env`: put back only tokens
      that were never disclosed, as well-formed lines, and remove them again before this release
      starts, because a name set both ways refuses its start.

   **Moving from the old layout** (the address in the `.env` files): with both units stopped, copy
   each address into its credential file as above. Copy it as the value systemd decodes under the
   `EnvironmentFile=` quoting rules in `systemd.exec(5)`, without the enclosing quotes and escapes.
   If `APP_ENV` or `MIGRATOR_ENV` names one of these `.env` files, first give it a separate mode-0600
   shell file that keeps its address, because the step 6 schema checks and migrate still read it
   there. Then remove the whole `PROVISIOND_DATABASE_URL=` assignment from both `.env` files, every
   line of it and nothing else, so no part of the password stays behind. The assignment ends only
   at a line break that is outside every `'`- or `"`-quoted segment and not escaped by a backslash:
   - a value can hold several quoted segments, one after another;
   - each quoted segment can span lines;
   - an unquoted line ending in an odd number of backslashes continues on the next line.

   Install the new units, run `systemctl --user daemon-reload`, then start them as in step 6.

   The application connection uses `app`, the migrator connection uses
   `migrator`. Keep files mode 0600, outside the repository. Preserve all existing profile,
   standby identity, parameters, simulator and startup-wait settings. `APP_ENV` supplies the
   application store settings for schema checks. `MIGRATOR_ENV` supplies the same store
   settings with the migrator connection. Never print connection strings or enable shell tracing.
   `PROVISIOND_APPLICATION_ROLES` is mandatory for migrate: comma-separated, exact, distinct
   login identities for **all** components (including recovery), not a group role. The local
   bootstrap has only `app`. Other login aliases, jobs or role memberships capable of application
   writes must be included and stopped; the deployment owns the completeness of this inventory.
   `APP_ROLE` selects one login for the administrative SQL in steps 3, 4 and 6; repeat
   those commands for each inventory login. Keep the complete `PROVISIOND_APPLICATION_ROLES`
   inventory in the parent shell throughout the procedure.
   Exclude the operator, migrator and replication identities. Freeze role/login administration
   until migration finishes. No new bootstrap grants are needed.
   `PRIMARY_SERVER_OPTIONS` and `STANDBY_SERVER_OPTIONS` preserve the original ports,
   listen addresses and any command-line configuration paths/settings. Plain pg_ctl start does
   not reuse postmaster.opts (only restart does); see the [PostgreSQL 18 command reference](https://www.postgresql.org/docs/18/app-pg-ctl.html).

2. **Stop all previous components and prevent restart.** Stop every inventory entry, including
   independently launched recovery actors. For the two local units:

   ```sh
   systemctl --user mask --runtime "$ENGINE_UNIT" "$API_UNIT"
   systemctl --user stop "$API_UNIT" "$ENGINE_UNIT"
   systemctl --user show "$ENGINE_UNIT" "$API_UNIT" -p ActiveState -p SubState -p MainPID
   ```

   Require inactive/failed units with MainPID=0 and no independently launched component.
   An exited process does not prove its PostgreSQL backend stopped. Do not reset the start
   counter or unmask units yet. A signal death is a crash; retain all in-flight uncertainty.

3. **Disable application login and drain old sessions.** As the bootstrap administrator:

   ```sh
   psql "service=$OPERATOR_SERVICE" -X -v ON_ERROR_STOP=1 -v app_role="$APP_ROLE" <<'SQL'
   SET synchronous_commit=on;
   ALTER ROLE :"app_role" NOLOGIN;
   SELECT rolname,rolcanlogin FROM pg_roles WHERE rolname=:'app_role';
   SELECT pid,usename,state,wait_event_type,wait_event FROM pg_stat_activity WHERE usename=:'app_role';
   SQL
   ```

   Never cancel or terminate a backend waiting in `SyncRep`. If the standby is paused/stopped,
   restore it in a second shell even if the command above itself waits for synchronous commit:

   ```sh
   pg_ctl -D "$STANDBY_DATA" status
   # Only if stopped:
   pg_ctl -D "$STANDBY_DATA" -l "$STANDBY_LOG" -o "$STANDBY_SERVER_OPTIONS" start -w -t 60
   # Only if replay was explicitly paused (as administrator on that standby):
   # psql "service=$STANDBY_OPERATOR_SERVICE" -X -v ON_ERROR_STOP=1 -c 'SELECT pg_wal_replay_resume()'
   ```

   For pg_ctl status, exit 0 means running and exit 3 means stopped; other statuses require
   inspection. For standby process suspension use only the recorded owned standby postmaster PID:
   `kill -CONT "$OWNED_STANDBY_PID"`. Do not guess a PID. Allow old waits to finish and
   disconnected application sessions to leave. If residual sessions remain or progress still
   requires shutdown, stop and start the **same** primary history:

   ```sh
   pg_ctl -D "$PRIMARY_DATA" stop -m fast -w -t 60
   pg_ctl -D "$PRIMARY_DATA" -l "$PRIMARY_LOG" -o "$PRIMARY_SERVER_OPTIONS" start -w -t 60
   ```

   Do not promote, replace data, lower synchronous commit, clear synchronous_standby_names or
   terminate/cancel individual SyncRep backends. Inspect before repeating a timed-out shutdown;
   it supplies no proof of completion. If SQL access is exhausted, follow the ordered
   [saturation procedure](recovery.md#saturation-recovery-on-unchanged-history) first.
   Recheck NOLOGIN after primary restart; repeat the ALTER if its earlier commit did not land.

4. **Require zero application backends before DDL.** Run this guard for the local login; repeat
   for every configured login if the inventory differs. Require exit 0:

   ```sh
   psql "service=$OPERATOR_SERVICE" -X -v ON_ERROR_STOP=1 -v app_role="$APP_ROLE" <<'SQL'
   SELECT COALESCE((SELECT NOT rolcanlogin FROM pg_roles WHERE rolname=:'app_role'),false)
     AND NOT EXISTS(SELECT 1 FROM pg_stat_activity WHERE usename=:'app_role') AS offline_ready \gset
   \if :offline_ready
   \echo Application login disabled and zero application backends
   \else
   \warn Offline prerequisites not satisfied; do not migrate
   DO $$ BEGIN RAISE EXCEPTION 'Offline prerequisites not satisfied; do not migrate'; END $$;
   \endif
   SQL
   ```

   The product independently checks `pg_roles.rolcanlogin` and `pg_stat_activity.usename/pid`
   before any DDL on every migration transaction. It refuses missing roles, LOGIN roles and
   any residual backend, across all databases. PostgreSQL 18 documents [pg_roles as publicly
   readable](https://www.postgresql.org/docs/18/view-pg-roles.html) and [session existence and
   user identity as visible to ordinary users](https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-STATS-VIEWS).
   The migrator does not inspect privileged wait/query fields, change roles or terminate sessions.
   This visibility was exercised in the [W8 local offline release](../evidence/w8/live.json); final canonical core passed; [validation](../evidence/w8/validation.json) records the overall canonical failure and separate W5 pass.

5. **Run the new release's migration and require exit 0.** The subshell keeps application and
   migration identities separate and preserves the parent's complete deployment inventory
   across sourcing the migrator configuration (STO-13):

   ```bash
   (
     set -o pipefail
     readonly deployment_application_roles="${PROVISIOND_APPLICATION_ROLES:?}"
     set -a
     . "$MIGRATOR_ENV"
     set +a
     export PROVISIOND_APPLICATION_ROLES="$deployment_application_roles"
     "$NEW_RELEASE/bin/migrate" 2>&1 1>&3 | systemd-cat --identifier=provisiond-migrate --priority=err
   ) 3>&1
   ```

   This keeps migration progress on the terminal and sends stderr, including LDG-72 meter
   quarantine alarms, to the journal. Read it with
   `journalctl --user --identifier=provisiond-migrate`.
   The runner accepts exact historical prefixes 0 through 29 and the declared schema 30 history.
   Migration 0015 refuses to complete if a retained incident already contains
   `legacy_termination_evidence`. Inspect the incident named in the diagnostic while components
   remain stopped. The migration preserves the existing evidence and history on refusal.
   One transaction per version includes DDL and completion under MIGRATION_LOCK, distinct from
   STARTUP_LOCK. DDL lock_timeout is 500 ms with two retries (three attempts). A failed initial
   acquisition or reconnect exits immediately without connection retry. Diagnostics identify
   migrate, schema 30 and semantics 5, acquisition stage and the database reason plus SQLSTATE.
   Failed acquisition records nothing and retains prior completions. Unacknowledged completion
   is uncertain; inspect history and invoke migrate later, with components still stopped.
   Two migrators can serialize; neither starts components. Do not start components because a
   completion row is locally visible while its COMMIT is still waiting for the standby.

6. **Verify the completed release, re-enable login, then start engine and API in order.**

   ```sh
   psql "service=$OPERATOR_SERVICE" -X -v ON_ERROR_STOP=1 -c 'SELECT version,semantics,stop_order,contract_step,rollback_floor FROM provisiond.schema_migrations ORDER BY version'
   psql "service=$OPERATOR_SERVICE" -X -v ON_ERROR_STOP=1 -v app_role="$APP_ROLE" <<'SQL'
   SET synchronous_commit=on;
   ALTER ROLE :"app_role" LOGIN;
   SQL
   (
     set -a
     . "$APP_ENV"
     set +a
     "$NEW_RELEASE/bin/engine" --check-schema &&
     "$NEW_RELEASE/bin/api" --check-schema &&
     "$NEW_RELEASE/bin/recovery" --check-schema
   )
   ```

   Require migration records for versions 1 through 30 and exit 0 from every schema check.
   The schema check compares every version's semantics and declarations with the release.
   Then proceed in this order.

   ```sh
   ln -sfn "$NEW_RELEASE" "$HOME/.local/lib/provisiond/current"
   systemctl --user unmask --runtime "$ENGINE_UNIT" "$API_UNIT"
   for u in "$ENGINE_UNIT" "$API_UNIT"; do
     if systemctl --user is-failed --quiet "$u"; then
       systemctl --user reset-failed "$u"
     fi
   done
   # Both units must still be stopped when recording their event-file offsets.
   ENGINE_FROM=$(( $(stat -c %s "$ENGINE_EVENTS" 2>/dev/null || echo 0) + 1 ))
   API_FROM=$(( $(stat -c %s "$API_EVENTS" 2>/dev/null || echo 0) + 1 ))
   STARTED=no
   systemctl --user start "$ENGINE_UNIT" &&
   timeout 120 sh -c 'until tail -c +"$1" "$2" 2>/dev/null | grep -m1 -F "\"event\":\"restart_pass_complete\""; do sleep 1; done' _ "$ENGINE_FROM" "$ENGINE_EVENTS" &&
   systemctl --user is-active "$ENGINE_UNIT" &&
   # If an incident is open, require recovery_step_acknowledged step 2 in:
   # tail -c +"$ENGINE_FROM" "$ENGINE_EVENTS"
   systemctl --user start "$API_UNIT" &&
   timeout 120 sh -c 'until tail -c +"$1" "$2" 2>/dev/null | grep -m1 -F "\"event\":\"api_listening\""; do sleep 1; done' _ "$API_FROM" "$API_EVENTS" &&
   systemctl --user is-active "$API_UNIT" &&
   STARTED=yes
   # Alarms and fatal/refusal diagnostics remain in the journal.
   journalctl --user -u "$ENGINE_UNIT" -u "$API_UNIT" -n 200 --no-pager
   [ "$STARTED" = yes ] || { echo 'Startup not confirmed: do not resume customer traffic; inspect the journal and event files' >&2; false; }
   ```

   Event files append across restarts. Record offsets while both units are stopped; the
   bounded waits read only bytes appended after those offsets, including markers that would
   have scrolled out of a line-count tail. Require exit 0 from each start, wait and active check.
   A timeout (exit 124), other nonzero result or inactive unit is a failed step: stop here,
   inspect the journal and event files, and do not start the API or resume customer requests.
   After api_listening, inspect customer balance, payments, operations and machines.
   Reset only failed units because a cleanly stopped unit may have been collected and resetting
   an unloaded unit fails. A failed start is a failed release step. Inspect rather than repeatedly
   resetting limits.
   Ordinary release preserves spending tokens. Customers resend identical bytes with the same
   key after an uncertain reply; after 503 overloaded they obey retry_after_ms and Retry-After
   with bounded attempts. No receipt is created by a checkout refusal.

7. **Apply the rollback rule.** The runtime binaries accept schema range `30..=30`, shared-row
   semantics 5, contract steps 1–5, 9–11, 14–16, 18, 20, 24 and 26, and rollback floor 5. The migrator also accepts
   exact historical prefixes. Versions 1 through 5 are conservatively marked contract with floor
   equal to their semantics. The initial about_to_order_at release prohibits earlier
   claimers; legacy running backfills mean potentially dispatched, never proof of no dispatch.
   Schema 5 tightens attachment ownership and disallows schema-4 binaries. Schema 6 adds the
   deposit expiry index and the pending settlement table offline. The migration records
   semantics 5 and rollback floor 5. Schema 9 tightens the pay-first payer handoff and is a
   contract step. Schema-8 binaries refuse schema 9. Schema 14 replaces the stored digests of refused
   LNVPS credentials with the recorded status. A digest does not say which other labels share the
   credential, so if any exists the migration records every LNVPS account that is not `terminated` as
   `credentials_rejected`. The migration emits no `provider_credential_refused` alarm.
   A credential the running service presents and the provider refuses still raises the alarm. In the first
   `startup_summary`, check `accounts_waiting` for entries with `error_kind: authentication`.
   This is the startup wait list. The summary waits for every first pass to end, with no timeout.
   See the “No `startup_summary` within a minute” check in the [runbook](runbook.md#after-an-engine-start).
   To find all accounts whose recorded stop still needs action, check
   `provisiond.provider_account_status` for `credentials_rejected`. For an account whose credential
   was never refused, record `healthy`. Schema 15 makes termination attestations write-once and schema-owner only.
   Schema 16 widens the clamp remainder `operator_deficiencies.clamped_sats` from `bigint` to
   `numeric` (D-121), a contract step: earlier binaries refuse it.
   Schema 17 gives the solvency halt its default of `false` and preserves the stored verdict (D-122).
   Schema 18 stores both sides of the native usage-cost partition as whole `numeric` values (D-123).
   Schema 19 adds the periodic meter's schedule and the native cost carried between increments (D-126).
   Schema 20 makes the retained rate history the table the rate pass writes, and drops the input
   that only fixtures filled (D-130). It is a contract step: earlier binaries refuse it. The engine's
   parameters file must state `rederivation_seconds` and `rates` before the new engine starts
   ([runbook](runbook.md#the-exchange-rate)). A currency without a retained observation has no rate.
   Schema 24 gives every outage a start and stores the time of the last counted solvency check (D-139). It is a
   contract step: earlier binaries refuse it. An earlier engine would write no check time and stamp quotes with the
   whole bound. The parameters file must state `solvency_check_age_seconds` before the new API and engine start.
   After the upgrade no check has counted yet, so deposits, creates and extensions are refused with
   `solvency_check_stale` until the engine's first check, some seconds after its start.
   **Before the upgrade**, read `rate_conditions`: a currency listed with `started_at` null had no deadline until now and
   gets one that may already be past, and then its machines are cancelled when the engine starts. Restore a rate first.
   Schema 25 records on each `rate_outage` row when its outage ended (D-140), and fills that in for older rows where
   the stored price history shows the return. It adds a nullable column, an index and a function body and takes nothing
   away, so it is no contract step. Earlier binaries still refuse it, because each accepts one exact schema.
   Schema 27 keeps each machine's traffic reading and why it ended (D-153, D-154). It adds nullable columns, two views, two alarms and two
   fields of the machine view, so it is no contract step. A machine that ended before the upgrade has `end_reason` `null`.
   Schema 26 makes the store refuse what the model of the books calls ill-formed (D-141). It is a contract step.
   Existing rows are checked, and one that breaks a constraint refuses the migration, which then changes nothing. The
   diagnostic names the constraint; the row is found by the condition that migration 0026 gives for it. **Before the
   upgrade** this returns no row:

   ```sql
   SELECT 'commitment',id FROM provisiond.commitments c WHERE (state='closed' AND reserved_sats<>0)
       OR EXISTS(SELECT FROM provisiond.machines m WHERE m.id=c.machine_id AND m.tenant_id<>c.tenant_id)
   UNION ALL SELECT 'entry',id FROM provisiond.ledger_entries l
       WHERE (kind='topup' AND amount_sats<0) OR (kind LIKE '%\_debit' AND amount_sats>0)
       OR (kind IN ('usage_debit','setup_fee_debit','first_unit_debit') AND commitment_id IS NULL)
       OR EXISTS(SELECT FROM provisiond.commitments c WHERE c.id=l.commitment_id AND c.tenant_id<>l.tenant_id)
   UNION ALL SELECT 'payment',p.id FROM provisiond.payments p JOIN provisiond.ledger_entries l ON l.id=p.ledger_entry_id
       WHERE (l.tenant_id,l.amount_sats)<>(p.credited_tenant_id,p.amount_sats)
   UNION ALL SELECT 'deficiency',id FROM provisiond.operator_deficiencies d WHERE clamped_sats<=0
       OR (cause<>'rate_outage' AND (absorbed_from IS NOT NULL OR absorbed_until IS NOT NULL))
       OR (cause='rate_outage' AND (absorbed_from IS NULL OR absorbed_until<absorbed_from OR absorbed_seconds<>
           COALESCE(ceil(extract(epoch FROM absorbed_until-absorbed_from)),0)))
       OR (cause='rate_outage' AND absorbed_until IS NULL AND EXISTS(SELECT FROM provisiond.operator_deficiencies o
           WHERE o.id<>d.id AND (o.subject_kind,o.subject_id)=(d.subject_kind,d.subject_id)
           AND o.cause='rate_outage' AND o.absorbed_until IS NULL))
   UNION ALL SELECT 'machine',id FROM provisiond.machines m WHERE customer_rate_num<0 OR customer_rate_den<=0
       OR destroy_committed IS NOT NULL AND (meter_stopped_at IS NOT NULL
       OR NOT EXISTS(SELECT FROM provisiond.episodes e WHERE e.id=m.destroy_committed AND e.machine_id=m.id));
   ```

   Such a row is a defect of the books. Keep it, stay on the older release, and settle it before the upgrade.
   Migration 0028 adds invitations, deposit mint reservations, and Lightning-only destinations with
   final status (D-171 through D-176), with semantics 5 and rollback floor 5. It is not a contract
   step. Schema-27 binaries refuse the database at version 28. A rollback that must return to
   schema 27 requires an eligible pre-upgrade restore and the incident procedure in
   [recovery.md](recovery.md). Account for invoices and credits issued after that restore point
   before admitting deposits again.
   Migration 0029 adds the runway graces (D-181 through D-183), with semantics 5 and rollback floor 5. It is
   not a contract step. It changes no row: a grace begins only on an account whose descriptor states
   `grace_seconds`. Schema-28 binaries refuse the database at version 29. The query above is for a database that
   migration 0026 has not reached, and finds a deficiency with the cause `runway_grace` at any later version: that is not a defect.
   Before a rollback, check that the older release's runtime is still rooted and present (step 1):
   `ldd` on its binaries must print no `not found`.
   Rollback uses an older binary against the
   current schema only when it declares support and preserves every guard. Past a contract step
   use STO-54 restore/incident recovery.
   A binary from before pvr-w6nq reads the database address only from the environment and
   ignores the credential, so under the current units it fails to start with `missing
   PROVISIOND_DATABASE_URL`. Rolling back to one also means its own units and the address back in
   its `.env` files, with the exposure step 1 describes; check that before stopping the current
   release. All migrations are transactional and use no CONCURRENTLY statement: STO-12's invalid-index
   and nontransactional crash-resume path is not exercised by this release.

Migration 0030 adds the included-installation state at semantics 5. Schema-29 binaries refuse a
database at schema 30. Use the offline release procedure above.
