//! D-137, OVR-18: one account, machine, operation or currency whose data cannot be processed holds
//! up nothing for the others. Every loop over such subjects works on each of them through
//! `subject`, which decides what may be passed over and keeps it visible.
use super::*;

/// The alarm's name. Its open episodes are the record of what is passed over now.
const SKIPPED: &str = "subject_skipped";

/// OPS-49: the store or the guard could not do its work. Nothing follows about the data, and the
/// same transaction may succeed later.
pub(super) fn store_fault(error: &anyhow::Error) -> bool {
    crate::store::is_fault(error) || crate::ledger::guard_fault(error)
}

/// Whether the error is about one subject's data. A superseded generation, a lost lock, a COMMIT
/// without its reply and a store that stayed unavailable are not: they end the engine (OPS-47/49/50).
pub(super) fn data_error(error: &anyhow::Error) -> bool {
    !error.is::<FatalEngine>() && !error.is::<ExecutionStopped>() && !store_fault(error)
}

/// What the operator is told. A server's message can repeat stored text, so its code stands for it.
fn reason(error: &anyhow::Error) -> String {
    if let Some(code) = crate::store::sqlstate(error) {
        return format!("SQLSTATE {code}");
    }
    match error.downcast_ref::<crate::wire::Error>() {
        Some(error) => error.0["message"].as_str().unwrap_or_default().to_owned(),
        None => error.to_string(),
    }
}

impl Engine {
    /// What an earlier process passed over stays open until it works in this one.
    pub(super) async fn load_skipped(&self) -> Result<()> {
        let open = self
            .transaction(&self.component(), |tx| {
                Box::pin(async move {
                    let sql = "SELECT subject FROM provisiond.alarm_episodes
                        WHERE name=$1 AND NOT details ? 'ended'";
                    let rows = tx.rows(sql, &[&SKIPPED]).await?;
                    Ok(rows.iter().map(|row| row.get(0)).collect())
                })
            })
            .await?;
        *self.skipped.lock().expect("skipped subjects") = open;
        Ok(())
    }
    /// One subject's work in one pass. `work` also says whether it did what it is there for: only
    /// that ends an open episode, and a pass that merely found nothing to do does not. `None`: the
    /// subject is passed over, and its caller tries it again on the next pass.
    pub(super) fn subject<'a, T: Send + 'a>(
        &'a self,
        component: &'a Component,
        pass: &'static str,
        id: &'a str,
        work: impl Future<Output = Result<(T, bool)>> + Send + 'a,
    ) -> BoxFuture<'a, Result<Option<T>>> {
        Box::pin(async move {
            let error = match work.await {
                Ok((value, worked)) => {
                    if worked {
                        self.subjects_left(component, pass, |open| open != id)
                            .await?;
                    }
                    return Ok(Some(value));
                }
                Err(error) => error,
            };
            if !data_error(&error) || self.database.ensure_new_work().is_err() {
                return Err(error);
            }
            component.trace(json!({"event":SKIPPED,"pass":pass,"subject":id,
            "error":format!("{error:#}")}));
            let key = format!("{pass}/{id}");
            let details = json!({"pass":pass,"subject":id,"error":reason(&error)}).to_string();
            let subject = key.clone();
            // Written each time, so that no other writer of the table can lose an open condition.
            self.transaction(component, move |tx| {
            let (subject, details) = (subject.clone(), details.clone());
            Box::pin(async move {
                tx.rows(
                    "INSERT INTO provisiond.alarm_episodes AS e(name,subject,details)
                     VALUES($1,$2,$3::text::jsonb) ON CONFLICT(name,subject) DO UPDATE
                     SET details=EXCLUDED.details WHERE e.details IS DISTINCT FROM EXCLUDED.details",
                    &[&SKIPPED, &subject, &details],
                )
                .await?;
                Ok(())
            })
        })
        .await?;
            self.skipped.lock().expect("skipped subjects").insert(key);
            Ok(None)
        })
    }
    /// End the open episodes of this pass whose subject is not `present` any more. The alarm pass
    /// writes a line that is still owed and removes the row.
    pub(super) async fn subjects_left(
        &self,
        component: &Component,
        pass: &'static str,
        present: impl Fn(&str) -> bool,
    ) -> Result<()> {
        let ended: Vec<String> = {
            let skipped = self.skipped.lock().expect("skipped subjects");
            let of_pass = |key: &&String| {
                key.strip_prefix(pass)
                    .and_then(|rest| rest.strip_prefix('/'))
                    .is_some_and(|id| !present(id))
            };
            skipped.iter().filter(of_pass).cloned().collect()
        };
        if ended.is_empty() {
            return Ok(());
        }
        let subjects = ended.clone();
        self.transaction(component, move |tx| {
            let subjects = subjects.clone();
            Box::pin(async move {
                tx.rows(
                    "UPDATE provisiond.alarm_episodes SET details=details||'{\"ended\":true}'
                     WHERE name=$1 AND subject=ANY($2)",
                    &[&SKIPPED, &subjects],
                )
                .await?;
                Ok(())
            })
        })
        .await?;
        let mut skipped = self.skipped.lock().expect("skipped subjects");
        skipped.retain(|key| !ended.contains(key));
        Ok(())
    }
}
