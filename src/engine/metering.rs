//! LDG-37/38, OVR-17: the periodic meter pass. The rules belong to `ledger::meter`; this module
//! decides when each machine's next increment is due and runs it in the engine process.
use super::*;

/// The longest sleep between two passes, so that a new machine is noticed.
const LONGEST_WAIT: Duration = Duration::from_secs(1);

impl Engine {
    /// Charge every machine whose increment is due, each in its own transaction, so one tenant's
    /// lock or one machine's stopped meter delays no other charge. What is due is read from the
    /// stored marks: a restart neither repeats nor skips an increment. Returns how long the pass
    /// may sleep.
    pub async fn meter_machines(&self) -> Result<Duration> {
        self.database.ensure_new_work()?;
        self.test_hold("hold-meter", "meter").await?;
        // STO-55: the write checkout set aside for the meter (entry::ENGINE_PERIODIC).
        let component = self.database.periodic_component();
        let scheduled = self
            .transaction(&component, |tx| {
                Box::pin(async move {
                    let rows = tx
                        .rows(
                            // LDG-37: a late meter opens its alarm episode before it catches up,
                            // so a short lag is alarmed too. The alarm pass writes the line.
                            "WITH late AS (INSERT INTO provisiond.alarm_episodes(name,subject,details)
                                SELECT 'meter_late',provider_account,details
                                FROM provisiond.meter_lateness
                                ON CONFLICT(name,subject) DO NOTHING)
                             SELECT machine_id::text,tenant_id,GREATEST(0,ceil(1000*
                                extract(epoch FROM due_at-transaction_timestamp())))::bigint
                             FROM provisiond.meter_schedule
                             WHERE due_at<=transaction_timestamp()+interval '1 second'
                             ORDER BY due_at,machine_id",
                            &[],
                        )
                        .await?;
                    Ok(rows
                        .iter()
                        .map(|row| (row.get(0), row.get(1), row.get(2)))
                        .collect::<Vec<(String, String, i64)>>())
                })
            })
            .await?;
        let due = scheduled.iter().take_while(|(.., wait)| *wait == 0);
        let mut charged = 0;
        for (machine, tenant, _) in due {
            self.database.ensure_new_work()?;
            let (machine, tenant) = (machine.clone(), tenant.clone());
            self.transaction(&component, move |tx| {
                let (machine, tenant) = (machine.clone(), tenant.clone());
                Box::pin(async move { tx.meter_tick(&machine, &tenant).await })
            })
            .await?;
            charged += 1;
        }
        if charged > 0 {
            component.trace(json!({"event":"meter_pass_complete","machines":charged}));
        }
        let next = scheduled.get(charged).map(|(.., wait)| *wait as u64);
        Ok(next.map_or(LONGEST_WAIT, |wait| {
            Duration::from_millis(wait).min(LONGEST_WAIT)
        }))
    }
}
