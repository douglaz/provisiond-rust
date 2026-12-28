//! LDG-58/59/60/64, STO-37/49: the transactions of a rate pass. One transaction for each currency
//! stamps the accepted observation and closes the outage rows it ends; a later one prunes.
use super::rates::{Currency, Pass, Price, window_rate};
use crate::{
    pricing,
    store::{Transaction, parse_pg_time},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};

/// Orders the accepting writes of one currency. No path that holds a tenant's lock takes it.
const CURRENCY_LOCK: i32 = 1_347_572_820;

/// What the pass wrote for one currency, for its trace line.
#[derive(Default)]
pub(crate) struct Accepted {
    pub verdict: Option<Price>,
    pub written: bool,
    pub closed_outages: usize,
}

impl Transaction {
    async fn lock_currency(&mut self, currency: &str) -> Result<()> {
        ensure!(self.engine_fenced, "a rate pass requires generation fence");
        self.rows(
            "SELECT pg_advisory_xact_lock($1,hashtext($2))",
            &[&CURRENCY_LOCK, &currency],
        )
        .await?;
        Ok(())
    }
    /// LDG-58/59, STO-49: stamp one pass's result. `observed_at` is when the pass had read its sources,
    /// and the stamped bound is the time that the oldest quote it counted had left then. A pass below
    /// the quorum accepts nothing and recomputes nothing; only the exclusions are recorded.
    pub(crate) async fn accept_rate(
        &mut self,
        currency: &str,
        stated: &Currency,
        observed_at: &DateTime<Utc>,
        pass: &Pass<'_>,
    ) -> Result<Accepted> {
        self.lock_currency(currency).await?;
        self.record_exclusions(currency, pass).await?;
        let Some((source, price, left)) = pass.accepted else {
            return Ok(Accepted::default());
        };
        // STO-49: a clock that stepped back gives the previous row's instant; the order decides.
        let clock = self
            .rows(
                "SELECT greatest(clock_timestamp(),max(accepted_at))::text,COALESCE(max(acceptance_order),0)+1
                 FROM provisiond.rate_observations WHERE currency=$1",
                &[&currency],
            )
            .await?;
        let accepted_at = parse_pg_time(clock[0].get(0))?;
        let order: i64 = clock[0].get(1);
        let observed_at = accepted_at.min(*observed_at);
        let mut window = self
            .rows(
                "SELECT rate_num,rate_den,observed_at::text FROM provisiond.rate_observations
                 WHERE currency=$1 AND rate_num IS NOT NULL
                   AND observed_at>$2::text::timestamptz-$3::bigint*interval '1 second'",
                &[&currency, &accepted_at.to_rfc3339(), &stated.window_seconds],
            )
            .await?
            .iter()
            .map(|row| {
                let (num, den) = (row.get(0), row.get(1));
                Ok((Price { num, den }, parse_pg_time(row.get(2))?))
            })
            .collect::<Result<Vec<_>>>()?;
        window.push((price, observed_at));
        let verdict = window_rate(&window, stated.window_seconds, accepted_at);
        let written = self
            .rows(
                "INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,
                    staleness_bound_seconds,rate_num,rate_den,source,haircut_bps,minor_scale,rounding_version,
                    window_rate_num,window_rate_den)
                 VALUES($1,$2,$3::text::timestamptz,$4::text::timestamptz,$5,$6,$7,$8,$9,$10,'ceil-v1',$11,$12)
                 ON CONFLICT(currency,observed_at) DO NOTHING RETURNING currency",
                &[
                    &currency,
                    &order,
                    &observed_at.to_rfc3339(),
                    &accepted_at.to_rfc3339(),
                    &left,
                    &price.num,
                    &price.den,
                    &source,
                    &stated.haircut_bps,
                    &stated.minor_scale,
                    &verdict.map(|v| v.num),
                    &verdict.map(|v| v.den),
                ],
            )
            .await?;
        if written.is_empty() {
            return Ok(Accepted::default());
        }
        Ok(Accepted {
            verdict,
            written: true,
            closed_outages: self.close_outages(currency, &accepted_at).await?,
        })
    }
    /// LDG-60: count the passes in a row that left each source out. A source that counted again, or
    /// that is no longer configured, loses its row.
    async fn record_exclusions(&mut self, currency: &str, pass: &Pass<'_>) -> Result<()> {
        let excluded: Value = pass
            .excluded
            .iter()
            .map(
                |(source, why)| json!({"source":source,"reason":format!("{why:?}").to_lowercase()}),
            )
            .collect();
        self.rows(
            "WITH excluded AS (SELECT * FROM jsonb_to_recordset($2::text::jsonb) AS e(source text,reason text)),
             counted AS (DELETE FROM provisiond.rate_source_exclusions x WHERE x.currency=$1
                AND NOT EXISTS (SELECT 1 FROM excluded e WHERE e.source=x.source))
             INSERT INTO provisiond.rate_source_exclusions AS x(currency,source,reason,passes,since)
                SELECT $1,source,reason,1,transaction_timestamp() FROM excluded
                ON CONFLICT(currency,source) DO UPDATE SET reason=EXCLUDED.reason,passes=x.passes+1
                RETURNING source",
            &[&currency, &excluded.to_string()],
        )
        .await?;
        Ok(())
    }
    /// LDG-64, STO-37: a row that gives a rate closes every open outage row of its currency and
    /// records the end on every row that has none, a row that an exit closed before included. The rows
    /// are locked first and the marks read after, so a tick that moved a mark is seen here, and a tick
    /// that comes later finds the row closed. Gives how many rows it closed.
    async fn close_outages(
        &mut self,
        currency: &str,
        accepted_at: &DateTime<Utc>,
    ) -> Result<usize> {
        let locked = self
            .rows(
                "SELECT id::text FROM provisiond.operator_deficiencies
                 WHERE cause='rate_outage' AND subject_kind='machine' AND currency=$1
                   AND (absorbed_until IS NULL OR outage_ended_at IS NULL)
                   AND (SELECT r.available FROM provisiond.rate_at($1,$2::text::timestamptz) r)
                 ORDER BY id FOR UPDATE",
                &[&currency, &accepted_at.to_rfc3339()],
            )
            .await?;
        let ids: Vec<String> = locked.iter().map(|row| row.get(0)).collect();
        if ids.is_empty() {
            return Ok(0);
        }
        // The first return after the row's start: a row that a tick opened while an earlier return
        // was being accepted ends there, not at this one. A scheduled end comes before either.
        let ends = self
            .rows(
                "SELECT d.id::text,m.native_terms::text,d.absorbed_from::text,greatest(d.absorbed_from,LEAST(
                    greatest(COALESCE(d.outage_ended_at,provisiond.rate_return($1,d.absorbed_from)),
                     (SELECT max(t.high_water_mark) FROM provisiond.meter_totals t
                        WHERE t.subject_kind='machine' AND t.subject_id=m.id)),
                    CASE WHEN m.state='cancellation_scheduled' THEN m.effective_cancellation_date END))::text
                 FROM provisiond.operator_deficiencies d JOIN provisiond.machines m ON m.id=d.subject_id
                 WHERE d.id::text=ANY($2) AND d.absorbed_until IS NULL",
                &[&currency, &ids],
            )
            .await?;
        let mut closures = Vec::new();
        for row in &ends {
            let terms: Value = serde_json::from_str(row.get(1))?;
            let until: &str = row.get(3);
            let native = pricing::outage_close_minor(
                &terms,
                parse_pg_time(row.get(2))?,
                parse_pg_time(until)?,
            )?;
            closures
                .push(json!({"id":row.get::<_,&str>(0),"until":until,"native":native.to_string()}));
        }
        let closed = self
            .rows(
                "UPDATE provisiond.operator_deficiencies d SET absorbed_until=c.until,native_minor=c.native,
                    absorbed_seconds=ceil(extract(epoch FROM c.until-d.absorbed_from))::bigint
                 FROM jsonb_to_recordset($1::text::jsonb) AS c(id uuid,until timestamptz,native numeric)
                 WHERE d.id=c.id AND d.absorbed_until IS NULL RETURNING d.id",
                &[&Value::Array(closures).to_string()],
            )
            .await?;
        // The first return after the row's start, as above. An exit's closure stays as it is.
        self.rows(
            "UPDATE provisiond.operator_deficiencies
             SET outage_ended_at=provisiond.rate_return($1,absorbed_from)
             WHERE id::text=ANY($2) AND outage_ended_at IS NULL
               AND absorbed_from<$3::text::timestamptz RETURNING id",
            &[&currency, &ids, &accepted_at.to_rfc3339()],
        )
        .await?;
        Ok(closed.len())
    }
    /// STO-49: delete the rows that no reader can still need. `edge` is the earliest instant still to
    /// be priced or replayed. Without a row that yielded a rate by then, the whole history stays.
    pub(crate) async fn prune_rates(
        &mut self,
        currency: &str,
        window_seconds: i64,
    ) -> Result<usize> {
        self.lock_currency(currency).await?;
        let pruned = self
            .rows(
                "WITH edge AS (SELECT LEAST(clock_timestamp(),
                    (SELECT min(t.mark) FROM provisiond.machines m CROSS JOIN LATERAL
                        (SELECT max(high_water_mark) AS mark FROM provisiond.meter_totals
                         WHERE subject_kind='machine' AND subject_id=m.id) t
                     WHERE m.meter_stopped_at IS NULL AND m.native_terms->'offer'->>'currency'=$1),
                    (SELECT min(absorbed_from) FROM provisiond.operator_deficiencies
                     WHERE cause='rate_outage' AND currency=$1 AND absorbed_until IS NULL),
                    (SELECT min(grace_ends_at-rederivation_seconds*interval '1 second')
                     FROM provisiond.recovery_incidents WHERE closed_at IS NULL)) AS at),
                 outage AS MATERIALIZED (SELECT provisiond.rate_outage_start($1,at) AS start FROM edge),
                 kept AS (SELECT o.acceptance_order,o.observed_at FROM provisiond.rate_observations o,edge,outage
                    WHERE o.currency=$1 AND o.accepted_at<=edge.at AND o.accepted_at<COALESCE(outage.start,'infinity')
                      AND (outage.start IS NOT NULL OR (SELECT r.available FROM provisiond.rate_at($1,edge.at) r))
                    ORDER BY o.acceptance_order DESC LIMIT 1)
                 DELETE FROM provisiond.rate_observations o USING kept WHERE o.currency=$1
                    AND o.acceptance_order<kept.acceptance_order AND o.observed_at<kept.observed_at
                    AND o.observed_at<=clock_timestamp()-$2::bigint*interval '1 second'
                 RETURNING o.acceptance_order",
                &[&currency, &window_seconds],
            )
            .await?;
        Ok(pruned.len())
    }
    /// The instant the store's clock shows, and how long until the next pass is due: one cadence
    /// after the newest observation of the currency that waited longest.
    pub(crate) async fn next_rate_pass(
        &mut self,
        currencies: &[String],
        cadence_seconds: i64,
    ) -> Result<(DateTime<Utc>, i64)> {
        let rows = self
            .rows(
                "SELECT clock_timestamp()::text,COALESCE(max(greatest(0,LEAST($2::bigint*1000,ceil(1000*extract(epoch FROM
                    s.observed_at+$2::bigint*interval '1 second'-clock_timestamp()))))) FILTER (WHERE s.missing=0),0)::bigint
                 FROM (SELECT min(o.at) AS observed_at,count(*) FILTER (WHERE o.at IS NULL) AS missing
                    FROM unnest($1::text[]) AS c(code) LEFT JOIN LATERAL (SELECT max(observed_at) AS at
                        FROM provisiond.rate_observations WHERE currency=c.code) o ON true) s",
                &[&currencies, &cadence_seconds],
            )
            .await?;
        let row = rows.first().context("rate schedule")?;
        Ok((parse_pg_time(row.get(0))?, row.get(1)))
    }
}
