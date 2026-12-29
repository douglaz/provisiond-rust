//! LDG-37/38, OVR-17: the periodic meter pass. The rules belong to `ledger::meter`; this module
//! decides when each machine's next increment is due and runs it in the engine process.
use super::*;

/// LDG-38/74: a provider read that can find a machine gone, from before it is sent until its owner
/// drops it: after the gone-write commits, or when the read ends with nothing to record.
#[derive(Debug)]
pub(super) struct ExitRead {
    machine: String,
    began: chrono::DateTime<chrono::Utc>,
}

/// The longest sleep between two passes, so that a new machine is noticed.
const LONGEST_WAIT: Duration = Duration::from_secs(1);

impl Engine {
    /// LDG-38/74: a reading that shows a machine gone stops its meter at the reading's instant, but is
    /// written later. Until then no tick may charge past the instant this returns with, so the stop
    /// can never be behind the mark. It lives in this process because the reading does: a restart
    /// loses both, and the next reading is the observation.
    pub(super) fn begin_exit_read(&self, machine: &str) -> Arc<ExitRead> {
        let mut reads = self.exit_reads.lock().expect("exit reads");
        let read = Arc::new(ExitRead {
            machine: machine.to_owned(),
            began: chrono::Utc::now(),
        });
        reads.retain(|read| read.strong_count() > 0);
        reads.push(Arc::downgrade(&read));
        read
    }
    /// The latest instant a tick may charge to now. A read that begins after this call observes later
    /// than the instant returned, and both are taken from this process's clock.
    pub(super) fn meter_ceiling(&self, machine: &str) -> chrono::DateTime<chrono::Utc> {
        let reads = self.exit_reads.lock().expect("exit reads");
        reads
            .iter()
            .filter_map(std::sync::Weak::upgrade)
            .filter(|read| read.machine == machine)
            .map(|read| read.began)
            .fold(chrono::Utc::now(), std::cmp::min)
    }
    /// Charge every machine whose increment is due, each in its own transaction, so one tenant's
    /// lock or one machine's stopped meter delays no other charge. What is due is read from the
    /// stored marks: a restart neither repeats nor skips an increment. A machine far behind gets one
    /// part a pass, so it delays no other (D-161). Returns how long the pass may sleep.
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
        let (mut tried, mut charged, mut behind) = (0, 0, false);
        for (id, tenant, _) in due {
            self.database.ensure_new_work()?;
            let (machine, tenant) = (id.clone(), tenant.clone());
            let ceiling = self.meter_ceiling(&machine);
            let tick = self.transaction(&component, move |tx| {
                let (machine, tenant) = (machine.clone(), tenant.clone());
                Box::pin(async move { tx.meter_tick(&machine, &tenant, ceiling).await })
            });
            let tick = async { Ok((tick.await?, true)) };
            let ticked = self.subject(&component, "metering", id, tick).await?;
            charged += usize::from(ticked.is_some());
            behind |= ticked == Some(true);
            tried += 1;
        }
        self.subjects_left(&component, "metering", |id| {
            scheduled.iter().any(|(machine, ..)| machine == id)
        })
        .await?;
        if charged > 0 {
            component.trace(json!({"event":"meter_pass_complete","machines":charged}));
        }
        if behind {
            return Ok(Duration::ZERO);
        }
        let next = scheduled.get(tried).map(|(.., wait)| *wait as u64);
        Ok(next.map_or(LONGEST_WAIT, |wait| {
            Duration::from_millis(wait).min(LONGEST_WAIT)
        }))
    }
}
