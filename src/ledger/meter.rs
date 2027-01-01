//! LDG-8/31/35/37/38/64/72, STO-37/45: the usage meter. One increment function serves the periodic
//! tick and the exit. It charges the time from the subject's mark to a stop boundary read under the
//! tenant's serialization, and moves the mark in the same transaction.
use super::Entry;
use crate::{
    pricing,
    store::{Transaction, parse_pg_time},
    wire::{Error, Reason},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Datelike, Utc};
use provisiond_guard_ffi::BigNat;
use serde_json::{Value, json};

/// LDG-35, OPS-49: the most increments that one transaction posts for one machine. Each takes about 5 ms on
/// a busy host and the tenant's lock is held for all of them, while whoever waits for it gives up after
/// 500 ms. This many take about a third of that (D-161).
const INCREMENTS: usize = 32;

/// A closing write met more increments than one transaction posts. It wrote nothing: the time up to
/// `stop` is charged first, in parts, and the write is then repeated (D-161).
#[derive(Clone, Debug)]
pub(crate) struct Behind {
    pub machine: String,
    pub tenant: String,
    pub stop: DateTime<Utc>,
}
impl std::fmt::Display for Behind {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "the meter of machine {} is behind", self.machine)
    }
}
impl std::error::Error for Behind {}

/// LDG-64, STO-37: a machine's `rate_outage` row that no return or stop has closed yet.
struct OpenOutage {
    id: String,
    from: DateTime<Utc>,
    /// STO-37: set on an open row only by the migration that added the column.
    ended: Option<DateTime<Utc>>,
}

impl Transaction {
    /// LDG-37/38: charge one machine up to now, or to the end of a scheduled cancellation. The
    /// state and the boundary are read under the lock that also orders the gone-write, so a tick
    /// that waited behind an exit finds the meter stopped. A reading that is not yet written is not
    /// in the store, so the caller gives the `ceiling` before it. It posts and enqueues nothing else.
    /// Returns whether time is left that the next transaction has to charge.
    pub(crate) async fn meter_tick(
        &mut self,
        machine: &str,
        tenant: &str,
        ceiling: DateTime<Utc>,
    ) -> Result<bool> {
        let now = self.rows("SELECT transaction_timestamp()::text", &[]);
        let now = parse_pg_time(now.await?[0].get(0))?.min(ceiling);
        self.meter_part(machine, tenant, now).await
    }
    /// One transaction's part of the time up to `now`, which the caller has read or been told.
    pub(crate) async fn meter_part(
        &mut self,
        machine: &str,
        tenant: &str,
        now: DateTime<Utc>,
    ) -> Result<bool> {
        ensure!(self.engine_fenced, "the meter requires a generation fence");
        super::serialize(self, &[tenant]).await?;
        let rows = self
            .rows(
                "SELECT state,effective_cancellation_date::text,
                    (SELECT charge_until::text FROM provisiond.runway_graces
                     WHERE machine_id=m.id AND closed_at IS NULL)
                 FROM provisiond.machines m WHERE id=$1::text::uuid AND meter_stopped_at IS NULL",
                &[&machine],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        let end = row
            .get::<_, Option<&str>>(1)
            .map(parse_pg_time)
            .transpose()?;
        let mut stop = exit_boundary(row.get(0), end, now);
        // D-181: in a runway grace the customer pays for no time after this instant.
        if let Some(last) = row.get::<_, Option<&str>>(2) {
            stop = stop.min(parse_pg_time(last)?);
        }
        self.meter_increment(machine, tenant, &stop, stop < now)
            .await
    }
    /// LDG-38/74: the last increments of a machine whose meter ends at `stop`. Its release commits with
    /// them, so nothing may be left for a later transaction: a longer gap is refused as `Behind`, and the
    /// engine charges it in parts first. The API's own transaction cannot, so its caller is asked to repeat
    /// it once the engine's meter has caught up.
    pub(crate) async fn meter_close(
        &mut self,
        machine: &str,
        tenant: &str,
        stop: &DateTime<Utc>,
    ) -> Result<()> {
        if !self.meter_increment(machine, tenant, stop, true).await? {
            return Ok(());
        }
        if self.engine_fenced {
            return Err(Behind {
                machine: machine.into(),
                tenant: tenant.into(),
                stop: *stop,
            }
            .into());
        }
        let message = "a machine's usage is still being charged; repeat this in a few seconds";
        Err(Error::conflicting(Reason::State, message, true).into())
    }
    /// LDG-31/38/64/72: close every increment between the mark and `stop`, split at UTC months, rate
    /// changes and outage edges. `ended` says that `stop` ends the machine's metering, so an outage
    /// still running there closes with it. Nothing at or before the mark is charged again. Returns
    /// whether it reached `INCREMENTS` first: the mark is then where the next transaction goes on.
    async fn meter_increment(
        &mut self,
        machine: &str,
        tenant: &str,
        stop: &DateTime<Utc>,
        ended: bool,
    ) -> Result<bool> {
        let stop = *stop;
        let row = self
            .rows(
                "SELECT m.native_terms::text,m.meter_quarantined,p.descriptor::text,
                    (SELECT max(high_water_mark)::text FROM provisiond.meter_totals
                     WHERE subject_kind='machine' AND subject_id=m.id),
                    (SELECT bool_or(credit_num<0 OR credit_num>=credit_den OR credit_den>='Infinity'
                        OR credit_num<>trunc(credit_num) OR credit_den<>trunc(credit_den))
                     FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=m.id)
                 FROM provisiond.machines m
                 JOIN provisiond.provider_accounts p ON p.account=m.provider_account
                 WHERE m.id=$1::text::uuid",
                &[&machine],
            )
            .await?
            .into_iter()
            .next()
            .context("metered machine")?;
        let terms: Value = row
            .get::<_, Option<&str>>(0)
            .map_or(Ok(Value::Null), serde_json::from_str)?;
        let mark = row
            .get::<_, Option<&str>>(3)
            .map(parse_pg_time)
            .transpose()?;
        let mut outage = self
            .rows(
                "SELECT id::text,absorbed_from::text,outage_ended_at::text FROM provisiond.operator_deficiencies
                 WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND cause='rate_outage'
                   AND absorbed_until IS NULL
                 FOR UPDATE /* LDG-64: orders this mark against the accepting write that closes the row */",
                &[&machine],
            )
            .await?
            .first()
            .map(|row| {
                anyhow::Ok(OpenOutage {
                    id: row.get(0),
                    from: parse_pg_time(row.get(1))?,
                    ended: row
                        .get::<_, Option<&str>>(2)
                        .map(parse_pg_time)
                        .transpose()?,
                })
            })
            .transpose()?;
        let mut quarantined: bool = row.get(1);
        if !quarantined && mark.is_none_or(|mark| stop > mark) {
            // LDG-38/72: state that cannot price the next increment stops this subject only. This is
            // the credit about to be spent, not the audit, which stays off the posting path.
            let reason = if terms.is_null() || mark.is_none() {
                Some("missing meter or pricing evidence")
            } else if row.get::<_, Option<bool>>(4) == Some(true) {
                Some("rounding credit out of range")
            } else {
                None
            };
            if let Some(reason) = reason {
                self.quarantine_meter(machine, reason).await?;
                quarantined = true;
            }
        }
        if quarantined {
            // LDG-72: preserve meter evidence; only an already-open outage may close.
            if let Some(outage) = outage {
                let currency = terms["offer"]["currency"]
                    .as_str()
                    .context("quarantined outage currency")?;
                let returned = self
                    .rate_return(currency, &outage.from)
                    .await?
                    .or(outage.ended)
                    .map(|at| mark.map_or(at, |mark| at.max(mark)))
                    .filter(|at| *at <= stop);
                if let Some(end) = returned.or(ended.then_some(stop)) {
                    self.close_outage(&outage, &terms, end).await?;
                }
            }
            return Ok(false);
        }
        let mut start = mark.context("billable machine must have a seed")?;
        if stop <= start {
            if ended && let Some(outage) = outage {
                self.close_outage(&outage, &terms, stop).await?;
            }
            return Ok(false);
        }
        // LDG-64, STO-37: a row of an ended outage is not this outage's row. It closes at its own end,
        // also where the history that showed the return is gone.
        if let Some(ended) = outage.as_ref().and_then(|outage| outage.ended)
            && ended <= stop
            && let Some(outage) = outage.take()
        {
            self.close_outage(&outage, &terms, ended.max(start)).await?;
        }
        let descriptor: Value = serde_json::from_str(row.get(2))?;
        let offer = &terms["offer"];
        let currency = offer["currency"].as_str().context("currency")?;
        let mut posted = 0;
        while start < stop {
            if posted == INCREMENTS {
                return Ok(true);
            }
            posted += 1;
            let (year, month) = if start.month() == 12 {
                (start.year() + 1, 1)
            } else {
                (start.year(), start.month() + 1)
            };
            let month_end = chrono::NaiveDate::from_ymd_opt(year, month, 1)
                .context("month boundary")?
                .and_hms_opt(0, 0, 0)
                .context("month start")?
                .and_utc();
            // LDG-4: a BTC leg prices at its accepted unit identity. It reads no
            // exchange-rate observation and opens no rate outage.
            let (rate, next) = if currency == "BTC" && pricing::btc_identity(&terms["rate"]) {
                (Some(terms["rate"].clone()), None)
            } else {
                let history=self.rows("SELECT value::text,available FROM provisiond.rate_at($1,$2::text::timestamptz)",&[&currency,&start.to_rfc3339()]).await?;
                let next = self
                    .rows(
                        "SELECT provisiond.rate_next_change($1,$2::text::timestamptz)::text",
                        &[&currency, &start.to_rfc3339()],
                    )
                    .await?[0]
                    .get::<_, Option<&str>>(0)
                    .map(parse_pg_time)
                    .transpose()?;
                let rate = history.first().filter(|r| r.get::<_, bool>(1));
                (
                    rate.map(|r| serde_json::from_str::<Value>(r.get(0)))
                        .transpose()?,
                    next,
                )
            };
            let period = start.format("%Y-%m").to_string();
            let end;
            if let Some(rate) = rate {
                // LDG-64: the return became visible at or behind the mark.
                if let Some(outage) = outage.take() {
                    self.close_outage(&outage, &terms, start).await?;
                }
                end = stop.min(month_end).min(next.unwrap_or(stop));
                let priced = Priced {
                    offer,
                    descriptor: &descriptor,
                    rate: &rate,
                    native: pricing::native_usage(&terms, start, end)?,
                };
                self.post_usage(machine, tenant, &period, start, end, &priced)
                    .await?;
            } else if outage.is_none()
                && let Some(until) = self.absorbed_until(machine, start).await?
            {
                // LDG-64: the accepting write closed this span's row. Only the mark still has to pass it.
                end = stop.min(month_end).min(until);
                self.advance_mark(machine, &period, end).await?;
            } else {
                // LDG-64, STO-37: one row for the whole span, open until the rate returns or the
                // meter stops. Nothing is charged: only the mark moves.
                let open = match outage.take() {
                    Some(open) => open,
                    None => self.open_outage(machine, start).await?,
                };
                let returned = self.rate_return(currency, &start).await?;
                end = stop.min(month_end).min(returned.unwrap_or(stop));
                if returned == Some(end) {
                    self.close_outage(&open, &terms, end).await?;
                } else {
                    outage = Some(open);
                }
                self.advance_mark(machine, &period, end).await?;
            }
            start = end;
        }
        if ended && let Some(outage) = outage {
            self.close_outage(&outage, &terms, stop).await?;
        }
        Ok(false)
    }
    /// LDG-8/31/38, STO-45: one priced increment inside one month at one rate: the debit, its
    /// commitment decrement, any operator excess and the advanced meter state.
    async fn post_usage(
        &mut self,
        machine: &str,
        tenant: &str,
        period: &str,
        start: DateTime<Utc>,
        end: DateTime<Utc>,
        priced: &Priced<'_>,
    ) -> Result<()> {
        let rate = priced.rate;
        let micros = (end - start).num_microseconds().context("elapsed range")?;
        // Elapsed usage needs the rate alone. A reservation at this rate can leave the wire's
        // monetary range; the debit cannot, because LDG-31 clamps it below.
        let (rate_num, rate_den) = pricing::customer_rate(priced.offer, priced.descriptor, rate)?;
        // LDG-38: evaluate posted_debit and reduced rounding credit in [0, 1) via the
        // compiled Lean guard inside the advisory-locked transaction.
        let state = self
            .rows(
                "SELECT credit_num::text,credit_den::text,native_carry::text FROM provisiond.meter_totals
                 WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND billing_period=$2",
                &[&machine, &period],
            )
            .await?;
        let (credit_num, credit_den, carry) = state
            .first()
            .map_or(("0", "1", "0"), |row| (row.get(0), row.get(1), row.get(2)));
        let (computed, next_credit_num, next_credit_den) =
            meter_step_guard(micros, &rate_num, &rate_den, credit_num, credit_den).await?;
        let (native_cost, next_carry) =
            native_step(carry.parse()?, priced.native, !computed.is_zero())?;
        // LDG-31: the reservation bounds the debit; the exact excess is the operator's. D-183: what a
        // revival reserved pays for no time before it, and nothing else is charged while a grace is open.
        // Keep the native partition and both remainders exact even beyond bigint.
        let clamp = self
            .rows(
                "WITH clamped AS (
                        SELECT c.id::text, c.version,
                               least(greatest(coalesce(c.reserved_sats,0)-coalesce(g.revive_sats,0),0),$2::text::numeric)::bigint AS debit
                        FROM (VALUES (1)) AS subject(n) LEFT JOIN provisiond.commitments c
                          ON c.machine_id=$1::text::uuid AND c.state='open'
                        LEFT JOIN provisiond.runway_graces g
                          ON g.machine_id=$1::text::uuid AND g.closed_at IS NULL
                     )
                     SELECT id,version,debit,
                            CASE WHEN debit=0 THEN '0' WHEN debit=$2::text::numeric THEN $3::text
                                 ELSE div($3::text::numeric*debit,$2::text::numeric)::text END,
                            NULLIF(($2::text::numeric-debit)::text,'0') FROM clamped",
                &[&machine, &computed.to_decimal(), &native_cost.to_string()],
            )
            .await?
            .remove(0);
        let debit: i64 = clamp.get(2);
        let customer_native: String = clamp.get(3);
        let excess: Option<String> = clamp.get(4);
        let key = format!(
            "usage:machine:{machine}:{period}:{}",
            end.to_rfc3339_opts(chrono::SecondsFormat::Micros, true)
        );
        if debit > 0 {
            let id: String = clamp
                .get::<_, Option<String>>(0)
                .context("open commitment")?;
            let version: i64 = clamp.get(1);
            let conversion = json!({"native_minor":customer_native,"currency":rate["currency"],"rate_num":rate["rate_num"],"rate_den":rate["rate_den"],"rate_source":rate["source"],"rate_observed_at":rate["observed_at"],"haircut_bps":rate["haircut_bps"],"rounding_rule_version":"ceil-credit-v1","billing_period":period,"increment_end":end.to_rfc3339()});
            super::append(
                self,
                Entry {
                    tenant,
                    key: &key,
                    kind: "usage_debit",
                    amount: -debit,
                    deposit: None,
                    operation: None,
                    machine: Some(machine),
                    commitment: Some(&id),
                    conversion: Some(&conversion),
                },
            )
            .await?;
            ensure!(self.rows("UPDATE provisiond.commitments SET reserved_sats=reserved_sats-$2,version=version+1 WHERE id=$1::text::uuid AND version=$3 RETURNING id",&[&id,&debit,&version]).await?.len()==1,"commitment version changed");
        }
        if let Some(excess) = excess {
            self.meter_deficiency(
                machine,
                "clamp_overflow",
                native_cost - customer_native.parse::<i128>()?,
                Some(excess),
                &key,
                None,
            )
            .await?;
        }
        self.rows("INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark,credit_num,credit_den,native_carry) VALUES('machine',$1::text::uuid,$2,$3::text::timestamptz,$4::text::numeric,$5::text::numeric,$6::text::numeric) ON CONFLICT(subject_kind,subject_id,billing_period) DO UPDATE SET high_water_mark=EXCLUDED.high_water_mark,credit_num=EXCLUDED.credit_num,credit_den=EXCLUDED.credit_den,native_carry=EXCLUDED.native_carry RETURNING subject_id",&[&machine,&period,&end.to_rfc3339(),&next_credit_num,&next_credit_den,&next_carry.to_string()]).await?;
        Ok(())
    }
    /// LDG-72: stop charging this machine, keep its meter state as evidence and alert. Cancellation
    /// and deletion still work, and no other machine is affected.
    async fn quarantine_meter(&mut self, machine: &str, reason: &str) -> Result<()> {
        self.rows(
            "WITH stopped AS (UPDATE provisiond.machines SET meter_quarantined=true
                WHERE id=$1::text::uuid RETURNING id)
             INSERT INTO provisiond.meter_alerts(machine_id,reason) SELECT id,$2 FROM stopped
             ON CONFLICT(machine_id) DO NOTHING RETURNING machine_id",
            &[&machine, &reason],
        )
        .await?;
        crate::alarm::alarm_meter_quarantines("engine", vec![(machine.into(), reason.into())]);
        Ok(())
    }
    /// LDG-58/64: the first instant after `from` at which the currency has a rate again.
    async fn rate_return(
        &mut self,
        currency: &str,
        from: &DateTime<Utc>,
    ) -> Result<Option<DateTime<Utc>>> {
        self.rows(
            "SELECT provisiond.rate_return($1,$2::text::timestamptz)::text",
            &[&currency, &from.to_rfc3339()],
        )
        .await?[0]
            .get::<_, Option<&str>>(0)
            .map(parse_pg_time)
            .transpose()
    }
    /// LDG-38/64: time without a rate is not charged. Its month's mark still moves over it.
    async fn advance_mark(
        &mut self,
        machine: &str,
        period: &str,
        end: DateTime<Utc>,
    ) -> Result<()> {
        self.rows("INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark) VALUES('machine',$1::text::uuid,$2,$3::text::timestamptz) ON CONFLICT(subject_kind,subject_id,billing_period) DO UPDATE SET high_water_mark=EXCLUDED.high_water_mark RETURNING subject_id",&[&machine,&period,&end.to_rfc3339()]).await?;
        Ok(())
    }
    /// D-181, LDG-31/75: the operator bears a machine's time in a runway grace, from where the charge ended up
    /// to `until`. One row for each grace grows with it, and the mark follows, so that nothing charges it later. The
    /// last write states the true end, which can be a little before the last booking.
    pub(crate) async fn bear_grace(
        &mut self,
        machine: &str,
        grace: &str,
        from: DateTime<Utc>,
        until: DateTime<Utc>,
    ) -> Result<()> {
        let rows = self
            .rows(
                "SELECT native_terms::text,meter_quarantined FROM provisiond.machines
                 WHERE id=$1::text::uuid AND native_terms IS NOT NULL",
                &[&machine],
            )
            .await?;
        let Some(row) = rows.first().filter(|_| until > from) else {
            return Ok(());
        };
        let native = pricing::outage_close_minor(&serde_json::from_str(row.get(0))?, from, until)?;
        self.rows(
            "INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,
                operation_id,cause,native_minor,currency,idempotency_key,absorbed_seconds,absorbed_from,absorbed_until)
             SELECT m.provider_account,m.id,'machine',m.id,COALESCE((SELECT id FROM provisiond.operations
                    WHERE machine_id=m.id ORDER BY created_at DESC LIMIT 1),m.id),
                'runway_grace',$3::text::numeric,m.native_terms->'offer'->>'currency','runway_grace:'||$2,
                ceil(extract(epoch FROM $5::text::timestamptz-$4::text::timestamptz))::bigint,
                $4::text::timestamptz,$5::text::timestamptz
             FROM provisiond.machines m WHERE m.id=$1::text::uuid
             ON CONFLICT(idempotency_key) DO UPDATE SET native_minor=EXCLUDED.native_minor,
                absorbed_seconds=EXCLUDED.absorbed_seconds,absorbed_until=EXCLUDED.absorbed_until
             RETURNING id",
            &[
                &machine,
                &grace,
                &native.to_string(),
                &from.to_rfc3339(),
                &until.to_rfc3339(),
            ],
        )
        .await?;
        // LDG-72: a quarantined meter keeps its state as evidence.
        if !row.get::<_, bool>(1) {
            self.advance_mark(machine, &until.format("%Y-%m").to_string(), until)
                .await?;
        }
        Ok(())
    }
    /// STO-37: the end of the closed row that already absorbed the time at `at`, if one did.
    async fn absorbed_until(
        &mut self,
        machine: &str,
        at: DateTime<Utc>,
    ) -> Result<Option<DateTime<Utc>>> {
        self.rows("SELECT max(absorbed_until)::text FROM provisiond.operator_deficiencies WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND cause='rate_outage' AND absorbed_from<=$2::text::timestamptz AND absorbed_until>$2::text::timestamptz",&[&machine,&at.to_rfc3339()]).await?[0].get::<_,Option<&str>>(0).map(parse_pg_time).transpose()
    }
    /// STO-37: an open row states no absorbed time and no finished native cost.
    async fn open_outage(&mut self, machine: &str, from: DateTime<Utc>) -> Result<OpenOutage> {
        let key = format!("rate_outage:{machine}:{}", from.to_rfc3339());
        self.meter_deficiency(machine, "rate_outage", 0, None, &key, Some(from))
            .await?;
        let rows = self
            .rows(
                "SELECT id::text FROM provisiond.operator_deficiencies
                 WHERE idempotency_key=$1 AND absorbed_until IS NULL",
                &[&key],
            )
            .await?;
        // LDG-64: a closed row is never opened again. The mark that closed it is past `from`.
        let id = rows.first().context("rate outage row already closed")?;
        Ok(OpenOutage {
            id: id.get(0),
            from,
            ended: None,
        })
    }
    /// STO-37, LDG-64/75: the one write that states the absorbed seconds and the native cost. It also
    /// records the outage's end where the history shows the return, and else leaves it unknown.
    async fn close_outage(
        &mut self,
        outage: &OpenOutage,
        terms: &Value,
        until: DateTime<Utc>,
    ) -> Result<()> {
        let until = until.max(outage.from);
        let native = pricing::outage_close_minor(terms, outage.from, until)?;
        self.rows("UPDATE provisiond.operator_deficiencies SET absorbed_until=$2::text::timestamptz,absorbed_seconds=ceil(extract(epoch FROM $2::text::timestamptz-absorbed_from))::bigint,native_minor=$3::text::numeric,outage_ended_at=COALESCE(outage_ended_at,provisiond.rate_return(currency,absorbed_from)) WHERE id=$1::text::uuid AND absorbed_until IS NULL RETURNING id",&[&outage.id,&until.to_rfc3339(),&native.to_string()]).await?;
        Ok(())
    }
    pub(super) async fn meter_deficiency(
        &mut self,
        machine: &str,
        cause: &str,
        native: i128,
        clamped: Option<String>,
        key: &str,
        from: Option<DateTime<Utc>>,
    ) -> Result<()> {
        // STO-37: a no-rate native cost has no satoshi-origin clamp.
        // LDG-66/STO-37: opening evidence comes from the current rate in the
        // producing statement, independently of LDG-38 historical usage pricing.
        // Outage rows always carry null; ON CONFLICT never backfills a null.
        self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key,absorbed_seconds,absorbed_from) SELECT m.provider_account,m.id,'machine',m.id,COALESCE((SELECT id FROM provisiond.operations WHERE machine_id=m.id ORDER BY created_at DESC LIMIT 1),m.id),$2,$3::text::numeric,m.native_terms->'offer'->>'currency',$4::text::numeric,CASE WHEN $2<>'rate_outage' AND r.available THEN (r.value->>'rate_num')::bigint END,CASE WHEN $2<>'rate_outage' AND r.available THEN (r.value->>'rate_den')::bigint END,$5,0,$6::text::timestamptz FROM provisiond.machines m LEFT JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' WHERE m.id=$1::text::uuid AND ($2<>'exception_branch' OR $3::text::numeric>0 OR EXISTS(
                    SELECT 1 FROM provisiond.operator_deficiencies WHERE idempotency_key=$5))
                 ON CONFLICT(idempotency_key) DO UPDATE SET native_minor=EXCLUDED.native_minor,
                    rate_num=EXCLUDED.rate_num,rate_den=EXCLUDED.rate_den
                 WHERE EXCLUDED.cause='exception_branch' RETURNING id",&[&machine,&cause,&native.to_string(),&clamped,&key,&from.map(|v|v.to_rfc3339())]).await?;
        Ok(())
    }
}

/// What one increment is priced from. `native` is the exact native cost, as a fraction.
struct Priced<'a> {
    offer: &'a Value,
    descriptor: &'a Value,
    rate: &'a Value,
    native: (i128, i128),
}

/// LDG-2/38/75: the whole native minor units an increment posts, and the fraction carried to the
/// next one. Rounding each tick up would make the recorded provider cost depend on the cadence, as
/// LDG-38 says of the debit. An increment that posts no debit has no record to hold its cost, so
/// the carry holds it. `cost` is a numerator over a denominator that is fixed for the machine.
fn native_step(carry: i128, cost: (i128, i128), posts: bool) -> Result<(i128, i128)> {
    let total = carry.checked_add(cost.0).context("native cost range")?;
    let whole = if posts {
        -(-total).div_euclid(cost.1)
    } else {
        0
    };
    Ok((whole, total - whole * cost.1))
}

/// LDG-38/74: the scheduled stop can precede the gone-write that closes the increment.
pub(crate) fn exit_boundary(
    state: &str,
    effective_date: Option<DateTime<Utc>>,
    observed_gone: DateTime<Utc>,
) -> DateTime<Utc> {
    if state == "cancellation_scheduled" {
        observed_gone.min(effective_date.unwrap_or(observed_gone))
    } else {
        observed_gone
    }
}

/// LDG-72: a rounding-credit component from its `numeric` text. `numeric` keeps the scale it was
/// stored with, so a whole number may carry a zero fraction, as in `1.00`. Anything else that is not
/// a nonnegative whole number is refused.
fn whole_numeric(text: &str) -> Result<BigNat> {
    let whole = match text.split_once('.') {
        Some((whole, zeros)) if !zeros.is_empty() && zeros.bytes().all(|b| b == b'0') => whole,
        _ => text,
    };
    BigNat::from_decimal(whole).map_err(|_| anyhow::anyhow!("meter rounding credit out of range"))
}

/// LDG-38: compute `(posted_debit, next_credit_num, next_credit_den)` via the compiled Lean
/// `Provisiond.Meter` guard with exact reduced rational credit in `[0, 1)`. The debit is unclamped
/// and unbounded by the wire.
async fn meter_step_guard(
    micros: i64,
    rate_num: &BigNat,
    rate_den: &BigNat,
    credit_num_text: &str,
    credit_den_text: &str,
) -> Result<(BigNat, String, String)> {
    let micros = u64::try_from(micros).context("negative elapsed microseconds")?;
    let exact_num = rate_num.mul(&BigNat::from_u64(micros));
    let exact_den = rate_den.mul(&BigNat::from_u64(1_000_000));
    let credit_num = whole_numeric(credit_num_text)?;
    let credit_den = whole_numeric(credit_den_text)?;
    let req = provisiond_guard_ffi::MeterStepRequest {
        exact_num,
        exact_den,
        credit_num,
        credit_den,
    };
    let resp = provisiond_guard_ffi::meter_step_async(&req)
        .await
        .map_err(|err| match err {
            provisiond_guard_ffi::Error::Domain => {
                anyhow::anyhow!("meter rounding credit out of range")
            }
            other => anyhow::Error::new(other),
        })?;
    Ok((
        resp.posted_debit,
        resp.next_credit_num.to_decimal(),
        resp.next_credit_den.to_decimal(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ldg38_scheduled_meter_boundary_clips_gone_even_behind_the_first_unit_mark() {
        let instant = |seconds| DateTime::from_timestamp(seconds, 0).unwrap();
        let (expiry, mark, after_grace) = (instant(100), instant(110), instant(120));
        let stop = exit_boundary("cancellation_scheduled", Some(expiry), after_grace);
        assert_eq!(stop, expiry);
        assert!(stop <= mark);
        assert_eq!(
            exit_boundary("cancellation_scheduled", Some(expiry), instant(90)),
            instant(90)
        );
        assert_eq!(
            exit_boundary("cancellation_scheduled", None, after_grace),
            after_grace
        );
        assert_eq!(
            exit_boundary("running", Some(expiry), after_grace),
            after_grace
        );
    }

    async fn meter_step(
        micros: i64,
        rate_num: i64,
        rate_den: i64,
        credit_num: &str,
        credit_den: &str,
    ) -> Result<(u128, String, String)> {
        let nat = |v| BigNat::from_u64(u64::try_from(v).unwrap());
        let (debit, num, den) = meter_step_guard(
            micros,
            &nat(rate_num),
            &nat(rate_den),
            credit_num,
            credit_den,
        )
        .await?;
        Ok((debit.to_u128()?, num, den))
    }

    /// Meter `micros` of an offer at `price` every `period` seconds, from no credit.
    async fn meter_offer(
        price: &str,
        period: i64,
        [margin, haircut]: [i64; 2],
        [num, den]: [i64; 2],
        micros: i64,
    ) -> (u128, String, String) {
        let offer = json!({"currency":"USD","recurring_price":price,"period_seconds":period});
        let rate = json!({"currency":"USD","minor_scale":2,"margin_bps":margin,
            "haircut_bps":haircut,"rate_num":num,"rate_den":den});
        let (rate_num, rate_den) = pricing::customer_rate(&offer, &json!({}), &rate).unwrap();
        let (debit, num, den) = meter_step_guard(micros, &rate_num, &rate_den, "0", "1")
            .await
            .unwrap();
        (debit.to_u128().unwrap(), num, den)
    }

    #[tokio::test]
    async fn ldg31_ldg38_meters_a_bigint_rate_whose_customer_rate_passes_bigint() {
        const THREE_HOURS: i64 = 3 * 3600 * 1_000_000;
        // One cent an hour and 10% margin: 98_999_999_999_999_999_989/36_000 satoshis per second.
        let rate = [8_999_999_999_999_999_999, 1];
        let (posted, num, den) = meter_offer("0.01", 3600, [1000, 0], rate, THREE_HOURS).await;
        assert_eq!(posted, 29_699_999_999_999_999_997);
        assert_eq!((&*num, &*den), ("3", "10"));
        // The mirror image: 11/323_999_999_999_999_999_964_000 satoshis per second.
        let (posted, num, den) =
            meter_offer("0.01", 3600, [1000, 0], [1, rate[0]], THREE_HOURS).await;
        assert_eq!(posted, 1);
        assert_eq!(
            (&*num, &*den),
            ("89999999999999999957", "89999999999999999990")
        );
        // The highest price, surcharges and rate for one whole period: past i128, within u128.
        let (posted, ..) = meter_offer(
            "92233720368547758.07",
            2_678_400,
            [10_000, 10_000],
            [i64::MAX, 1],
            2_678_400_000_000,
        )
        .await;
        assert_eq!(posted, 4 * (i64::MAX as u128).pow(2));
        assert!(posted > i128::MAX as u128);
    }

    #[tokio::test]
    async fn ldg38_posts_usage_beyond_the_wire_and_bigint_ranges() {
        const THREE_HOURS: i64 = 3 * 3600 * 1_000_000;
        for (rate, computed) in [
            (1_000_000_000_000, 10_800_000_000_000_000_u128),
            (2_750_000_000_000_000, 29_700_000_000_000_000_000),
            (i64::MAX, 10_800 * i64::MAX as u128),
        ] {
            let (posted, num, den) = meter_step(THREE_HOURS, rate, 1, "0", "1").await.unwrap();
            assert_eq!((posted, &*num, &*den), (computed, "0", "1"));
            assert!(posted > crate::wire::SAFE_INTEGER as u128);
        }
    }

    #[tokio::test]
    async fn ldg72_whole_valued_numeric_credit_is_spent_exactly() {
        for (text, value) in [
            ("0", 0),
            ("0.00", 0),
            ("0.000", 0),
            ("1", 1),
            ("1.00", 1),
            ("2.00", 2),
            ("001.00", 1),
            ("120.0", 120),
        ] {
            assert_eq!(whole_numeric(text).unwrap(), BigNat::from_u64(value));
        }
        for text in [
            "",
            " ",
            " 1",
            "1 ",
            "1.00 ",
            ".",
            "1.",
            ".0",
            ".00",
            "1.5",
            "1.50",
            "0.01",
            "1.0.0",
            "-1",
            "-1.00",
            "-0",
            "-0.0",
            "+1",
            "1e2",
            "NaN",
            "Infinity",
            "-Infinity",
        ] {
            let error = whole_numeric(text).unwrap_err().to_string();
            assert!(error.contains("rounding credit out of range"), "{text:?}");
        }
        // Half a satoshi of usage spends the stored 1.00/2.00 and posts nothing.
        let spent = meter_step(500_000, 1, 1, "1.00", "2.00").await.unwrap();
        assert_eq!(spent, (0, "0".to_owned(), "1".to_owned()));
        for (num, den) in [("0.5", "1"), ("1.00", "1.00"), ("0.00", "0.00")] {
            assert!(meter_step(500_000, 1, 1, num, den).await.is_err());
        }
    }

    #[tokio::test]
    async fn ldg38_meter_step_guard_reduces_credit_and_rejects_out_of_range_credit() {
        let (posted, cn, cd) = meter_step(500_000, 1, 1, "0", "1").await.unwrap();
        assert_eq!(posted, 1);
        assert_eq!(cn, "1");
        assert_eq!(cd, "2");

        // Second 0.5s consumes the 1/2 credit cleanly -> posted 0, credit 0/1.
        let (posted, cn, cd) = meter_step(500_000, 1, 1, &cn, &cd).await.unwrap();
        assert_eq!(posted, 0);
        assert_eq!(cn, "0");
        assert_eq!(cd, "1");

        // Out-of-range credit is rejected fail-closed.
        let err = meter_step(500_000, 1, 1, "1", "1").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("meter rounding credit out of range")
        );
        let err = meter_step(500_000, 1, 1, "-1", "2").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("meter rounding credit out of range")
        );
    }

    /// LDG-38: this table is the specification's, rendered from `Provisiond.Meter.debits`. Each row
    /// gives the exact charges of one month's increments, then the debits and the credit left.
    #[tokio::test]
    async fn ldg38_increments_follow_the_lean_recurrence_at_any_cadence() {
        let tenth = 100_000; // microseconds at one satoshi per second
        for (charges, debits, credit) in [
            (&[4, 4][..], &[1, 0][..], ("1", "5")),
            (&[4], &[1], ("3", "5")),
            (&[35, 70], &[4, 7], ("1", "2")),
            (&[140], &[14], ("0", "1")),
            (&[1; 25], &[1, 0, 0, 0, 0, 0, 0, 0, 0, 0], ("1", "2")),
        ] {
            let (mut num, mut den) = ("0".to_owned(), "1".to_owned());
            let mut posted = Vec::new();
            for tenths in charges {
                let step = meter_step(tenths * tenth, 1, 1, &num, &den).await.unwrap();
                posted.push(step.0);
                (num, den) = (step.1, step.2);
            }
            assert!(posted.starts_with(debits), "{charges:?}: {posted:?}");
            assert_eq!((&*num, &*den), credit, "{charges:?}");
            // Any subdivision posts the ceiling of the whole charge (`debits_sum_is_ceil`).
            let whole = charges.iter().sum::<i64>();
            assert_eq!(posted.iter().sum::<u128>(), (whole as u128).div_ceil(10));
        }
        // CNF-236 (c): a stored credit that is in range but wrong moves the sum by at most one.
        for credit in 0..10_u64 {
            let (mut num, mut den, mut sum) = (credit.to_string(), "10".to_owned(), 0);
            for tenths in [4, 1, 1, 17, 30, 2] {
                let step = meter_step(tenths * tenth, 1, 1, &num, &den).await.unwrap();
                (num, den, sum) = (step.1, step.2, sum + step.0);
            }
            assert!((5..=6).contains(&sum), "credit {credit}/10 posted {sum}");
        }
    }

    /// LDG-38/75: the recorded provider cost does not depend on the cadence either, and waits
    /// through the increments that post no debit.
    #[test]
    fn ldg75_native_cost_is_the_same_at_any_cadence() {
        // 5.00 for 31 days, metered each minute for one day; every ninth minute posts a debit.
        let (price, period) = (500_i128, 2_678_400_i128 * 1_000_000);
        let (mut carry, mut sum) = (0, 0);
        for minute in 1..=1440 {
            let posts = minute % 9 == 0;
            let (whole, next) = native_step(carry, (price * 60_000_000, period), posts).unwrap();
            assert!(whole >= 0 && (posts || whole == 0));
            (carry, sum) = (next, sum + whole);
            let exact = price * 60_000_000 * minute;
            if posts {
                assert_eq!(sum, (exact + period - 1) / period, "minute {minute}");
            }
        }
        // One increment for the same day posts the same cost.
        let day = native_step(0, (price * 86_400_000_000, period), true).unwrap();
        assert_eq!((sum, carry), day);
    }
}
