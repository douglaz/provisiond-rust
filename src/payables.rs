//! LDG-75, STO-57, WIR-54: provider payables as recorded facts plus derived accrual.
//!
//! Nothing here is stored. The caller reads billing rows, cost records, rates and the float in
//! one statement (one snapshot) and this module derives each `(provider_account, currency)`
//! balance, its accrued months and the deployment-wide headroom check.
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Datelike, NaiveDate, TimeZone, Utc};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

/// One `STO-57` row, as far as accounting needs it.
#[derive(Clone, Debug)]
pub(crate) struct Row {
    pub id: String,
    pub account: String,
    pub currency: String,
    pub kind: String,
    pub amount: Option<i64>,
    pub period: Option<String>,
    pub voids: Option<String>,
}

/// One recorded provider cost from `provider_cost_records`.
#[derive(Clone, Debug)]
pub(crate) struct Cost {
    pub account: String,
    pub currency: String,
    pub minor: i128,
    pub month: String,
    pub outage: Outage,
    /// A pay-first order's first-unit or setup record discharged by its own paid invoice.
    pub discharged: bool,
}

#[derive(Clone, Debug)]
pub(crate) enum Outage {
    None,
    /// `LDG-40`: no finalized cost; the currency leg is incomplete.
    Open {
        from: DateTime<Utc>,
    },
    /// `LDG-75`: apportioned across every UTC month the absorbed window touches.
    Closed {
        from: DateTime<Utc>,
        until: DateTime<Utc>,
        terms: Value,
    },
}

/// One account/currency leg of `WIR-54`'s `currencies`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Leg {
    pub balance: i128,
    pub accrual: i128,
    /// Uncovered months with recorded eligible cost, by `billing_period`.
    pub accrued: BTreeMap<String, i128>,
    /// An open `rate_outage` row: the leg's cost is incomplete under `LDG-40`.
    pub open_outage: Option<DateTime<Utc>>,
}

pub(crate) type Key = (String, String);

fn month_start(month: &str) -> Option<DateTime<Utc>> {
    let date = NaiveDate::parse_from_str(&format!("{month}-01"), "%Y-%m-%d").ok()?;
    Some(Utc.from_utc_datetime(&date.and_hms_opt(0, 0, 0)?))
}

fn month_of(t: DateTime<Utc>) -> String {
    format!("{:04}-{:02}", t.year(), t.month())
}

fn next_month(t: DateTime<Utc>) -> Option<DateTime<Utc>> {
    let (year, month) = if t.month() == 12 {
        (t.year() + 1, 1)
    } else {
        (t.year(), t.month() + 1)
    };
    Some(Utc.from_utc_datetime(&NaiveDate::from_ymd_opt(year, month, 1)?.and_hms_opt(0, 0, 0)?))
}

/// `LDG-75`: a closed outage's cost per UTC month, the same shares whose sum the close writer
/// stored. Without retained terms the recorded total stays in the month the window opened.
fn outage_shares(
    from: DateTime<Utc>,
    until: DateTime<Utc>,
    terms: &Value,
    total: i128,
) -> Vec<(String, i128)> {
    match crate::pricing::outage_month_shares(terms, from, until) {
        Ok(shares) if !shares.is_empty() => shares,
        _ => vec![(month_of(from), total)],
    }
}

/// Rows no void names.
fn effective(rows: &[Row]) -> Vec<&Row> {
    let voided: BTreeSet<&str> = rows.iter().filter_map(|r| r.voids.as_deref()).collect();
    rows.iter()
        .filter(|r| r.kind != "void" && !voided.contains(r.id.as_str()))
        .collect()
}

/// Months covered by an effective non-negative invoice, per account/currency.
fn covered(rows: &[Row]) -> BTreeSet<(String, String, String)> {
    effective(rows)
        .into_iter()
        .filter(|r| r.kind == "invoice" && r.amount.is_some_and(|a| a >= 0))
        .filter_map(|r| Some((r.account.clone(), r.currency.clone(), r.period.clone()?)))
        .collect()
}

/// Eligible recorded cost per account/currency/month. Discharged pay-first costs contribute
/// nothing; open outages have no finalized amount.
fn month_costs(costs: &[Cost]) -> BTreeMap<Key, BTreeMap<String, i128>> {
    let mut out: BTreeMap<Key, BTreeMap<String, i128>> = BTreeMap::new();
    for cost in costs.iter().filter(|c| !c.discharged) {
        let shares = match &cost.outage {
            Outage::None => vec![(cost.month.clone(), cost.minor)],
            Outage::Open { .. } => continue,
            Outage::Closed { from, until, terms } => {
                outage_shares(*from, *until, terms, cost.minor)
            }
        };
        let months = out
            .entry((cost.account.clone(), cost.currency.clone()))
            .or_default();
        for (month, share) in shares {
            *months.entry(month).or_default() += share;
        }
    }
    out
}

/// `LDG-75`: `B = sum(effective invoices) − sum(effective payments) + uncovered recorded cost`
/// for every account/currency with billing rows, cost or an open outage.
pub(crate) fn derive(rows: &[Row], costs: &[Cost]) -> BTreeMap<Key, Leg> {
    let mut legs: BTreeMap<Key, Leg> = BTreeMap::new();
    for row in effective(rows) {
        let leg = legs
            .entry((row.account.clone(), row.currency.clone()))
            .or_default();
        let amount = i128::from(row.amount.unwrap_or(0));
        match row.kind.as_str() {
            "invoice" => leg.balance += amount,
            "payment" => leg.balance -= amount,
            _ => {}
        }
    }
    for row in rows {
        legs.entry((row.account.clone(), row.currency.clone()))
            .or_default();
    }
    let covered = covered(rows);
    for (key, months) in month_costs(costs) {
        let leg = legs.entry(key.clone()).or_default();
        for (month, amount) in months {
            if !covered.contains(&(key.0.clone(), key.1.clone(), month.clone())) {
                leg.accrual += amount;
                leg.accrued.insert(month, amount);
            }
        }
        leg.balance += leg.accrual;
    }
    for cost in costs {
        if let Outage::Open { from } = cost.outage {
            let leg = legs
                .entry((cost.account.clone(), cost.currency.clone()))
                .or_default();
            leg.open_outage = Some(leg.open_outage.map_or(from, |earlier| earlier.min(from)));
        }
    }
    legs
}

/// `LDG-75`'s invoice true-up at recording time, from the rows recorded before this one:
/// null while an open outage of this account/currency touches the invoiced month; otherwise the
/// signed amount minus the accrual of the month the invoice newly covers, or minus zero.
pub(crate) fn true_up(
    before: &[Row],
    costs: &[Cost],
    key: &Key,
    period: &str,
    amount: i64,
    now: DateTime<Utc>,
) -> Result<Option<i64>> {
    let start = month_start(period).context("invoice billing period")?;
    let end = next_month(start).context("invoice billing period")?;
    let touched = costs.iter().any(|c| {
        (&c.account, &c.currency) == (&key.0, &key.1)
            && matches!(c.outage, Outage::Open { from } if from < end && start <= now)
    });
    if touched {
        return Ok(None);
    }
    let newly = amount >= 0
        && !covered(before).contains(&(key.0.clone(), key.1.clone(), period.to_owned()));
    let accrual = if newly {
        month_costs(costs)
            .get(key)
            .and_then(|months| months.get(period))
            .copied()
            .unwrap_or(0)
    } else {
        0
    };
    Ok(Some(wire(i128::from(amount) - accrual)?))
}

/// Deployment inputs to `LDG-75`'s check.
pub(crate) struct Pool {
    pub held_sats: i64,
    pub float_sats: i64,
    /// Available current rates in satoshis per native minor unit, by currency.
    pub rates: BTreeMap<String, (i128, i128)>,
    pub halt: bool,
    /// LDG-20: without forward obligations the stress term is exactly zero.
    no_forward_exposure: bool,
}

/// The valued payable legs and the check's right-hand side.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Coverage {
    pub required_sats: i128,
    pub complete: bool,
    pub omitted: BTreeSet<String>,
}

fn ceil_div(n: i128, d: i128) -> i128 {
    n / d + i128::from(n % d != 0)
}

/// `LDG-75`: `held ≥ float + Σ ceil(max(0, B) at current rate) + stress`. Each leg is floored
/// at zero before valuation; BTC uses the millisatoshi identity. A currency with no current
/// rate, or with an open outage row on any account, is omitted whatever its balance (`LDG-40`),
/// never valued at a last rate. With forward exposure the result is a lower bound
/// and cannot clear a halt. Valuation saturates rather than wraps, so a sum too large to encode
/// still exceeds every held amount and fails the read (`WIR-1a`).
pub(crate) fn coverage(legs: &BTreeMap<Key, Leg>, pool: &Pool) -> Coverage {
    let outage: BTreeSet<&str> = legs
        .iter()
        .filter(|(_, leg)| leg.open_outage.is_some())
        .map(|((_, currency), _)| currency.as_str())
        .collect();
    let mut required = i128::from(pool.float_sats);
    let mut omitted: BTreeSet<String> = outage.iter().map(|c| (*c).to_owned()).collect();
    for ((_, currency), leg) in legs {
        if outage.contains(currency.as_str()) {
            continue;
        }
        let rate = if currency == "BTC" {
            Some((1, 1000))
        } else {
            pool.rates.get(currency).copied()
        };
        let Some((num, den)) = rate else {
            omitted.insert(currency.clone());
            continue;
        };
        if leg.balance > 0 {
            required = required.saturating_add(ceil_div(leg.balance.saturating_mul(num), den));
        }
    }
    Coverage {
        required_sats: required,
        complete: pool.no_forward_exposure && pool.float_sats == 0 && omitted.is_empty(),
        omitted,
    }
}

fn wire(n: i128) -> Result<i64> {
    let n = i64::try_from(n)?;
    ensure!(
        (-crate::wire::SAFE_INTEGER..=crate::wire::SAFE_INTEGER).contains(&n),
        "payables amount outside the wire range"
    );
    Ok(n)
}

/// `WIR-1a`: every value an account's billing read encodes, keyed, with the deployment check.
fn read_values(account: &str, legs: &BTreeMap<Key, Leg>, pool: &Pool) -> BTreeMap<String, i128> {
    let mut values = BTreeMap::new();
    for ((_, currency), leg) in legs.iter().filter(|((a, _), _)| a == account) {
        values.insert(format!("{currency}/balance"), leg.balance);
        values.insert(format!("{currency}/accrual"), leg.accrual);
        for (period, amount) in &leg.accrued {
            values.insert(format!("{currency}/{period}"), *amount);
        }
    }
    let required = coverage(legs, pool).required_sats;
    values.insert("required_sats".into(), required);
    values.insert(
        "headroom_sats".into(),
        (i128::from(pool.held_sats) - required).max(0),
    );
    values
}

/// `WIR-1a`: whether a recorded row moves any value the account's read encodes out of the wire
/// range, or further out. A value already outside it may stay or shrink, so a correcting row is
/// admitted beside an unrelated overflow while a new or worsening one is not.
pub(crate) fn leaves_wire_range(
    account: &str,
    before: &BTreeMap<Key, Leg>,
    after: &BTreeMap<Key, Leg>,
    pool: &Pool,
) -> bool {
    let outside = |value: i128| value.abs() > i128::from(crate::wire::SAFE_INTEGER);
    let before = read_values(account, before, pool);
    read_values(account, after, pool)
        .into_iter()
        .any(|(key, value)| {
            outside(value)
                && before
                    .get(&key)
                    .is_none_or(|old| !outside(*old) || value.abs() > old.abs())
        })
}

/// `WIR-54`'s `currencies` for one account and its deployment-wide `coverage`.
pub(crate) fn read(
    account: &str,
    legs: &BTreeMap<Key, Leg>,
    pool: &Pool,
) -> Result<(Value, Value)> {
    let mut currencies = Vec::new();
    for ((leg_account, currency), leg) in legs {
        if leg_account != account {
            continue;
        }
        let months = leg
            .accrued
            .iter()
            .map(|(period, amount)| {
                Ok(json!({"billing_period":period,"amount_minor":wire(*amount)?}))
            })
            .collect::<Result<Vec<_>>>()?;
        currencies.push(
            json!({"currency":currency,"balance_minor":wire(leg.balance)?,
            "accrual_minor":wire(leg.accrual)?,"accrued_months":months}),
        );
    }
    let check = coverage(legs, pool);
    let held = i128::from(pool.held_sats);
    let body = json!({"held_sats":pool.held_sats,"required_sats":wire(check.required_sats)?,
        "headroom_sats":wire((held - check.required_sats).max(0))?,
        "complete":check.complete,
        "omitted_currencies":check.omitted,"halt_in_force":pool.halt,"scope":"deployment"});
    Ok((json!(currencies), body))
}

/// Parse the facts statement's `billing` and `costs` arrays.
pub(crate) fn facts(value: &Value) -> Result<(Vec<Row>, Vec<Cost>)> {
    let text = |v: &Value| v.as_str().map(str::to_owned);
    let rows = value["billing"]
        .as_array()
        .context("billing rows")?
        .iter()
        .map(|r| {
            Ok(Row {
                id: text(&r["id"]).context("billing id")?,
                account: text(&r["account"]).context("billing account")?,
                currency: text(&r["currency"]).context("billing currency")?,
                kind: text(&r["kind"]).context("billing kind")?,
                amount: r["amount"].as_i64(),
                period: text(&r["period"]),
                voids: text(&r["voids"]),
            })
        })
        .collect::<Result<_>>()?;
    let instant = |v: &Value| -> Option<DateTime<Utc>> {
        DateTime::parse_from_rfc3339(v.as_str()?)
            .ok()
            .map(|t| t.with_timezone(&Utc))
    };
    let costs = value["costs"]
        .as_array()
        .context("cost records")?
        .iter()
        .map(|c| {
            let outage = if c["cause"] != "rate_outage" {
                Outage::None
            } else {
                let from = instant(&c["from"]).context("outage start")?;
                match instant(&c["until"]) {
                    None => Outage::Open { from },
                    Some(until) => Outage::Closed {
                        from,
                        until,
                        terms: c["terms"].clone(),
                    },
                }
            };
            Ok(Cost {
                account: text(&c["account"]).context("cost account")?,
                currency: text(&c["currency"]).context("cost currency")?,
                minor: c["minor"]
                    .as_str()
                    .context("cost amount")?
                    .parse()
                    .context("cost amount")?,
                month: text(&c["month"]).context("cost month")?,
                outage,
                discharged: c["discharged"] == true,
            })
        })
        .collect::<Result<_>>()?;
    Ok((rows, costs))
}

/// The facts statement. One statement is one snapshot under READ COMMITTED.
pub(crate) const FACTS: &str = "jsonb_build_object(
    'billing',(SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'account',provider_account,
        'currency',currency,'kind',kind,'amount',amount_minor,'period',billing_period,
        'voids',voids_row_id)),'[]') FROM provisiond.provider_billing),
    'costs',(SELECT COALESCE(jsonb_agg(jsonb_build_object('account',provider_account,
        'currency',currency,'minor',trunc(native_minor)::text,'month',month,'cause',cause,
        'from',absorbed_from,'until',absorbed_until,'terms',native_terms,'discharged',discharged)),'[]')
        FROM provisiond.provider_cost_records WHERE provider_account IS NOT NULL AND currency IS NOT NULL),
    'rates',(SELECT COALESCE(jsonb_object_agg(currency,jsonb_build_array(value->'rate_num',value->'rate_den')),'{}')
        FROM provisiond.current_rates WHERE available AND jsonb_typeof(value->'rate_num')='number'
        AND jsonb_typeof(value->'rate_den')='number' AND (value->>'rate_den')::numeric>0),
    'float_sats',(SELECT COALESCE(sum(balance_after),0) FROM (SELECT DISTINCT ON (tenant_id) balance_after
        FROM provisiond.ledger_entries ORDER BY tenant_id,seq DESC) latest),
    'no_forward_exposure',NOT EXISTS(SELECT FROM provisiond.machines WHERE state<>'deleted')
        AND NOT EXISTS(SELECT FROM provisiond.operations WHERE kind='create'
            AND status IN ('queued','running','needs_reconciliation'))
        AND NOT EXISTS(SELECT FROM provisiond.pay_first_open_exposures)
        AND NOT EXISTS(SELECT FROM provisiond.commitments WHERE state='open')
        AND NOT EXISTS(SELECT FROM provisiond.cleanup_reports WHERE resource_kind<>'key'),
    'halt',(SELECT solvency_halt FROM provisiond.funding_health WHERE singleton),
    'now',to_jsonb(statement_timestamp()))";

/// The pool inputs from the facts statement.
pub(crate) fn pool(value: &Value, held_sats: Option<i64>) -> Result<Pool> {
    let rates = value["rates"]
        .as_object()
        .context("rates")?
        .iter()
        .filter_map(|(currency, pair)| {
            let (num, den) = (pair[0].as_i64()?, pair[1].as_i64()?);
            (num > 0 && den > 0).then(|| (currency.clone(), (i128::from(num), i128::from(den))))
        })
        .collect();
    Ok(Pool {
        held_sats: held_sats.unwrap_or(0),
        float_sats: value["float_sats"].as_i64().context("float")?,
        rates,
        halt: value["halt"].as_bool().context("missing funding health")?,
        no_forward_exposure: held_sats.is_some() && value["no_forward_exposure"] == true,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(id: &str, kind: &str, amount: Option<i64>, period: Option<&str>) -> Row {
        Row {
            id: id.into(),
            account: "a".into(),
            currency: "EUR".into(),
            kind: kind.into(),
            amount,
            period: period.map(str::to_owned),
            voids: None,
        }
    }
    fn void(id: &str, target: &str) -> Row {
        Row {
            voids: Some(target.into()),
            ..row(id, "void", None, None)
        }
    }
    fn cost(month: &str, minor: i128) -> Cost {
        Cost {
            account: "a".into(),
            currency: "EUR".into(),
            minor,
            month: month.into(),
            outage: Outage::None,
            discharged: false,
        }
    }
    fn leg(rows: &[Row], costs: &[Cost]) -> Leg {
        derive(rows, costs)
            .remove(&("a".into(), "EUR".into()))
            .unwrap_or_default()
    }
    fn key() -> Key {
        ("a".into(), "EUR".into())
    }
    fn now() -> DateTime<Utc> {
        "2026-06-01T00:00:00Z".parse().unwrap()
    }

    /// CNF-310: coverage is by month, independent of arrival order, with signed true-ups.
    #[test]
    fn ldg75_cnf310_month_coverage_and_true_up_follow_arrival_independently() {
        let costs = [cost("2026-01", 100), cost("2026-02", 180)];
        let feb = row("feb", "invoice", Some(200), Some("2026-02"));
        let jan = row("jan", "invoice", Some(90), Some("2026-01"));
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-02", 200, now()).unwrap(),
            Some(20)
        );
        let after_feb = leg(std::slice::from_ref(&feb), &costs);
        assert_eq!((after_feb.balance, after_feb.accrual), (300, 100));
        assert_eq!(
            after_feb.accrued,
            BTreeMap::from([("2026-01".to_owned(), 100)])
        );
        assert_eq!(
            true_up(
                std::slice::from_ref(&feb),
                &costs,
                &key(),
                "2026-01",
                90,
                now()
            )
            .unwrap(),
            Some(-10)
        );
        let both = leg(&[feb.clone(), jan.clone()], &costs);
        assert_eq!((both.balance, both.accrual), (290, 0));
        assert!(both.accrued.is_empty());
        assert_eq!(leg(&[jan, feb], &costs), both);
        // A documentless month stays accrued until a zero invoice covers it; voiding the zero
        // invoice restores the accrual.
        let costs = [cost("2026-03", 50)];
        let zero = row("zero", "invoice", Some(0), Some("2026-03"));
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-03", 0, now()).unwrap(),
            Some(-50)
        );
        assert_eq!(leg(std::slice::from_ref(&zero), &costs).balance, 0);
        assert_eq!(leg(&[zero, void("v", "zero")], &costs).balance, 50);
    }

    /// CNF-310: credit notes adjust without covering, voids remove an amount once, and a second
    /// invoice for an already covered month subtracts zero.
    #[test]
    fn ldg75_cnf310_credit_notes_voids_and_repeat_invoices() {
        let costs = [cost("2026-04", 100)];
        let credit = row("credit", "invoice", Some(-20), Some("2026-04"));
        let invoice = row("invoice", "invoice", Some(90), Some("2026-04"));
        assert_eq!(leg(std::slice::from_ref(&credit), &costs).balance, 80);
        assert_eq!(
            true_up(
                std::slice::from_ref(&credit),
                &costs,
                &key(),
                "2026-04",
                90,
                now()
            )
            .unwrap(),
            Some(-10)
        );
        assert_eq!(leg(&[credit.clone(), invoice.clone()], &costs).balance, 70);
        assert_eq!(
            leg(
                &[credit.clone(), invoice.clone(), void("v", "invoice")],
                &costs
            )
            .balance,
            80
        );
        let payment = row("payment", "payment", Some(60), None);
        let paid = leg(&[credit.clone(), invoice.clone(), payment.clone()], &costs);
        assert_eq!(paid.balance, 10);
        assert_eq!(
            leg(
                &[credit, invoice.clone(), payment, void("v", "payment")],
                &costs
            )
            .balance,
            70
        );
        // Concurrent invoices for one uncovered month: whichever arrives second subtracts zero.
        let first = row("x", "invoice", Some(120), Some("2026-04"));
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-04", 120, now()).unwrap(),
            Some(20)
        );
        assert_eq!(
            true_up(
                std::slice::from_ref(&first),
                &costs,
                &key(),
                "2026-04",
                130,
                now()
            )
            .unwrap(),
            Some(130)
        );
        let second = row("y", "invoice", Some(130), Some("2026-04"));
        assert_eq!(leg(&[first, second], &costs).balance, 250);
    }

    /// CNF-385, LDG-75: a discharged pay-first order's first unit and setup leave accrual, and
    /// an unrelated deficiency in the same month stays accrued.
    #[test]
    fn ldg75_cnf385_order_discharge_removes_only_its_own_cost() {
        let mut first_unit = cost("2026-05", 400);
        first_unit.discharged = true;
        let mut setup = cost("2026-05", 100);
        setup.discharged = true;
        let unrelated = cost("2026-05", 120);
        let open_order = cost("2026-05", 400);
        let paid = leg(&[], &[first_unit.clone(), setup.clone(), unrelated.clone()]);
        assert_eq!((paid.balance, paid.accrual), (120, 120));
        let unpaid = leg(&[], &[first_unit, setup, unrelated, open_order]);
        assert_eq!((unpaid.balance, unpaid.accrual), (520, 520));
    }

    /// LDG-75/LDG-40: a closed outage is apportioned by month with each share rounded up; an
    /// open one makes true-up null for the months it touches and omits its currency.
    #[test]
    fn ldg75_outage_shares_round_up_per_month_and_open_outages_are_incomplete() {
        // 3,100 cents per 31-day period is 100 cents per day.
        let terms = json!({"offer":{"recurring_price":"31.00","period_seconds":31*86400},
            "rate":{"minor_scale":2}});
        let closed = Cost {
            outage: Outage::Closed {
                from: "2026-01-31T12:00:00Z".parse().unwrap(),
                until: "2026-02-01T00:00:01Z".parse().unwrap(),
                terms,
            },
            ..cost("2026-01", 52)
        };
        let shares = leg(&[], std::slice::from_ref(&closed));
        assert_eq!(
            shares.accrued,
            BTreeMap::from([("2026-01".to_owned(), 50), ("2026-02".to_owned(), 1)])
        );
        let jan = row("jan", "invoice", Some(60), Some("2026-01"));
        assert_eq!(leg(&[jan], &[closed]).balance, 61);
        let open = Cost {
            outage: Outage::Open {
                from: "2026-03-15T00:00:00Z".parse().unwrap(),
            },
            ..cost("2026-03", 0)
        };
        let costs = [cost("2026-03", 10), open];
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-03", 10, now()).unwrap(),
            None
        );
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-02", 10, now()).unwrap(),
            Some(10)
        );
        let legs = derive(&[], &costs);
        let pool = Pool {
            held_sats: 0,
            float_sats: 0,
            rates: BTreeMap::from([("EUR".to_owned(), (1, 1))]),
            halt: false,
            no_forward_exposure: false,
        };
        assert_eq!(
            coverage(&legs, &pool).omitted,
            BTreeSet::from(["EUR".to_owned()])
        );
    }

    /// CNF-311: legs are floored separately, valued at the current rate and summed with the
    /// float; an unrated currency is omitted and headroom never goes below zero.
    #[test]
    fn ldg75_cnf311_separate_floors_omission_and_headroom() {
        let rows = [
            Row {
                account: "credit".into(),
                ..row("c", "invoice", Some(-100), Some("2026-01"))
            },
            row("d", "invoice", Some(60), Some("2026-01")),
            Row {
                currency: "USD".into(),
                ..row("u", "invoice", Some(5), Some("2026-01"))
            },
        ];
        let legs = derive(&rows, &[]);
        let mut pool = Pool {
            held_sats: 200,
            float_sats: 100,
            rates: BTreeMap::from([("EUR".to_owned(), (1, 1))]),
            halt: false,
            no_forward_exposure: false,
        };
        let check = coverage(&legs, &pool);
        assert_eq!(check.required_sats, 160);
        assert_eq!(check.omitted, BTreeSet::from(["USD".to_owned()]));
        let (currencies, body) = read("a", &legs, &pool).unwrap();
        assert_eq!(currencies[0]["balance_minor"], 60);
        assert_eq!(body["headroom_sats"], 40);
        pool.held_sats = 140;
        let (_, body) = read("a", &legs, &pool).unwrap();
        assert_eq!(
            (body["headroom_sats"].clone(), body["required_sats"].clone()),
            (json!(0), json!(160))
        );
        // BTC legs are millisatoshis valued without a rate.
        let btc = derive(
            &[Row {
                currency: "BTC".into(),
                ..row("b", "invoice", Some(10_001), Some("2026-01"))
            }],
            &[],
        );
        assert_eq!(coverage(&btc, &pool).required_sats, 111);
    }

    /// LDG-40: an unrated currency is omitted whatever the sign of its balance, so a credit or
    /// zero leg cannot report the check complete.
    #[test]
    fn ldg40_unrated_credit_and_zero_legs_are_omitted() {
        let rows = [
            Row {
                currency: "USD".into(),
                ..row("u", "invoice", Some(-5), Some("2026-01"))
            },
            Row {
                currency: "GBP".into(),
                ..row("g", "invoice", Some(0), Some("2026-01"))
            },
            row("e", "invoice", Some(-7), Some("2026-01")),
        ];
        let pool = Pool {
            held_sats: 10,
            float_sats: 3,
            rates: BTreeMap::from([("EUR".to_owned(), (1, 1))]),
            halt: false,
            no_forward_exposure: false,
        };
        let check = coverage(&derive(&rows, &[]), &pool);
        assert_eq!(check.required_sats, 3);
        assert_eq!(
            check.omitted,
            BTreeSet::from(["GBP".to_owned(), "USD".to_owned()])
        );
    }

    /// LDG-40/LDG-75/WIR-54: outstanding exposure still needs LDG-20 stress valuation.
    #[test]
    fn ldg40_read_is_incomplete_while_the_stress_leg_is_omitted() {
        let rows = [row("e", "invoice", Some(10), Some("2026-01"))];
        let pool = Pool {
            held_sats: 100,
            float_sats: 3,
            rates: BTreeMap::from([("EUR".to_owned(), (1, 1))]),
            halt: false,
            no_forward_exposure: false,
        };
        let (_, body) = read("a", &derive(&rows, &[]), &pool).unwrap();
        assert_eq!(body["omitted_currencies"], json!([]));
        assert_eq!(
            (body["complete"].clone(), body["required_sats"].clone()),
            (json!(false), json!(13))
        );
    }

    /// WIR-1a: valuation never wraps; a leg too large to value fails the read and still exceeds
    /// any held amount, so the alarm comparison stays right.
    #[test]
    fn wir1a_valuation_saturates_and_fails_the_read() {
        let huge = Leg {
            balance: i128::MAX / 2,
            ..Leg::default()
        };
        let legs = BTreeMap::from([(key(), huge)]);
        let pool = Pool {
            held_sats: i64::MAX,
            float_sats: 0,
            rates: BTreeMap::from([("EUR".to_owned(), (4, 1))]),
            halt: false,
            no_forward_exposure: false,
        };
        assert!(coverage(&legs, &pool).required_sats > i128::from(i64::MAX));
        assert!(read("b", &legs, &pool).is_err());
    }

    /// WIR-1a: a true-up outside the wire's integer range is refused before it is stored.
    #[test]
    fn wir1a_true_up_outside_the_wire_range_is_refused() {
        let safe = crate::wire::SAFE_INTEGER;
        // A negative correction leaves the month's accrual below zero.
        let costs = [cost("2026-01", -10)];
        assert!(true_up(&[], &costs, &key(), "2026-01", safe, now()).is_err());
        assert_eq!(
            true_up(&[], &costs, &key(), "2026-01", safe - 10, now()).unwrap(),
            Some(safe)
        );
    }

    /// WIR-1a: beside an unrelated overflow, a row that newly leaves the range or worsens an
    /// overflow is refused and a correcting row is admitted; the deployment check counts too.
    #[test]
    fn wir1a_record_refuses_only_new_or_worse_overflows() {
        let safe = crate::wire::SAFE_INTEGER;
        let pool = |rates: &[(&str, (i128, i128))]| Pool {
            held_sats: 0,
            float_sats: 0,
            rates: rates.iter().map(|(c, r)| ((*c).to_owned(), *r)).collect(),
            halt: false,
            no_forward_exposure: false,
        };
        let costs = [Cost {
            currency: "USD".into(),
            ..cost("2026-01", (safe + 1).into())
        }];
        let refused = |before: &[Row], row: Row, pool: &Pool| {
            let after = [before, &[row]].concat();
            leaves_wire_range("a", &derive(before, &costs), &derive(&after, &costs), pool)
        };
        let bound = row("e1", "invoice", Some(safe), Some("2026-01"));
        assert!(!refused(&[], bound.clone(), &pool(&[])));
        let past = row("e2", "invoice", Some(1), Some("2026-02"));
        assert!(refused(std::slice::from_ref(&bound), past, &pool(&[])));
        let credit = Row {
            currency: "USD".into(),
            ..row("u1", "invoice", Some(-2), Some("2026-03"))
        };
        assert!(!refused(std::slice::from_ref(&bound), credit, &pool(&[])));
        // Valued at 1,000 sats per minor unit, the in-range EUR balance overflows the check.
        assert!(refused(&[], bound, &pool(&[("EUR", (1000, 1))])));
    }

    /// STO-37/LDG-75: the close writers store the sum of the monthly shares the read derives,
    /// so a straddling outage reads back exactly what was stored.
    #[test]
    fn sto37_outage_close_total_is_the_sum_of_monthly_shares() {
        let terms = json!({"offer":{"recurring_price":"31.00","period_seconds":31*86400},
            "rate":{"minor_scale":2}});
        let (from, until) = (
            "2026-01-31T11:59:59Z".parse().unwrap(),
            "2026-02-01T00:00:01Z".parse().unwrap(),
        );
        let stored = crate::pricing::outage_close_minor(&terms, from, until).unwrap();
        let closed = Cost {
            outage: Outage::Closed { from, until, terms },
            ..cost("2026-01", stored)
        };
        let read = leg(&[], &[closed]);
        assert_eq!(
            read.accrued,
            BTreeMap::from([("2026-01".to_owned(), 51), ("2026-02".to_owned(), 1)])
        );
        assert_eq!(stored, read.accrual);
    }

    /// LDG-75: a cost record without a native amount refuses the read instead of counting as
    /// zero.
    #[test]
    fn ldg75_cost_without_a_native_amount_refuses_the_read() {
        let facts = |minor: Value| {
            facts(
                &json!({"billing":[],"costs":[{"account":"a","currency":"EUR","minor":minor,
                "month":"2026-01","cause":"usage_debit","discharged":false}]}),
            )
        };
        let (_, costs) = facts(json!("11000000000000000000")).unwrap();
        assert_eq!(costs[0].minor, 11_000_000_000_000_000_000);
        assert!(facts(Value::Null).is_err());
    }
}
