//! D-181 to D-183: the runway grace. When the paid runway of a machine is over, its server is switched off and its
//! disk is kept for a while; an extension switches the same server on again. Not a restore's grace (STO-56).
//!
//! Switching is no operation: asking twice changes nothing. So one row says what is wanted, a loop asks for it and
//! reads until it is so, and a crash or a lost reply at any point is followed by one more read.
use super::credentials::ReadTiming;
use super::*;
use crate::{ledger, store::parse_pg_time, terms};
use chrono::{DateTime, TimeDelta, Utc};

/// D-182: a deposit invoice lives an hour at most, and an hour more is for what is slow. The deletion begins this
/// long after the end that the customer sees, whatever invoices there are.
const LATER_SECONDS: i64 = 2 * 3600;
/// Between two looks at a server that is being switched, and at one that did not follow in time.
const SOON: TimeDelta = TimeDelta::seconds(2);
const LATER: TimeDelta = TimeDelta::seconds(60);
/// How often a grace's cost is booked, and the silence after which the service counts as having been down. The view
/// `runway_grace_ends` states the same silence.
const WATCH: TimeDelta = TimeDelta::seconds(60);
const SILENCE: TimeDelta = TimeDelta::seconds(180);

/// The open grace of a machine, read under its tenant's lock.
pub(super) struct Grace {
    id: String,
    pub charge_until: DateTime<Utc>,
    pub settled: bool,
    patience: TimeDelta,
    shutdown_at: Option<DateTime<Utc>>,
    off: bool,
    pub revive_at: Option<DateTime<Utc>>,
    poweron_at: Option<DateTime<Utc>>,
    watched_at: DateTime<Utc>,
    /// No deletion of the machine is decided or running and its tenant is not suspended, so a revival can still go on.
    free: bool,
    due: bool,
    now: DateTime<Utc>,
}

/// What to ask the provider about one server.
struct Step {
    action: Option<&'static str>,
    settled: bool,
    external_id: String,
    correlator: Option<String>,
}

impl Transaction {
    pub(super) async fn open_grace(&mut self, machine: &str) -> Result<Option<Grace>> {
        let rows = self
            .rows(
                "SELECT g.id::text,g.charge_until::text,g.settled_at IS NOT NULL,g.patience_seconds,
                    g.shutdown_at::text,g.off_at IS NOT NULL,g.revive_at::text,g.poweron_at::text,g.watched_at::text,
                    m.destroy_committed IS NULL AND NOT EXISTS(SELECT 1 FROM provisiond.operations o
                        WHERE o.machine_id=m.id AND o.kind='delete' AND o.status='running')
                      AND NOT EXISTS(SELECT 1 FROM provisiond.tenants t WHERE t.id=m.tenant_id AND t.status='suspended'),
                    COALESCE(g.step_at<=transaction_timestamp(),
                        m.state<>'stopped' AND m.state_observed_at>g.off_at,false),
                    transaction_timestamp()::text
                 FROM provisiond.runway_graces g JOIN provisiond.machines m ON m.id=g.machine_id
                 WHERE g.machine_id=$1::text::uuid AND g.closed_at IS NULL FOR UPDATE OF g",
                &[&machine],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let time = |i: usize| row.get::<_, Option<&str>>(i).map(parse_pg_time).transpose();
        Ok(Some(Grace {
            id: row.get(0),
            charge_until: parse_pg_time(row.get(1))?,
            settled: row.get(2),
            patience: TimeDelta::seconds(row.get(3)),
            shutdown_at: time(4)?,
            off: row.get(5),
            revive_at: time(6)?,
            poweron_at: time(7)?,
            watched_at: parse_pg_time(row.get(8))?,
            free: row.get(9),
            due: row.get(10),
            now: parse_pg_time(row.get(11))?,
        }))
    }
    /// D-182: whether the deletion that ends the open grace of a machine is due.
    pub(super) async fn grace_over(&mut self, machine: &str) -> Result<bool> {
        Ok(!self
            .rows(
                "SELECT machine_id FROM provisiond.runway_grace_ends
                 WHERE machine_id=$1::text::uuid AND deletes_from<=transaction_timestamp()",
                &[&machine],
            )
            .await?
            .is_empty())
    }
    /// D-181: begin the grace of a machine that the exhaustion sweep found, in place of its deletion. `None`: this
    /// machine gets none. `Some(false)`: it is funded after all, or a restore's paused grace still holds.
    /// The caller holds the tenant's lock.
    pub(super) async fn begin_grace(&mut self, machine: &str) -> Result<Option<bool>> {
        let rows = self
            .rows(
                "SELECT m.provider_account FROM provisiond.machines m
                 LEFT JOIN provisiond.tenants t ON t.id=m.tenant_id
                 LEFT JOIN provisiond.provider_account_status s ON s.provider_account=m.provider_account
                 WHERE m.id=$1::text::uuid AND COALESCE(t.status,'active')<>'suspended'
                   AND s.status IS DISTINCT FROM 'terminated'
                   AND provisiond.traffic_reached(m.traffic_bytes,m.traffic_observed_at,m.native_terms) IS NOT TRUE",
                &[&machine],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let descriptor = self.effective_descriptor(row.get(0)).await?;
        let Some(seconds) = terms::grace_seconds(&descriptor)? else {
            return Ok(None);
        };
        // OPS-41: the same test as the deletion's worker makes. The stored date can be older than the rate.
        if self.derive_runway(machine).await? != Some(false) || self.restore_pause(machine).await? {
            return Ok(Some(false));
        }
        let patience = crate::pricing::wind_seconds(&descriptor)?;
        self.rows(
            "INSERT INTO provisiond.runway_graces(machine_id,paid_until,ends_at,delete_at,charge_until,patience_seconds)
             SELECT m.id,m.runway_until,e.ends_at,e.ends_at+$3::bigint*interval '1 second',
                m.runway_until+$4::bigint*interval '1 second',$4
             FROM provisiond.machines m CROSS JOIN LATERAL (SELECT m.runway_until+LEAST(
                $2::bigint*interval '1 second',GREATEST(interval '0',m.runway_until-m.created_at-(
                    SELECT COALESCE(sum(d.absorbed_seconds),0)*interval '1 second'
                    FROM provisiond.operator_deficiencies d
                    WHERE d.subject_kind='machine' AND d.subject_id=m.id))) AS ends_at) e
             WHERE m.id=$1::text::uuid RETURNING id",
            &[&machine, &seconds, &LATER_SECONDS, &patience],
        )
        .await?;
        Ok(Some(true))
    }
    /// D-181: the end of the charge. The last increments up to `stop` are posted and what was reserved and not used
    /// goes back; a revival that was bought meanwhile keeps exactly its own reservation.
    async fn settle_grace(
        &mut self,
        grace: &Grace,
        machine: &str,
        tenant: &str,
        stop: DateTime<Utc>,
    ) -> Result<()> {
        self.meter_close(machine, tenant, &stop).await?;
        self.rows(
            "UPDATE provisiond.runway_graces SET charge_until=$2::text::timestamptz,settled_at=clock_timestamp()
             WHERE id=$1::text::uuid RETURNING id",
            &[&grace.id, &stop.to_rfc3339()],
        )
        .await?;
        if grace.revive_at.is_none() {
            return self.release_grace(machine).await;
        }
        self.rows(
            "UPDATE provisiond.commitments c SET reserved_sats=LEAST(c.reserved_sats,g.revive_sats),version=version+1
             FROM provisiond.runway_graces g WHERE g.id=$1::text::uuid AND c.machine_id=g.machine_id AND c.state='open'
             RETURNING c.id",
            &[&grace.id],
        )
        .await?;
        Ok(())
    }
    async fn release_grace(&mut self, machine: &str) -> Result<()> {
        self.rows(
            "UPDATE provisiond.commitments SET state='closed',reserved_sats=0,version=version+1,
                closed_at=clock_timestamp()
             WHERE machine_id=$1::text::uuid AND state='open' RETURNING id",
            &[&machine],
        )
        .await?;
        Ok(())
    }
    /// The machine is gone, or runs again for its customer: the operator bore it up to `until`.
    pub(super) async fn close_grace(
        &mut self,
        grace: &Grace,
        machine: &str,
        until: DateTime<Utc>,
    ) -> Result<()> {
        let from = grace.charge_until.min(until);
        self.bear_grace(machine, &grace.id, from, until).await?;
        self.rows(
            "UPDATE provisiond.runway_graces SET closed_at=clock_timestamp(),step_at=NULL
             WHERE id=$1::text::uuid RETURNING id",
            &[&grace.id],
        )
        .await?;
        Ok(())
    }
    /// D-181/182: what is due for one grace. `None`: nothing to ask the provider. A change is recorded before it is
    /// sent.
    async fn step_grace(
        &mut self,
        machine: &str,
        tenant: &str,
        call: TimeDelta,
        check_age: i64,
        ceiling: DateTime<Utc>,
    ) -> Result<Option<Step>> {
        ensure!(self.engine_fenced, "a grace requires a generation fence");
        ledger::serialize(self, &[tenant]).await?;
        let Some(mut grace) = self.open_grace(machine).await? else {
            return Ok(None);
        };
        let now = grace.now;
        if !grace.settled && now.min(ceiling) >= grace.charge_until {
            // The server did not go off in the stated time. Nobody pays for it any longer. LDG-38: a reading that began
            // before that time and is not written yet can still show that it was gone earlier, so it is written first.
            let stop = grace.charge_until;
            self.settle_grace(&grace, machine, tenant, stop).await?;
            grace.settled = true;
        }
        let silence = now - grace.watched_at;
        if silence >= WATCH {
            if grace.settled {
                let from = grace.charge_until;
                self.bear_grace(machine, &grace.id, from, now).await?;
            }
            // D-182: an extension would have been refused for a reason that is not the customer's.
            self.rows(
                "UPDATE provisiond.runway_graces g SET watched_at=transaction_timestamp(),
                    refused_at=CASE WHEN $2 OR (SELECT f.halted OR f.stale OR NOT s.ledger_valid
                            FROM provisiond.solvency_verdict($3) f CROSS JOIN provisiond.spending_health s)
                        OR NOT EXISTS(SELECT 1 FROM provisiond.current_rates r WHERE r.available
                            AND r.currency=m.native_terms->'offer'->>'currency')
                        THEN transaction_timestamp() ELSE g.refused_at END
                 FROM provisiond.machines m WHERE g.id=$1::text::uuid AND m.id=g.machine_id RETURNING g.id",
                &[&grace.id, &(silence >= SILENCE), &check_age],
            )
            .await?;
        }
        if !grace.due {
            return Ok(None);
        }
        let revive = grace.revive_at.is_some() && grace.free;
        let (action, began) = match (grace.off, revive) {
            // Nothing was asked for yet, so there may be nothing to undo.
            (false, true) if grace.shutdown_at.is_none() => (None, now),
            // It does not go off. No more is asked, so that it certainly stays on for its customer.
            (false, true) if grace.revive_at.is_some_and(|at| now >= at + grace.patience) => {
                (None, now)
            }
            (false, _) => match grace.shutdown_at {
                None => (Some("shutdown"), now),
                Some(at) if now >= at + call => (Some("poweroff"), at),
                Some(at) => (None, at),
            },
            // Past the stated time it is only read: a request that fails gives no reading, and the reading says
            // whether the customer has the machine or gets the money back.
            (true, true) => match grace.poweron_at {
                Some(at) if now > at + grace.patience => (None, at),
                asked => (Some("poweron"), asked.unwrap_or(now)),
            },
            // Off, and seen on in the account's list.
            (true, false) => (None, now),
        };
        // Beside a deletion that runs nothing is changed.
        let action = action.filter(|_| grace.free || !grace.off);
        let pace = if now < began + grace.patience {
            SOON
        } else {
            LATER
        };
        let rows = self
            .rows(
            "UPDATE provisiond.runway_graces g SET step_at=$2::text::timestamptz,
                shutdown_at=CASE WHEN $3='shutdown' THEN transaction_timestamp() ELSE shutdown_at END,
                poweron_at=CASE WHEN $3='poweron' THEN COALESCE(poweron_at,transaction_timestamp()) ELSE poweron_at END
             FROM provisiond.machines m WHERE g.id=$1::text::uuid AND m.id=g.machine_id
             RETURNING m.external_id,m.correlator_value",
            &[&grace.id, &(now + pace).to_rfc3339(), &action.unwrap_or("")],
        )
        .await?;
        let row = rows.first().context("machine in grace")?;
        Ok(Some(Step {
            action,
            settled: grace.settled,
            external_id: row.get(0),
            correlator: row.get(1),
        }))
    }
    /// What a reading of the server at `at` says about its grace. Only a reading ends a step.
    async fn read_grace(
        &mut self,
        machine: &str,
        tenant: &str,
        state: &str,
        at: DateTime<Utc>,
        call: TimeDelta,
    ) -> Result<Option<&'static str>> {
        ensure!(self.engine_fenced, "a grace requires a generation fence");
        ledger::serialize(self, &[tenant]).await?;
        let Some(grace) = self.open_grace(machine).await? else {
            return Ok(None);
        };
        self.rows(
            "UPDATE provisiond.machines SET state=$2,state_observed_at=$3::text::timestamptz,updated_at=clock_timestamp()
             WHERE id=$1::text::uuid AND meter_stopped_at IS NULL AND state_observed_at<=$3::text::timestamptz
             RETURNING id",
            &[&machine, &state, &at.to_rfc3339()],
        )
        .await?;
        let revive = grace.revive_at.is_some() && grace.free;
        let mut change = "";
        let mut event = None;
        if state == "stopped" {
            if !grace.settled {
                let stop = grace.charge_until.min(at);
                self.settle_grace(&grace, machine, tenant, stop).await?;
            }
            if !grace.off {
                event = Some("runway_grace_off");
            }
            change = if !revive {
                "off_at=GREATEST(off_at,$2::text::timestamptz),step_at=NULL"
            } else if grace
                .poweron_at
                .is_some_and(|asked| at > asked + grace.patience)
            {
                // The server is certainly off, so the customer gets the money back and can try again. If a
                // request to switch on still takes effect later, the server is switched off again.
                self.release_grace(machine).await?;
                self.grace_alarm(&grace, machine, "runway_revival_failed", grace.revive_at)
                    .await?;
                event = Some("runway_revival_failed");
                "off_at=$2::text::timestamptz,step_at=NULL,revive_at=NULL,revive_sats=NULL,poweron_at=NULL,refused_at=transaction_timestamp()"
            } else if grace.off {
                // Asked to switch on, and not on yet: asked again at the next step.
                "off_at=$2::text::timestamptz"
            } else {
                "off_at=$2::text::timestamptz,step_at=transaction_timestamp()"
            };
        } else if state == "running" {
            // Past the last call that can have carried a request to switch off.
            let last = grace.patience + call;
            let stuck = grace.revive_at.is_some_and(|asked| at > asked + last);
            if revive && (grace.off || grace.shutdown_at.is_none() || stuck) {
                let mut grace = grace;
                if !grace.settled {
                    let stop = grace.charge_until.min(at);
                    self.settle_grace(&grace, machine, tenant, stop).await?;
                    grace.charge_until = stop;
                }
                // The charge starts here: the mark moves to this reading, and the bought time counts from it.
                self.close_grace(&grace, machine, at).await?;
                self.derive_runway(machine).await?;
                return Ok(Some("runway_grace_revived"));
            }
            if grace.off && !revive {
                self.grace_alarm(&grace, machine, "runway_grace_switched_on", Some(at))
                    .await?;
                event = Some("runway_grace_switched_on");
                change = "off_at=NULL,shutdown_at=NULL,step_at=transaction_timestamp()";
            }
        }
        if !change.is_empty() {
            // One text for each change: `$2` is typed in all of them.
            let sql = format!(
                "UPDATE provisiond.runway_graces SET {change}
                 WHERE id=$1::text::uuid AND $2::text IS NOT NULL RETURNING id"
            );
            self.rows(&sql, &[&grace.id, &at.to_rfc3339()]).await?;
        }
        Ok(event)
    }
    /// One line for the operator. The alarm pass writes it and then drops the row.
    async fn grace_alarm(
        &mut self,
        grace: &Grace,
        machine: &str,
        name: &str,
        since: Option<DateTime<Utc>>,
    ) -> Result<()> {
        self.rows(
            "INSERT INTO provisiond.alarm_episodes(name,subject,details)
             SELECT $2,g.id||'/'||provisiond.wire_time($3::text::timestamptz),jsonb_build_object('machine',m.id,
                'provider_account',m.provider_account,'since',provisiond.wire_time($3::text::timestamptz),
                'delete_at',provisiond.wire_time(g.delete_at))
             FROM provisiond.runway_graces g JOIN provisiond.machines m ON m.id=g.machine_id
             WHERE g.id=$1::text::uuid AND m.id=$4::text::uuid ON CONFLICT(name,subject) DO NOTHING RETURNING id",
            &[&grace.id, &name, &since.map(|t| t.to_rfc3339()), &machine],
        )
        .await?;
        Ok(())
    }
}

impl Engine {
    /// D-181 to D-183: one pass over the graces for which something is due. A restore's grace freezes them, as it
    /// freezes every cancellation (STO-54): a machine that was extended after the backup must not be switched off.
    /// Returns whether a grace is open. While none is, one short read is all that this takes from the loops that share
    /// its checkout.
    pub async fn keep_graces(&self, d: &Dispatcher, check_age_seconds: i64) -> Result<bool> {
        self.test_hold("hold-resolution-sweep", "graces").await?;
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let open = self
            .transaction(&component, |tx| {
                Box::pin(async move {
                    let watch = WATCH.num_seconds();
                    let rows = tx
                        .rows(
                            "SELECT m.id::text,m.tenant_id,m.provider_account,COALESCE(g.step_at<=transaction_timestamp()
                                 OR g.watched_at<=transaction_timestamp()-$1::bigint*interval '1 second'
                                 OR g.settled_at IS NULL AND g.charge_until<=transaction_timestamp()
                                 OR g.step_at IS NULL AND m.state<>'stopped' AND m.state_observed_at>g.off_at,false)
                             FROM provisiond.runway_graces g JOIN provisiond.machines m ON m.id=g.machine_id
                             WHERE g.closed_at IS NULL AND NOT EXISTS (SELECT 1 FROM provisiond.recovery_incidents i WHERE i.closed_at IS NULL
                                 AND (i.grace_ends_at IS NULL OR i.grace_ends_at>transaction_timestamp()))
                             ORDER BY g.step_at,g.id",
                            &[&watch],
                        )
                        .await?;
                    Ok(rows
                        .iter()
                        .map(|row| (row.get(0), row.get(1), row.get(2), row.get(3)))
                        .collect::<Vec<(String, String, String, bool)>>())
                })
            })
            .await?;
        // D-182: the machines whose grace is over, for the reason that began it.
        let over = "runway_grace_over";
        if open.is_empty() {
            self.subjects_left(&component, over, |_| false).await?;
        } else {
            self.route_bound(over, "delete_at", "exhausted").await?;
        }
        for (machine, tenant, account, _) in open.iter().filter(|(.., due)| *due) {
            self.database.ensure_new_work()?;
            let step = self.keep_grace(&component, d, machine, tenant, account, check_age_seconds);
            let step = async { Ok((step.await?, true)) };
            self.subject(&component, "runway_grace", machine, step)
                .await?;
        }
        self.subjects_left(&component, "runway_grace", |id| {
            open.iter().any(|(machine, .., due)| *due && machine == id)
        })
        .await?;
        Ok(!open.is_empty())
    }
    async fn keep_grace(
        &self,
        component: &Component,
        d: &Dispatcher,
        machine: &str,
        tenant: &str,
        account: &str,
        check_age: i64,
    ) -> Result<()> {
        let descriptor = d.catalog.get(account).context("configured descriptor")?;
        let call = TimeDelta::seconds(
            descriptor["call_seconds"]
                .as_i64()
                .context("call_seconds")?,
        );
        let ceiling = self.meter_ceiling(machine);
        // LDG-38/74: from before the reading until it is written, no tick charges past it.
        let _exit_read = self.begin_exit_read(machine);
        let (id, owner) = (machine.to_owned(), tenant.to_owned());
        let step = self
            .transaction(component, move |tx| {
                let (machine, tenant) = (id.clone(), owner.clone());
                Box::pin(async move {
                    tx.step_grace(&machine, &tenant, call, check_age, ceiling)
                        .await
                })
            })
            .await?;
        let Some(step) = step else {
            return Ok(());
        };
        let body = json!({"account":account,"external_id":step.external_id,"correlator":step.correlator,
            "action":step.action});
        let reply = self
            .credential_read(
                component,
                d,
                descriptor,
                "/power",
                &body,
                ReadTiming::default(),
            )
            .await?;
        let at = Utc::now();
        // A server that is gone is recorded by the account pass, which knows when an absence counts (OPS-32).
        let state = reply
            .as_ref()
            .ok()
            .and_then(|server| server["state"].as_str());
        component.trace(json!({"event":"runway_grace_step","machine":machine,"action":step.action,"settled":step.settled,
            "state":state,"error":reply.as_ref().err().map(|error|&error.0)}));
        let Some(state) = state.map(str::to_owned) else {
            return Ok(());
        };
        let (id, owner) = (machine.to_owned(), tenant.to_owned());
        let event = self
            .transaction(component, move |tx| {
                let (machine, tenant, state) = (id.clone(), owner.clone(), state.clone());
                Box::pin(async move { tx.read_grace(&machine, &tenant, &state, at, call).await })
            })
            .await?;
        if let Some(event) = event {
            component.trace(json!({"event":event,"machine":machine}));
        }
        Ok(())
    }
}
