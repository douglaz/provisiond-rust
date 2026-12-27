//! OPS-15/21: the execution of a create without a provider, for the store cases. No released program
//! has it: the feature that builds the test clients builds it too.
use super::*;

impl Engine {
    /// Cancellable simulator entry using the worker's own component ownership.
    pub async fn execute_simulator(
        self: &Arc<Self>,
        id: &str,
        outcome: Option<Outcome>,
    ) -> Result<()> {
        self.observe_lock().await?;
        self.database.ensure_new_work()?;
        let execution = Arc::new(Execution::default());
        let (claim, component, returned_outcome) = {
            let mut workers = self.workers.lock().expect("workers");
            let w = workers.get_mut(id).context("worker not found")?;
            ensure!(
                w.execution.is_none() && w.record.is_none(),
                "worker already executing or recording"
            );
            ensure!(
                w.claim.kind == "create",
                "provider execution for this operation kind is not implemented; only create simulator execution is supported"
            );
            w.execution = Some(execution.clone());
            (w.claim.clone(), w.component.clone(), w.outcome.clone())
        };
        let engine = self.clone();
        let id = id.to_owned();
        self.process.submit(async move {
            let result = async {
                let c = claim.clone();
                engine
                    .transaction_stoppable(
                        &component,
                        &mut move |tx| {
                            let c = c.clone();
                            Box::pin(async move {
                                ensure!(
                                    tx.license_create(&c).await?,
                                    "create dispatch guard refused"
                                );
                                Ok(())
                            })
                        },
                        Some(&execution.stopped),
                        None,
                    )
                    .await?;
                engine.test_boundary("licensed_entry").await;
                // OPS-21: stop registration and actual step-9 entry arbitrate on
                // the same lock. A timestamp is not a live worker's position.
                let call = {
                    let workers = engine.workers.lock().expect("workers");
                    let worker = workers.get(&id).context("worker not found")?;
                    if execution.stopped.load(Ordering::Acquire)
                        && !crate::store::test_defect("licensing_stop")
                    {
                        return Err(ExecutionStopped.into());
                    }
                    ensure!(
                        worker.claim.number == claim.number
                            && worker.execution.as_ref().is_some_and(|e| Arc::ptr_eq(e, &execution)),
                        "execution replaced before provider entry"
                    );
                    let call = component.external(crate::store::ExternalKind::Provider)?;
                    execution.dispatched.store(true, Ordering::Release);
                    component.trace(
                        json!({"event":"simulator_accepted","operation":id,"claim_number":claim.number,"simulator":true}),
                    );
                    call
                };
                let returned = if let Some(outcome) = outcome {
                    // The simulated verified result is already in hand. Stops
                    // after this boundary cannot replace it with a cut-off.
                    engine.test_boundary("outcome_publication").await;
                    Some(outcome)
                } else {
                    while !execution.stopped.load(Ordering::Acquire) {
                        tokio::time::sleep(Duration::from_millis(1)).await;
                    }
                    None
                };
                drop(call);
                anyhow::Ok(returned)
            }
            .await;
            match result {
                Ok(Some(outcome)) => {
                    if crate::store::test_defect("replacement_outcome") {
                        // Restore the operation-only publication defect for the control.
                        if let Some(w) = engine.workers.lock().expect("workers").get(&id) {
                            *w.outcome.lock().expect("outcome") = Some(outcome);
                        }
                    } else {
                        *returned_outcome.lock().expect("outcome") = Some(outcome);
                    }
                    component.trace(json!({"event":"execute_returned","operation":id,"claim_number":claim.number}));
                }
                Err(error) if error.downcast_ref::<ExecutionStopped>().is_none() => {
                    engine.database.fatal(&format!(
                        "execution failed without an outcome for {id}: {error:#}"
                    ));
                }
                _ => {}
            }
            execution.done.store(true, Ordering::Release);
        })?;
        Ok(())
    }
}
