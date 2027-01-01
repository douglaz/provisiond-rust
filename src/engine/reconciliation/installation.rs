//! OPS-52: included installation steps. A pass holds no store or driver lock during SSH.
use super::*;
use crate::engine::provider::robot::ssh;
use chrono::{DateTime, Utc};
use std::net::{Ipv4Addr, SocketAddr};
use tokio::time::{Instant as Deadline, sleep};

const POLL_SECONDS: i64 = if cfg!(feature = "store-test-hooks") {
    1
} else {
    10
};
const POLL: Duration = Duration::from_secs(POLL_SECONDS as u64);

struct Installation {
    id: String,
    tenant: String,
    server: String,
    ipv4: String,
    step: String,
    attempt: i32,
    age: i64,
    cancel_sent: bool,
    request: Value,
    pins: Vec<ssh::Pin>,
    started_at: Option<DateTime<Utc>>,
    ready_by: Option<String>,
    seconds_left: Option<i64>,
    fingerprint: String,
    port: u16,
}

impl Installation {
    fn body(&self, account: &str) -> Value {
        json!({"account":account,"operation":self.id,"external_id":self.server,
            "correlator":self.fingerprint,"delivery_ipv4":self.ipv4,"ready_by":self.ready_by})
    }
    fn deadline(&self, seconds: u64) -> Deadline {
        let seconds = self.seconds_left.map_or(seconds, |left| {
            seconds.min(u64::try_from(left).unwrap_or(0))
        });
        Deadline::now() + Duration::from_secs(seconds)
    }
}

impl Transaction {
    pub(super) async fn begin_installation(
        &mut self,
        id: &str,
        server: &str,
        reattributed: bool,
    ) -> Result<()> {
        ensure!(self.engine_fenced, "installation requires generation fence");
        // The caller holds the tenant lock and has just retained the transaction and direct read.
        self.rows(
            "UPDATE provisiond.operations o SET
                request_summary=o.request_summary||jsonb_build_object('external_id',$2::text),
                installation_step=CASE WHEN installation_request IS NOT NULL
                    AND NOT restore_markers_untrusted AND EXISTS(SELECT 1 FROM provisiond.commitments
                        WHERE id=o.commitment_id AND state='open')
                    THEN 'installing' ELSE 'cancelling' END,
                installation_attempt=CASE WHEN installation_request IS NOT NULL THEN 1 ELSE 0 END,
                installation_step_at=clock_timestamp(),
                installation_cancel_sent_at=CASE WHEN restore_markers_untrusted
                    THEN COALESCE(installation_cancel_sent_at,clock_timestamp()) ELSE installation_cancel_sent_at END,
                revision=revision+1,updated_at=clock_timestamp()
             WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL
                AND installation_step IS NULL AND installation_attempt IS NULL
                AND (NOT restore_markers_untrusted OR $3)
                AND correlator_kind='ssh_key_fingerprint' AND correlator_value IS NOT NULL
                AND error#>>'{details,reconciliation,provider_identifiers,0}'=$2
                AND error#>>'{details,reconciliation,ready_ipv4}' IS NOT NULL
                AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL)
             RETURNING id",
            &[&id,&server,&reattributed],
        ).await?;
        Ok(())
    }
}

impl Engine {
    /// OPS-52: one independently scheduled installation per account.
    pub async fn reconcile_installation(
        &self,
        d: &Dispatcher,
        account: &str,
        step: &str,
    ) -> Result<()> {
        self.database.ensure_new_work()?;
        let descriptor = d.catalog.get(account).context("configured account")?;
        if descriptor["kind"] != crate::terms::ROBOT {
            return Ok(());
        }
        let component = self.database.reconciliation_component();
        let next = self.transaction(&component, |tx| {
            let (account, step) = (account.to_owned(), step.to_owned());
            Box::pin(async move {
                let rows = tx.rows(
                    "SELECT id::text,tenant_id,request_summary->>'external_id',
                        error#>>'{details,reconciliation,ready_ipv4}',installation_step,installation_attempt,
                        floor(extract(epoch FROM clock_timestamp()-installation_step_at))::bigint,
                        installation_cancel_sent_at IS NOT NULL,COALESCE(installation_request,'null')::text,
                        COALESCE(installation_pins->'pins',
                            CASE WHEN jsonb_typeof(installation_pins)='array' THEN installation_pins END,
                            '[]')::text,request_summary->>'ready_by',
                        ceil(extract(epoch FROM (request_summary->>'ready_by')::timestamptz-clock_timestamp()))::bigint,
                        correlator_value,error#>>'{details,reconciliation,ready_ssh_port}',
                        installation_pins->>'started_at'
                     FROM provisiond.operations o JOIN provisiond.provider_account_status s USING(provider_account)
                     WHERE provider_account=$1
                        AND ($2='cancelling' OR s.status NOT IN ('credentials_rejected','terminated'))
                        AND o.kind='create' AND o.status='needs_reconciliation' AND o.resolution IS NULL
                        AND installation_step=$2
                        AND ($2='installing' OR resolution_attempted_at IS NULL
                            OR resolution_attempted_at<=clock_timestamp()-$3::bigint*interval '1 second')
                        AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL)
                     ORDER BY COALESCE(resolution_attempted_at,installation_step_at),id LIMIT 1",
                    &[&account,&step,&POLL_SECONDS],
                ).await?;
                let Some(row) = rows.first() else { return Ok(None); };
                let id: String = row.get(0);
                if step != "installing" {
                    let updated = tx.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp()
                        WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL
                        AND installation_step=$2 AND installation_attempt=$3 RETURNING id",
                        &[&id,&step,&row.get::<_,i32>(5)]).await?;
                    if updated.is_empty() {
                        return Ok(None);
                    }
                }
                Ok(Some(Installation {
                    id, tenant: row.get(1), server: row.get(2), ipv4: row.get(3),
                    step: row.get(4), attempt: row.get(5), age: row.get(6), cancel_sent: row.get(7),
                    request: serde_json::from_str(row.get(8))?, pins: serde_json::from_str(row.get(9))?,
                    started_at: row.get::<_, Option<&str>>(14).map(parse_pg_time).transpose()?,
                    ready_by: row.get(10), seconds_left: row.get(11), fingerprint: row.get(12),
                    port: if cfg!(feature = "store-test-hooks") {
                        row.get::<_, Option<&str>>(13).and_then(|p| p.parse().ok()).unwrap_or(22)
                    } else { 22 },
                }))
            })
        }).await?;
        let Some(next) = next else {
            return Ok(());
        };
        let result = async {
            Box::pin(self.installation_step(&component, d, descriptor, &next)).await?;
            Ok(((), true))
        };
        self.subject(&component, "installation", &next.id, result)
            .await?;
        Ok(())
    }

    async fn installation_step(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        work: &Installation,
    ) -> Result<()> {
        let account = descriptor["account"].as_str().context("account")?;
        let body = work.body(account);
        let alarm = |message, phase| {
            crate::alarm::named_alarm(
                "engine",
                "provider_installation_attempt_failed",
                &work.id,
                message,
                &json!({"provider_account":account,"operation":work.id,"external_id":work.server,"phase":phase}),
            )
        };
        if work.step == "cancelling" {
            return self
                .cancel_unattached(component, d, descriptor, work, &body)
                .await;
        }
        if work.request.is_null() || work.seconds_left.is_some_and(|left| left <= 0) {
            self.transaction(component, |tx| {
                Box::pin({
                    let (id, tenant) = (work.id.clone(), work.tenant.clone());
                    async move { tx.release_ready_by(&id, &tenant).await }
                })
            })
            .await?;
            self.advance_installation(component, work, "cancelling", work.attempt, &[])
                .await?;
            return Ok(());
        }
        let ip: Ipv4Addr = work.ipv4.parse().context("recorded installation address")?;
        if cfg!(feature = "store-test-hooks") && (!ip.is_loopback() || work.port == 22) {
            return Err(anyhow::anyhow!(
                "Robot SSH fixture requires a loopback address and port"
            ));
        }
        let address = SocketAddr::from((ip, work.port));
        let restart_seconds = descriptor["first_start_seconds"]
            .as_u64()
            .context("start bound")?;
        if work.step == "restarting" {
            if let Some(observed) = work.started_at {
                return self
                    .settle_started(component, d, descriptor, work, observed)
                    .await;
            }
            let remaining = restart_seconds.saturating_sub(work.age.max(0) as u64);
            let active = self
                .reconciliation_call(component, d, descriptor, "/install/active", &body)
                .await?;
            let Ok(active) = active else {
                // A paced or unavailable read supplies no observation of this boot.
                return Ok(());
            };
            if active["active"] == false {
                let external = component.external(crate::store::ExternalKind::Rescue)?;
                // Give the first observation after a pause a real probe, even if the
                // boot bound elapsed while the worker was unavailable.
                let started = ssh::started(address, &work.pins, work.deadline(10)).await;
                drop(external);
                if started {
                    if let Some(observed) = self.record_installation_start(component, work).await? {
                        self.settle_started(component, d, descriptor, work, observed)
                            .await?;
                    }
                    return Ok(());
                }
            }
            if remaining > 0 {
                return Ok(());
            }
            alarm("Robot installed system did not start", None);
        } else {
            self.test_hold("hold-robot-installing", &work.id).await?;

            match self
                .install_in_rescue(component, d, descriptor, work, address)
                .await?
            {
                Ok(pins) => {
                    let deadline = work.deadline(restart_seconds);
                    if self
                        .advance_installation(component, work, "restarting", work.attempt, &pins)
                        .await?
                    {
                        self.test_hold("hold-robot-restarting", &work.id).await?;
                        let mut body = body.clone();
                        body["installation_attempt"] = json!(work.attempt);
                        if self
                            .retry_installation_write(
                                component,
                                d,
                                descriptor,
                                "/install/end",
                                &body,
                                deadline,
                            )
                            .await?
                        {
                            // A restart of the engine resumes by observing this step.
                            let _ = self
                                .retry_installation_write(
                                    component,
                                    d,
                                    descriptor,
                                    "/install/reboot",
                                    &body,
                                    deadline,
                                )
                                .await?;
                            self.test_hold("hold-robot-after-reboot", &work.id).await?;
                        }
                    }
                    return Ok(());
                }
                Err(failed) => {
                    let (message, phase) = match failed {
                        ssh::SshFailure::Integrity => (
                            "Robot rescue host key did not pass integrity verification",
                            None,
                        ),
                        ssh::SshFailure::Unavailable => ("Robot rescue was unreachable", None),
                        ssh::SshFailure::Installation => {
                            ("Robot installation did not pass read-back", None)
                        }
                        ssh::SshFailure::Phase(phase) => {
                            ("Robot installation script failed", Some(phase))
                        }
                        ssh::SshFailure::Clock => {
                            ("Robot rescue clock disagrees with the database", None)
                        }
                    };
                    alarm(message, phase);
                }
            }
        }
        let (step, attempt) = if work.attempt < 2 {
            ("installing", work.attempt + 1)
        } else {
            ("cancelling", work.attempt)
        };
        self.advance_installation(component, work, step, attempt, &[])
            .await?;
        Ok(())
    }

    /// RSC-47/OPS-52: preserve the witnessed start while direct server reads are paced.
    async fn record_installation_start(
        &self,
        component: &Component,
        work: &Installation,
    ) -> Result<Option<DateTime<Utc>>> {
        self.transaction(component, |tx| {
            let (id, attempt) = (work.id.clone(), work.attempt);
            Box::pin(async move {
                let rows = tx.rows(
                    "UPDATE provisiond.operations SET installation_pins=jsonb_build_object(
                        'pins',installation_pins,'started_at',clock_timestamp()::text)
                     WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL
                       AND installation_step='restarting' AND installation_attempt=$2
                       AND jsonb_typeof(installation_pins)='array' AND NOT restore_markers_untrusted
                       AND installation_request IS NOT NULL
                       AND (request_summary->>'ready_by')::timestamptz>clock_timestamp()
                     RETURNING installation_pins->>'started_at'",
                    &[&id,&attempt],
                ).await?;
                rows.first().map(|row| parse_pg_time(row.get(0))).transpose()
            })
        }).await
    }

    async fn settle_started(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        work: &Installation,
        started_at: DateTime<Utc>,
    ) -> Result<()> {
        let mut body = work.body(descriptor["account"].as_str().context("account")?);
        body["resolution"] = json!(true);
        // The machine's state is as old as this read, not as the start.
        let observed_at = self.installation_clock(component).await?;
        let Ok(machine) = self
            .reconciliation_call(component, d, descriptor, "/get", &body)
            .await?
        else {
            return Ok(());
        };
        if machine["present"] != true || machine["state"] != "running" {
            return Ok(());
        }
        let earliest_date = self
            .reconciliation_call(component, d, descriptor, "/constraints", &body)
            .await?
            .ok()
            .and_then(|v| v["earliest_cancellation_date"].as_str().map(str::to_owned));
        let resolution = Resolution {
            id: work.id.clone(),
            tenant: work.tenant.clone(),
            verb: "observed".into(),
            resolver: "engine".into(),
            automatic: true,
            evidence: json!({"source":"auction_transactions","installation_attempt":work.attempt,
                "started_at":started_at.to_rfc3339()}),
            machine,
            earliest_date,
            observed_at,
        };
        self.transaction(component, |tx| {
            let resolution = resolution.clone();
            Box::pin(async move { tx.resolve(&resolution).await })
        })
        .await?;
        Ok(())
    }

    /// OPS-52: repeat a certain non-send inside the step's time bound. The provider's own refusal
    /// gets three requests: the account's allowance of resets serves every server on it. Each
    /// request has the driver's own bound, and its outcome is always recorded.
    async fn retry_installation_write(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
        deadline: Deadline,
    ) -> Result<bool> {
        let step = match path {
            "/install/end" | "/install/reboot" => "restarting",
            _ => "installing",
        };
        let mut refusals = 0;
        while Deadline::now() < deadline {
            let Err(error) = self
                .robot_installation_write(component, d, descriptor, path, body, step)
                .await?
            else {
                return Ok(true);
            };
            let unsent = error.0["details"]["never_sent"] == true;
            if !unsent {
                refusals += 1;
            }
            // The store withdrew the licence: this step is over.
            let withdrawn = unsent && error.0["details"]["reason"] == "state";
            if withdrawn
                || refusals == 3
                || !provider::robot::installation_refused(&error)
                || Deadline::now() + POLL >= deadline
            {
                break;
            }
            sleep(POLL).await;
        }
        Ok(false)
    }

    async fn advance_installation(
        &self,
        component: &Component,
        work: &Installation,
        step: &str,
        attempt: i32,
        pins: &[ssh::Pin],
    ) -> Result<bool> {
        let (id, tenant, prior, next, server) = (
            work.id.clone(),
            work.tenant.clone(),
            work.step.clone(),
            step.to_owned(),
            work.server.clone(),
        );
        let previous = work.attempt;
        let pins = serde_json::to_string(pins)?;
        self.transaction(component, |tx| {
            let (id, tenant, prior, next, server, pins) = (id.clone(),tenant.clone(),prior.clone(),next.clone(),server.clone(),pins.clone());
            Box::pin(async move {
                crate::ledger::serialize(tx,&[&tenant]).await?;
                Ok(!tx.rows(
                    "UPDATE provisiond.operations o SET installation_step=$5,installation_attempt=$6,
                       installation_pins=$7::text::jsonb,installation_step_at=clock_timestamp(),
                       resolution_attempted_at=NULL,
                       revision=revision+1,updated_at=clock_timestamp()
                     WHERE id=$1::text::uuid AND kind='create' AND status='needs_reconciliation'
                       AND resolution IS NULL AND installation_step=$2 AND installation_attempt=$3
                       AND request_summary->>'external_id'=$4
                       AND ($5='cancelling' OR (installation_request IS NOT NULL
                           AND NOT restore_markers_untrusted AND (request_summary->>'ready_by')::timestamptz>clock_timestamp()
                           AND EXISTS(SELECT 1 FROM provisiond.commitments WHERE id=o.commitment_id AND state='open')))
                     RETURNING id",
                    &[&id,&prior,&previous,&server,&next,&attempt,&pins],
                ).await?.is_empty())
            })
        }).await
    }

    async fn installation_clock(&self, component: &Component) -> Result<DateTime<Utc>> {
        self.transaction(component, |tx| {
            Box::pin(async move {
                parse_pg_time(tx.rows("SELECT clock_timestamp()::text", &[]).await?[0].get(0))
            })
        })
        .await
    }

    async fn install_in_rescue(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        work: &Installation,
        address: SocketAddr,
    ) -> Result<std::result::Result<Vec<ssh::Pin>, ssh::SshFailure>> {
        let rescue_seconds = descriptor["rescue_seconds"]
            .as_u64()
            .context("rescue bound")?;
        let install_seconds = descriptor["installation_seconds"]
            .as_u64()
            .context("installation bound")?;
        let account = descriptor["account"].as_str().context("account")?;
        let mut body = work.body(account);
        body["installation_attempt"] = json!(work.attempt);
        let start = Deadline::now();
        let rescue_deadline = work.deadline(rescue_seconds);
        // The baseline is read-only. Repeat failed reads without spending an attempt.
        let baseline = loop {
            match self
                .reconciliation_call(component, d, descriptor, "/install/last", &body)
                .await?
            {
                Ok(baseline) => break baseline,
                Err(_) if Deadline::now() + POLL >= rescue_deadline => {
                    return Ok(Err(ssh::SshFailure::Unavailable));
                }
                Err(_) => sleep(POLL).await,
            }
        };
        let key = ssh::Key::new()?;
        body["public_key"] = json!(key.public);
        body["key_fingerprint"] = json!(key.fingerprint);
        body["key_name"] = json!(format!("rescue-{}-{}", work.id, uuid::Uuid::new_v4()));
        for path in [
            "/install/key",
            "/install/clear",
            "/install/activate",
            "/install/reset",
        ] {
            if !self
                .retry_installation_write(component, d, descriptor, path, &body, rescue_deadline)
                .await?
            {
                // PRV-18: an ambiguous activation/reset may still have left the next boot armed.
                if matches!(path, "/install/activate" | "/install/reset")
                    && Deadline::now() < rescue_deadline
                {
                    let _ = self
                        .robot_installation_write(
                            component,
                            d,
                            descriptor,
                            "/install/clear",
                            &body,
                            "installing",
                        )
                        .await?;
                }
                return Ok(Err(ssh::SshFailure::Unavailable));
            }
        }
        let pins: Vec<ssh::Pin> = loop {
            if Deadline::now() >= rescue_deadline {
                return Ok(Err(ssh::SshFailure::Integrity));
            }
            if let Ok(last) = self
                .reconciliation_call(component, d, descriptor, "/install/last", &body)
                .await?
                && last["boot_time"].is_string()
                && last["boot_time"] != baseline["boot_time"]
                && let Some(pins) = last["pins"].as_array().filter(|pins| !pins.is_empty())
            {
                break serde_json::from_value(json!(pins))?;
            }
            sleep(POLL).await;
        };
        let user = if cfg!(feature = "store-test-hooks") {
            descriptor["fixture_ssh_user"]
                .as_str()
                .context("Robot fixture SSH user")?
        } else {
            "root"
        };
        let mut rescue = loop {
            if Deadline::now() >= rescue_deadline {
                return Ok(Err(ssh::SshFailure::Unavailable));
            }
            let external = component.external(crate::store::ExternalKind::Rescue)?;
            let login = ssh::Rescue::login(address, &pins, &key, user, rescue_deadline).await;
            drop(external);
            match login {
                Ok(rescue) => break rescue,
                Err(ssh::SshFailure::Unavailable) => sleep(POLL).await,
                Err(failed) => return Ok(Err(failed)),
            }
        };
        let remaining = work.seconds_left.map_or(install_seconds, |left| {
            (left.max(0) as u64)
                .saturating_sub(start.elapsed().as_secs())
                .min(install_seconds)
        });
        let deadline = Deadline::now() + Duration::from_secs(remaining);
        let external = component.external(crate::store::ExternalKind::Rescue)?;
        let remote = rescue.clock(deadline).await;
        drop(external);
        let clock = self.transaction(component, |tx| {
            let (id, attempt) = (work.id.clone(), work.attempt);
            Box::pin(async move {
                let rows = tx.rows(
                    "SELECT clock_timestamp()::text FROM provisiond.operations o
                     WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL
                         AND installation_step='installing' AND installation_attempt=$2
                         AND installation_request IS NOT NULL
                         AND (request_summary->>'ready_by')::timestamptz>clock_timestamp()
                         AND EXISTS(SELECT 1 FROM provisiond.commitments c WHERE c.id=o.commitment_id AND state='open')",
                    &[&id,&attempt],
                ).await?;
                rows.first().map(|row| parse_pg_time(row.get(0))).transpose()
            })
        }).await?;
        let Some(now) = clock else {
            return Ok(Err(ssh::SshFailure::Unavailable));
        };
        if !remote.is_ok_and(|remote| remote.abs_diff(now.timestamp()) <= 10) {
            return Ok(Err(ssh::SshFailure::Clock));
        }
        let external = component.external(crate::store::ExternalKind::Rescue)?;
        let installed = rescue
            .install(
                &work.request,
                &work.id,
                Duration::from_secs(remaining),
                deadline,
            )
            .await;
        drop(external);
        Ok(installed.map(|()| pins))
    }

    async fn cancel_unattached(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        work: &Installation,
        body: &Value,
    ) -> Result<()> {
        let mut get = body.clone();
        get["resolution"] = json!(true);
        let got = self
            .reconciliation_call(component, d, descriptor, "/get", &get)
            .await?;
        if matches!(got, Ok(Value::Null)) {
            crate::alarm::over("provider_installation_cancellation_unresolved", &work.id);
            let resolution = Resolution {
                id: work.id.clone(),
                tenant: work.tenant.clone(),
                verb: "absent".into(),
                resolver: "engine".into(),
                automatic: true,
                // A matched delivered Robot server incurs its first hourly unit.
                evidence: json!({"source":"auction_transactions","direct_absence":true,"first_unit_charged":true}),
                machine: Value::Null,
                earliest_date: None,
                observed_at: self.installation_clock(component).await?,
            };
            self.transaction(component, |tx| {
                let resolution = resolution.clone();
                Box::pin(async move { tx.resolve(&resolution).await })
            })
            .await?;
            return Ok(());
        }
        let name = "provider_installation_cancellation_unresolved";
        if work.age >= descriptor["visibility_seconds"].as_i64().unwrap_or(1)
            && crate::alarm::open(name, &work.id)
        {
            crate::alarm::named_alarm(
                "engine",
                name,
                &work.id,
                "Robot cancellation still needs direct confirmation of absence",
                &json!({"operation":work.id,"provider_account":body["account"],"external_id":work.server}),
            );
        }
        // /get validates both the purchased number and main address before any licence.
        if work.cancel_sent
            || !got.is_ok_and(|server| server["present"] == true && server["cancelled"] == false)
        {
            return Ok(());
        }
        let Ok(constraints) = self
            .reconciliation_call(component, d, descriptor, "/constraints", body)
            .await?
        else {
            return Ok(());
        };
        let Some(day) = constraints["earliest_cancellation_day"].as_str() else {
            return Ok(());
        };
        let today = self
            .transaction(component, |tx| {
                Box::pin(async move {
                    Ok(tx
                        .rows(
                            "SELECT (clock_timestamp() AT TIME ZONE 'Europe/Berlin')::date::text",
                            &[],
                        )
                        .await?[0]
                        .get::<_, String>(0))
                })
            })
            .await?;
        let mut cancel = body.clone();
        cancel["offer_day"] = json!(if day <= today.as_str() { "now" } else { day });
        cancel["installation_attempt"] = json!(work.attempt);
        self.test_hold("hold-robot-cancelling", &work.id).await?;
        let reply = self
            .robot_installation_write(
                component,
                d,
                descriptor,
                "/install/cancel",
                &cancel,
                "cancelling",
            )
            .await?;
        if let Ok(reply) = reply
            && let Some(date) = reply["effective_cancellation_date"].as_str()
            && self
                .transaction(component, |tx| {
                    let date = date.to_owned();
                    Box::pin(async move {
                        Ok(tx.rows(
                        "SELECT ($1::text::timestamptz AT TIME ZONE 'Europe/Berlin')::date >
                            (clock_timestamp() AT TIME ZONE 'Europe/Berlin')::date",
                        &[&date],
                    ).await?[0].get::<_, bool>(0))
                    })
                })
                .await?
        {
            crate::alarm::named_alarm(
                "engine",
                "provider_installation_cancellation_scheduled",
                &work.id,
                "Robot scheduled the unattached server's cancellation",
                &json!({"operation":work.id,"provider_account":body["account"],"effective_cancellation_date":reply["effective_cancellation_date"]}),
            );
        }
        Ok(())
    }
}
