//! LDG-16/33, PRV-13e, OPS-41: how long a commitment lasts, derived and derived again.
use super::serialize;
use crate::{
    pricing,
    store::{PgInstant, Transaction},
};
use anyhow::{Context, Result, ensure};
use provisiond_guard_ffi::BigNat;
use serde_json::Value;

impl Transaction {
    /// PRV-13e: the machines whose stored date is older than `oldest_ms`, or that have none, and
    /// that a derivation can answer for now. A pay-first or scheduled end is a date of its own.
    pub(crate) async fn due_runways(&mut self, oldest_ms: i64) -> Result<Vec<(String, String)>> {
        let rows = self
            .rows(
                "SELECT m.id::text,m.tenant_id FROM provisiond.machines m
                 JOIN provisiond.provider_accounts p ON p.account=m.provider_account
                 JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' AND r.available
                 WHERE m.meter_stopped_at IS NULL AND NOT m.meter_quarantined
                   AND m.effective_cancellation_date IS NULL
                   AND p.descriptor->>'kind' IS DISTINCT FROM 'lnvps'
                   AND NOT provisiond.in_runway_grace(m.id)
                   AND COALESCE(m.runway_derived_at<=transaction_timestamp()-$1::bigint*interval '1 millisecond',true)
                 ORDER BY m.runway_derived_at NULLS FIRST,m.id",
                &[&oldest_ms],
            )
            .await?;
        Ok(rows.iter().map(|row| (row.get(0), row.get(1))).collect())
    }
    /// PRV-13e: one machine's date at the current rate, under the lock its other writers take.
    pub(crate) async fn rederive_runway(&mut self, machine: &str, tenant: &str) -> Result<()> {
        ensure!(
            self.engine_fenced,
            "re-derivation requires a generation fence"
        );
        serialize(self, &[tenant]).await?;
        // The list was read before the lock. An exit in between stopped the meter for good.
        if !self
            .rows(
                "SELECT id FROM provisiond.machines WHERE id=$1::text::uuid
                   AND meter_stopped_at IS NULL AND effective_cancellation_date IS NULL
                   AND NOT provisiond.in_runway_grace(id)",
                &[&machine],
            )
            .await?
            .is_empty()
        {
            self.derive_runway(machine).await?;
        }
        Ok(())
    }
    /// LDG-33/PRV-13c: the permitted-from instant is separate from its priced
    /// local day end. Price the later cancellation obligation and keep it out
    /// of spendable runway without increasing the customer's commitment.
    pub async fn protected_runway_price(
        &mut self,
        machine: &str,
        offer: &Value,
        descriptor: &Value,
        rate: &Value,
    ) -> Result<pricing::RunwayPrice> {
        let mut price = pricing::runway_price(offer, descriptor, rate)?;
        let Some(zone) = descriptor["cancellation_date_zone"].as_str() else {
            return Ok(price);
        };
        let rows = self.rows("WITH dates AS (SELECT
                (COALESCE(earliest_cancellation_date,declared_cancellation_bound) AT TIME ZONE $2::text)::date AS permitted,
                (transaction_timestamp() AT TIME ZONE $2::text)::date AS today,effective_cancellation_date AS effective
            FROM provisiond.machines WHERE id=$1::text::uuid)
            SELECT GREATEST(0,ceil(extract(epoch FROM (GREATEST(effective,
                CASE WHEN permitted>today THEN (permitted+1)::timestamp AT TIME ZONE $2::text END)
                -transaction_timestamp()))))::bigint FROM dates", &[&machine,&zone]).await?;
        let seconds: i64 = rows
            .first()
            .context("cancellation exposure machine")?
            .get(0);
        if seconds > 0 {
            let added = price
                .extension_sats(seconds, false)
                .unwrap_or(crate::wire::SAFE_INTEGER);
            price.wind_sats = price
                .wind_sats
                .saturating_add(added)
                .min(crate::wire::SAFE_INTEGER);
        }
        Ok(price)
    }

    /// LDG-33/65/72: quarantine or no rate leaves the stored date unchanged, never a stale reprice.
    pub async fn derive_runway(&mut self, machine: &str) -> Result<Option<bool>> {
        let rows=self.rows("SELECT m.native_terms::text,m.provider_account FROM provisiond.machines m JOIN provisiond.provider_accounts p ON p.account=m.provider_account WHERE m.id=$1::text::uuid AND m.native_terms IS NOT NULL AND NOT m.meter_quarantined",&[&machine]).await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let terms: Value = serde_json::from_str(&row.get::<_, String>(0))?;
        let account: String = row.get(1);
        let descriptor = self.effective_descriptor(&account).await?;
        let currency = &terms["offer"]["currency"];
        // PRV-51 / D-109, LDG-4: retain the accepted conversion for the paid period. A BTC
        // leg never reads an exchange-rate observation.
        if pricing::pay_first(&descriptor) {
            return Ok(None);
        }
        let rates = self
            .rows(
                "SELECT value::text FROM provisiond.current_rates WHERE currency=$1 AND available",
                &[&currency.as_str()],
            )
            .await?;
        let Some(rate) = rates.first() else {
            return Ok(None);
        };
        let rate = serde_json::from_str(&rate.get::<_, String>(0))?;
        let price = self
            .protected_runway_price(machine, &terms["offer"], &descriptor, &rate)
            .await?;
        // LDG-33, LDG-16, OPS-41, ADR-0033: derive runway_until and abort_date via the compiled
        // Lean guard inside the advisory-locked transaction using exact transaction_timestamp().
        let runway_row = self
            .rows(
                "SELECT transaction_timestamp(),(SELECT max(high_water_mark) FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=m.id),COALESCE((SELECT reserved_sats FROM provisiond.commitments WHERE machine_id=m.id AND state='open'),0) FROM provisiond.machines m WHERE m.id=$1::text::uuid",
                &[&machine],
            )
            .await?
            .into_iter()
            .next()
            .context("machine missing during runway derivation")?;
        let (runway_until, funded) = derive_runway_guard(
            runway_row.get(0),
            runway_row.get(1),
            runway_row.get(2),
            price.wind_sats,
            price.per_second_num,
            price.per_second_den,
        )
        .await?;
        let updated = self
            .rows(
                "UPDATE provisiond.machines SET customer_rate_num=$2::bigint,customer_rate_den=$3::bigint,protected_sats=$4::bigint,runway_until=$5 WHERE id=$1::text::uuid RETURNING id",
                &[
                    &machine,
                    &price.per_second_num,
                    &price.per_second_den,
                    &price.wind_sats,
                    &runway_until,
                ],
            )
            .await?;
        ensure!(updated.len() == 1, "machine missing during runway update");
        Ok(Some(funded))
    }
}

/// LDG-33 / LDG-16 / OPS-41 / ADR-0033: compute `runway_until` and `abort_date` via the compiled
/// Lean `Provisiond.Runway` guard.
pub(crate) async fn derive_runway_guard(
    now: PgInstant,
    mark: Option<PgInstant>,
    reserved_sats: i64,
    protected_sats: i64,
    rate_num: i64,
    rate_den: i64,
) -> Result<(PgInstant, bool)> {
    let reserved = u64::try_from(reserved_sats).context("negative commitment reserved_sats")?;
    let protected = u64::try_from(protected_sats).context("negative protected_sats")?;
    let rate_num = u64::try_from(rate_num).context("negative customer_rate_num")?;
    let rate_den = u64::try_from(rate_den).context("negative customer_rate_den")?;
    // The specification counts instants in `Nat`. Counting both from the earlier one keeps them
    // nonnegative and changes neither their order nor any difference between them.
    let origin = mark.map_or(now.0, |mark| mark.0.min(now.0));
    let req = provisiond_guard_ffi::RunwayDeriveRequest::new(
        now.0.abs_diff(origin),
        mark.map(|mark| mark.0.abs_diff(origin)),
        reserved,
        protected,
        BigNat::from_u64(rate_num),
        BigNat::from_u64(rate_den),
    );
    let resp = provisiond_guard_ffi::derive_runway_async(&req).await?;
    let runway_until = resp
        .runway_until_us
        .to_u128()
        .ok()
        .and_then(|us| i128::try_from(us).ok())
        .and_then(|us| us.checked_add(i128::from(origin)))
        .and_then(|us| i64::try_from(us).ok())
        .filter(|us| *us < PgInstant::END)
        .map(PgInstant)
        .context("derived runway_until outside timestamptz range")?;
    Ok((runway_until, resp.abort_date))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn ldg33_ops41_derive_runway_guard_handles_subsecond_mark_and_loop_boundary() {
        let now = PgInstant(753_315_200_000_000);
        let mark = PgInstant(now.0 + 500_000);
        let (until, abort) = derive_runway_guard(now, Some(mark), 100, 100, 2, 1)
            .await
            .unwrap();
        assert_eq!(until, mark);
        assert!(abort);

        // OPS-41 loop boundary: reserved=1, prot=0, rate=2/1 -> runway=0, abort=false.
        let (until, abort) = derive_runway_guard(now, None, 1, 0, 2, 1).await.unwrap();
        assert_eq!(until, now);
        assert!(!abort);
    }

    #[tokio::test]
    async fn ldg33_derive_runway_guard_covers_the_whole_timestamptz_range() {
        const NOW: i64 = 753_315_200_000_000;
        const BEFORE_UNIX_EPOCH: i64 = -946_684_800_000_001; // 1969-12-31 23:59:59.999999
        const FIRST: i64 = -211_813_488_000_000_000; // 4714-11-24 BC
        const YEAR_294276: i64 = 9_223_339_708_800_000_000; // past chrono's year 262142
        const LAST: i64 = PgInstant::END - 1; // 294276-12-31 23:59:59.999999
        // One satoshi per second, nothing protected.
        for (now, mark, reserved, until, funded) in [
            // A passed mark, however old, leaves the derivation counting from now.
            (NOW, BEFORE_UNIX_EPOCH, 0, NOW, false),
            (NOW, BEFORE_UNIX_EPOCH, 5, NOW + 5_000_000, true),
            (NOW, FIRST, 0, NOW, false),
            (NOW, FIRST, 5, NOW + 5_000_000, true),
            // Both instants before 2000, then the widest distance between two.
            (FIRST, BEFORE_UNIX_EPOCH, 0, BEFORE_UNIX_EPOCH, true),
            (FIRST, LAST, 0, LAST, true),
            (NOW, YEAR_294276, 5, YEAR_294276 + 5_000_000, true),
            (NOW, LAST - 1_000_000, 1, LAST, true),
        ] {
            let derived =
                derive_runway_guard(PgInstant(now), Some(PgInstant(mark)), reserved, 0, 1, 1)
                    .await
                    .unwrap();
            assert_eq!(derived, (PgInstant(until), funded), "{now} {mark}");
        }
        // The first instant PostgreSQL cannot store is refused, as is a runway beyond any integer.
        for (mark, reserved, den) in [
            (LAST - 999_999, 1, 1),
            (i64::MAX, 0, 1),
            (NOW, i64::MAX, i64::MAX),
        ] {
            let error =
                derive_runway_guard(PgInstant(NOW), Some(PgInstant(mark)), reserved, 0, 1, den)
                    .await
                    .unwrap_err();
            assert!(error.to_string().contains("outside timestamptz range"));
        }
    }
}
