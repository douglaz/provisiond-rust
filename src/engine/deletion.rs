//! OPS-41/42/45, PRV-29/36: one immediate-destroy attempt, never a retry loop.
use super::*;
use crate::wire::{Error, Reason};
impl Engine {
    /// LDG-13/16/64: the exhaustion sweep, then the sweep at an outage's bound. A currency with a rate
    /// has only the first and one without has only the second. Then the machines at their traffic bound,
    /// which neither rate nor money changes (D-153). Each machine is routed in its own
    /// transaction.
    pub async fn route_cancellations(&self) -> Result<()> {
        self.route_suspended_tenants().await?;
        self.route_exhausted_machines().await?;
        self.route_outage_bound().await?;
        self.route_traffic_bound().await
    }
    async fn route_outage_bound(&self) -> Result<()> {
        self.route_bound("outage_bound", "deadline", "rate_outage_bound")
            .await
    }
    async fn route_traffic_bound(&self) -> Result<()> {
        self.route_bound("traffic_bound", "traffic_observed_at", "traffic_allowance")
            .await
    }
    /// The machines of one bound's view, each cancelled once with the bound's reason.
    pub(super) async fn route_bound(
        &self,
        bound: &'static str,
        order: &'static str,
        reason: &'static str,
    ) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let reached = self
            .transaction(&component, move |tx| {
                Box::pin(async move {
                    let rows = tx
                        .rows(
                            &format!(
                                "SELECT machine_id::text,tenant_id FROM provisiond.{bound}_machines
                                 ORDER BY {order},machine_id"
                            ),
                            &[],
                        )
                        .await?;
                    Ok(rows
                        .iter()
                        .map(|row| (row.get(0), row.get(1)))
                        .collect::<Vec<(String, String)>>())
                })
            })
            .await?;
        for (machine, tenant) in &reached {
            let (id, owner) = (machine.clone(), tenant.clone());
            let routing = self.transaction(&component, move |tx| {
                let (machine, tenant) = (id.clone(), owner.clone());
                Box::pin(async move { tx.route_bound(&machine, &tenant, bound, reason).await })
            });
            let routing = async { Ok((routing.await?, true)) };
            let routed = self.subject(&component, bound, machine, routing).await?;
            if routed == Some(true) {
                component
                    .trace(json!({"event":format!("{bound}_machine_routed"),"machine":machine}));
            }
        }
        self.subjects_left(&component, bound, |id| {
            reached.iter().any(|(machine, _)| machine == id)
        })
        .await
    }
    async fn route_exhausted_machines(&self) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let exhausted = self
            .transaction(&component, |tx| {
                Box::pin(async move {
                    let rows = tx
                        .rows(
                            "SELECT machine_id::text,tenant_id FROM provisiond.exhausted_machines
                             ORDER BY runway_until,machine_id",
                            &[],
                        )
                        .await?;
                    Ok(rows
                        .iter()
                        .map(|row| (row.get(0), row.get(1)))
                        .collect::<Vec<(String, String)>>())
                })
            })
            .await?;
        for (machine, tenant) in &exhausted {
            let (id, owner) = (machine.clone(), tenant.clone());
            let routing = self.transaction(&component, move |tx| {
                let (machine, tenant) = (id.clone(), owner.clone());
                Box::pin(async move { tx.route_exhausted(&machine, &tenant).await })
            });
            let routing = async { Ok((routing.await?, true)) };
            let routed = self
                .subject(&component, "exhausted", machine, routing)
                .await?;
            if let Some(event) = routed.flatten() {
                component.trace(json!({"event":event,"machine":machine}));
            }
        }
        self.subjects_left(&component, "exhausted", |id| {
            exhausted.iter().any(|(machine, _)| machine == id)
        })
        .await
    }
    pub(super) async fn run_delete(
        &self,
        c: &Claim,
        component: &Component,
        e: &Execution,
        d: &Dispatcher,
    ) -> Result<Option<Outcome>> {
        self.order_step(c, component, e, 101).await?;
        // OPS-2/23, WIR-22: repeat caller validation before decision/fence,
        // capability, marker or dispatch. System cleanup and operator retries
        // never had a customer acknowledgment to repeat.
        let data=self.preflight_value(c,component,e,"delete_target","SELECT jsonb_build_object('account',o.provider_account,'external_id',m.external_id,'machine_id',m.id,'machine_account',m.provider_account,'request',o.request,'requested_by',o.requested_by,'summary',o.request_summary,'correlator',m.correlator_value,'traffic',EXISTS(SELECT 1 FROM provisiond.episodes e WHERE e.id=o.episode_id AND e.reasons ? 'traffic_allowance'))::text FROM provisiond.operations o LEFT JOIN provisiond.machines m ON m.id=o.machine_id AND m.tenant_id=o.tenant_id WHERE o.id::text=$1",&[&c.id]).await?;
        if data["requested_by"] == "caller" {
            let mut bad = crate::wire::unknown(&data["request"], &["acknowledge_destruction"]);
            if data["request"]["acknowledge_destruction"] != true {
                bad.push("/acknowledge_destruction".into());
            }
            crate::wire::least(bad)?;
        }
        let summary = &data["summary"];
        if data["machine_id"].is_null()
            || data["account"] != data["machine_account"]
            || summary["kind"] != "delete"
            || summary["machine_id"] != data["machine_id"]
            || summary["provider_account"] != data["account"]
            || summary["external_id"] != data["external_id"]
            || !data["external_id"].as_str().is_some_and(|id| {
                !id.is_empty()
                    && id.len() <= 128
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"._-:".contains(&b))
            })
        {
            return Err(Error::conflicting(
                Reason::IncompleteRecord,
                "incomplete delete record",
                true,
            )
            .into());
        }
        let account = data["account"].as_str().context("delete account")?;
        let descriptor = d.catalog.get(account).context("delete descriptor")?;
        // D-153: a disk is destroyed for its traffic only on a counter that was read just now.
        let mut counter = None;
        if data["traffic"] == true {
            let get = json!({"account":account,"operation":c.id,"external_id":data["external_id"]});
            let read = self
                .credential_read(component, d, descriptor, "/get", &get, e.into())
                .await?;
            counter = read
                .ok()
                .filter(|machine| machine["correlator"] == data["correlator"])
                .and_then(|machine| machine["traffic_bytes"].as_i64())
                .map(|bytes| (bytes, chrono::Utc::now()));
        }
        let claim = c.clone();
        let decision = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let c = claim.clone();
                    Box::pin(async move { tx.delete_decision(&c, counter).await })
                },
                Some(&e.stopped),
                None,
            )
            .await?;
        component.trace(json!({"event":"delete_decision","operation":c.id,"decision":decision}));
        if decision == "finished" || decision == "deferred" || decision == "no_rate" {
            return Ok(None);
        }
        if !crate::pricing::has(descriptor, "delete_machine") {
            return Err(Error::new(
                "unsupported",
                "deletion unavailable",
                false,
                json!({"provider_account":account,"capability":"delete_machine"}),
            )
            .into());
        }
        self.order_step(c, component, e, 102).await?;
        let claim = c.clone();
        let licensed = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let c = claim.clone();
                    Box::pin(async move { tx.license_delete(&c).await })
                },
                Some(&e.stopped),
                None,
            )
            .await?;
        if !licensed {
            return Ok(None);
        }
        component.trace(
            json!({"event":"delete_marker_acknowledged","operation":c.id,"claim_number":c.number}),
        );
        self.order_step(c, component, e, 103).await?;
        let machine = data["machine_id"].as_str().context("delete machine")?;
        e.exit_read
            .set(self.begin_exit_read(machine))
            .expect("one read in an execution");
        if crate::pricing::pay_first(descriptor) {
            return Ok(Some(
                self.run_pay_first_delete(c, component, e, d, &data).await?,
            ));
        }
        let result = self
            .credential_mutation(
                c,
                component,
                d,
                "/delete",
                &json!({"account":account,"operation":c.id,"external_id":data["external_id"],
                    "correlator":data["correlator"]}),
                e,
            )
            .await?;
        let observed_at = chrono::Utc::now();
        let outcome = delete_outcome(descriptor, result, observed_at)?;
        if matches!(outcome, Outcome::DeleteGone { .. }) {
            self.test_hold("hold-gone-write", &c.id).await?;
        } else if matches!(outcome, Outcome::DeleteScheduled { .. }) {
            self.test_hold("hold-scheduled-delete", &c.id).await?;
        }
        Ok(Some(outcome))
    }
}

fn delete_outcome(
    descriptor: &Value,
    result: Value,
    observed_at: chrono::DateTime<chrono::Utc>,
) -> std::result::Result<Outcome, Error> {
    if result["effective_cancellation_date"].is_string() {
        if descriptor["kind"] == crate::terms::ROBOT {
            return Ok(Outcome::DeleteScheduled {
                gone: result["gone"] == true,
                dates: result,
                observed_at,
            });
        }
    } else if result["gone"] == true {
        return Ok(Outcome::DeleteGone { observed_at });
    }
    Err(Error::new(
        "provider",
        "delete outcome requires non-mutating evidence",
        false,
        json!({"accepted":if result["accepted"]==true{json!(true)}else{Value::Null},"attempted":"delete_machine"}),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prv13_only_robot_can_settle_a_dated_delete() {
        let reply = json!({"accepted":true,"gone":true,"effective_cancellation_date":"2026-12-01T00:00:00Z"});
        let at = chrono::Utc::now();
        assert!(delete_outcome(&json!({"kind":"local_simulator"}), reply.clone(), at).is_err());
        assert!(matches!(
            delete_outcome(&json!({"kind":crate::terms::ROBOT}), reply, at),
            Ok(Outcome::DeleteScheduled { gone: true, .. })
        ));
    }
}
