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

/// A current rate in satoshis per native minor unit, with `LDG-4`'s conversion haircut.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Rate {
    num: i128,
    den: i128,
    /// Absent when the stored rate does not state one; only `LDG-76`'s term needs it.
    haircut_bps: Option<i128>,
}

/// `LDG-4`: BTC legs are millisatoshis valued by the unit identity.
const BTC: Rate = Rate {
    num: 1,
    den: 1000,
    haircut_bps: Some(0),
};

/// Deployment inputs to `LDG-75`'s check.
pub(crate) struct Pool {
    /// Absent when the operator states no holding; the check is then incomplete.
    held_sats: Option<i64>,
    float_sats: i64,
    /// Available current rates by currency.
    rates: BTreeMap<String, Rate>,
    pub halt: bool,
    stress: Stress,
}

/// `LDG-76`'s inputs beyond the payables and the current rates.
#[derive(Default)]
struct Stress {
    accounts: Vec<Account>,
    obligations: Vec<Obligation>,
    balances: Vec<Balance>,
    /// D-124: a retired pay-first exposure or an unrecorded provider resource can still bill the
    /// deployment, and no input here values it. A margin that nothing states, or a stored offer
    /// without a currency, sets this too.
    unvalued: bool,
}

/// One configured provider account.
struct Account {
    id: String,
    /// `OVR-19` `bitcoin_direct`: the held bitcoin pays this account with no exchange in between.
    bitcoin_direct: bool,
    assignable: bool,
    /// D-109: sold at its offers' own conversion, which carries no haircut.
    pay_first: bool,
    margin_bps: i128,
    /// `STO-60`: the stored listing's currencies and setup fees, whatever its age.
    offers: Option<Vec<(String, bool)>>,
}

/// A machine, or a create not yet settled, with its open commitment's reserved amount.
struct Obligation {
    tenant: String,
    /// Absent when no machine or create names both; its amount is then unassigned.
    key: Option<Key>,
    /// `LDG-24`; zero for a create whose offer has a setup fee.
    margin_bps: i128,
    reserved_sats: i128,
}

/// One tenant's positive available balance (`LDG-9`).
struct Balance {
    tenant: String,
    available_sats: i128,
    /// `STO-36`.
    assigned: Vec<String>,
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

/// `LDG-76`: the satoshi loses 15% of its value, so a provider cost is divided by 0.85. A price in
/// BTC has no currency stress. Mirrors `Provisiond.Payables.stressNum` and `stressDen`.
fn shock(currency: &str) -> (i128, i128) {
    if currency == "BTC" { (1, 1) } else { (20, 17) }
}

/// `LDG-76`'s `payable_stress`, rounded up once. `None` is an overflow. Mirrors
/// `Provisiond.Payables.payableStress`.
fn payable_stress(currency: &str, balance: i128, rate: Rate) -> Option<i128> {
    let (num, den) = shock(currency);
    let cost = balance.max(0).checked_mul(rate.num)?;
    Some(ceil_div(
        cost.checked_mul(num - den)?,
        rate.den.checked_mul(den)?,
    ))
}

/// The stressed provider cost of one assigned satoshi, `s / ((1 + margin) × (1 + haircut))`.
fn stressed_cost(currency: &str, margin_bps: i128, haircut_bps: i128) -> (i128, i128) {
    let (num, den) = shock(currency);
    (
        10_000 * 10_000 * num,
        (10_000 + margin_bps) * (10_000 + haircut_bps) * den,
    )
}

/// `LDG-76`'s `balance_stress`. Mirrors `Provisiond.Payables.balanceStress`.
fn balance_stress(
    currency: &str,
    assigned: i128,
    margin_bps: i128,
    haircut_bps: i128,
) -> Option<i128> {
    let (num, den) = stressed_cost(currency, margin_bps, haircut_bps);
    Some((ceil_div(assigned.checked_mul(num)?, den) - assigned).max(0))
}

/// `LDG-76`'s `stress_sats` over what can be valued, and whether every input exists. `rate` answers
/// for a currency valued under `LDG-40`. `None` is an overflow.
fn stress(
    legs: &BTreeMap<Key, Leg>,
    inputs: &Stress,
    rate: impl Fn(&str) -> Option<Rate>,
) -> Option<(i128, bool)> {
    let declared: BTreeSet<&str> = inputs
        .accounts
        .iter()
        .filter(|a| a.bitcoin_direct)
        .map(|a| a.id.as_str())
        .collect();
    // The lowest margin in force; a setup fee passes through at cost, so it lowers it to zero.
    let mut margins: BTreeMap<Key, i128> = BTreeMap::new();
    let mut lower = |key: Key, margin: i128| {
        let lowest = margins.entry(key).or_insert(margin);
        *lowest = margin.min(*lowest);
    };
    for account in &inputs.accounts {
        for (currency, setup_fee) in account.offers.iter().flatten() {
            let margin = if *setup_fee { 0 } else { account.margin_bps };
            lower((account.id.clone(), currency.clone()), margin);
        }
    }
    for obligation in &inputs.obligations {
        if let Some(key) = &obligation.key {
            lower(key.clone(), obligation.margin_bps);
            // LDG-24: the margin is configuration, and metering uses the account's current one,
            // not the accepted one.
            if let Some(account) = inputs.accounts.iter().find(|a| a.id == key.0) {
                lower(key.clone(), account.margin_bps);
            }
        }
    }
    let pay_first: BTreeSet<&str> = inputs
        .accounts
        .iter()
        .filter(|a| a.pay_first)
        .map(|a| a.id.as_str())
        .collect();
    let haircut = |account: &str, rate: Rate| {
        if pay_first.contains(account) {
            0
        } else {
            rate.haircut_bps.unwrap_or(0)
        }
    };
    let mut complete = !inputs.unvalued
        && inputs.accounts.iter().all(|a| a.bitcoin_direct)
        && legs
            .iter()
            .all(|((account, _), leg)| leg.balance <= 0 || declared.contains(account.as_str()))
        && inputs.obligations.iter().all(|o| o.key.is_some())
        && margins
            .keys()
            .all(|(_, currency)| rate(currency).is_some_and(|r| r.haircut_bps.is_some()));

    // Every customer balance is assigned once, whole: reservations where they are owed, the rest
    // where its stressed provider cost is greatest.
    let mut assigned: BTreeMap<&Key, i128> = BTreeMap::new();
    for obligation in &inputs.obligations {
        if let Some(key) = &obligation.key {
            let sats = assigned.entry(key).or_default();
            *sats = sats.checked_add(obligation.reserved_sats)?;
        }
    }
    let occupied: BTreeSet<(&str, &Key)> = inputs
        .obligations
        .iter()
        .filter_map(|o| Some((o.tenant.as_str(), o.key.as_ref()?)))
        .collect();
    for balance in &inputs.balances {
        let reachable = |account: &Account| {
            if balance.assigned.is_empty() {
                account.assignable
            } else {
                balance.assigned.contains(&account.id)
            }
        };
        complete &= !inputs
            .accounts
            .iter()
            .any(|a| reachable(a) && a.offers.is_none());
        let mut dearest: Option<(&Key, (i128, i128))> = None;
        for (key, margin) in &margins {
            let (account, currency) = key;
            let open = occupied.contains(&(balance.tenant.as_str(), key))
                || inputs.accounts.iter().any(|a| {
                    a.id == *account
                        && reachable(a)
                        && a.offers.iter().flatten().any(|(c, _)| c == currency)
                });
            if !open || !declared.contains(account.as_str()) {
                continue;
            }
            let Some(rate) = rate(currency) else {
                continue;
            };
            let cost = stressed_cost(currency, *margin, haircut(account, rate));
            if dearest.is_none_or(|(_, (num, den))| cost.0 * den > num * cost.1) {
                dearest = Some((key, cost));
            }
        }
        match dearest {
            Some((key, _)) => {
                let sats = assigned.entry(key).or_default();
                *sats = sats.checked_add(balance.available_sats)?;
            }
            None => complete = false,
        }
    }

    let mut total = 0_i128;
    for ((account, currency), leg) in legs {
        if let Some(rate) = rate(currency).filter(|_| declared.contains(account.as_str())) {
            total = total.checked_add(payable_stress(currency, leg.balance, rate)?)?;
        }
    }
    for (key, sats) in assigned {
        let (account, currency) = key;
        if let Some(rate) = rate(currency).filter(|_| declared.contains(account.as_str())) {
            total = total.checked_add(balance_stress(
                currency,
                sats,
                margins[key],
                haircut(account, rate),
            )?)?;
        }
    }
    Some((total, complete))
}

/// `LDG-75`: `held ≥ float + Σ ceil(max(0, B) at current rate) + stress_sats`. Each leg is floored
/// at zero before valuation; BTC uses the millisatoshi identity. A currency with no current
/// rate, or with an open outage row on any account, is omitted whatever its balance (`LDG-40`),
/// never valued at a last rate. An input missing only from `LDG-76`'s term makes the check
/// incomplete and omits no currency (`WIR-54`). An incomplete result is a lower bound and cannot
/// clear a halt. An overflow is incomplete and requires more than any held amount, so it is never
/// a smaller figure and the read fails (`WIR-1a`).
pub(crate) fn coverage(legs: &BTreeMap<Key, Leg>, pool: &Pool) -> Coverage {
    let outage: BTreeSet<&str> = legs
        .iter()
        .filter(|(_, leg)| leg.open_outage.is_some())
        .map(|((_, currency), _)| currency.as_str())
        .collect();
    let rate = |currency: &str| {
        if outage.contains(currency) {
            None
        } else if currency == "BTC" {
            Some(BTC)
        } else {
            pool.rates.get(currency).copied()
        }
    };
    let omitted: BTreeSet<String> = legs
        .keys()
        .filter(|(_, currency)| rate(currency).is_none())
        .map(|(_, currency)| currency.clone())
        .collect();
    let valued = || {
        let mut required = i128::from(pool.float_sats);
        for ((_, currency), leg) in legs {
            if let Some(rate) = rate(currency) {
                let cost = leg.balance.max(0).checked_mul(rate.num)?;
                required = required.checked_add(ceil_div(cost, rate.den))?;
            }
        }
        let (stress, complete) = stress(legs, &pool.stress, rate)?;
        Some((required.checked_add(stress)?, complete))
    };
    let (required_sats, inputs) = valued().unwrap_or((i128::MAX, false));
    Coverage {
        required_sats,
        complete: pool.held_sats.is_some() && inputs && omitted.is_empty(),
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
        (i128::from(pool.held()) - required).max(0),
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
    let held = i128::from(pool.held());
    let body = json!({"held_sats":pool.held(),"required_sats":wire(check.required_sats)?,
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
            // D-181: a runway grace's cost is a closed span from its first day on, which grows.
            let span = c["cause"] == "rate_outage" || c["cause"] == "runway_grace";
            let outage = if !span {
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
    'rates',(SELECT COALESCE(jsonb_object_agg(currency,jsonb_build_array(value->'rate_num',value->'rate_den',
        value->'haircut_bps')),'{}')
        FROM provisiond.current_rates WHERE available AND jsonb_typeof(value->'rate_num')='number'
        AND jsonb_typeof(value->'rate_den')='number' AND (value->>'rate_den')::numeric>0),
    'float_sats',(SELECT COALESCE(sum(balance_after),0) FROM (SELECT DISTINCT ON (tenant_id) balance_after
        FROM provisiond.ledger_entries ORDER BY tenant_id,seq DESC) latest),
    'accounts',(SELECT COALESCE(jsonb_agg(jsonb_build_object('id',a.account,
        'kind',a.descriptor->'kind','bitcoin_direct',a.descriptor->'bitcoin_direct','assignable',a.assignable,
        'margin_bps',a.descriptor->'margin_bps','offers',(SELECT COALESCE((SELECT
            jsonb_agg(DISTINCT jsonb_build_object('currency',o->'currency','setup_fee',o->'setup_fee'))
            FROM jsonb_array_elements(l.offers) o),'[]')
            FROM provisiond.offer_listings l WHERE l.provider_account=a.account))),'[]')
        FROM provisiond.provider_accounts a),
    'machines',(SELECT COALESCE(jsonb_agg(jsonb_build_object('tenant',m.tenant_id,'account',m.provider_account,
        'currency',m.native_terms->'offer'->'currency',
        'margin_bps',m.native_terms->'pricing_descriptor'->'margin_bps',
        'reserved',COALESCE(c.reserved_sats,0))),'[]')
        FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
        WHERE m.state<>'deleted' OR c.id IS NOT NULL),
    'creates',(SELECT COALESCE(jsonb_agg(jsonb_build_object('tenant',COALESCE(o.tenant_id,c.tenant_id),
        'account',o.provider_account,
        'currency',o.request_summary->'offer'->'accepted_terms'->'offer'->'currency',
        'setup_fee',o.request_summary->'offer'->'accepted_terms'->'offer'->'setup_fee',
        'margin_bps',o.request_summary->'offer'->'accepted_terms'->'pricing_descriptor'->'margin_bps',
        'reserved',COALESCE(c.reserved_sats,0))),'[]')
        FROM (SELECT * FROM provisiond.operations WHERE kind='create'
            AND status IN ('queued','running','needs_reconciliation')) o
        FULL JOIN (SELECT * FROM provisiond.commitments WHERE state='open' AND machine_id IS NULL) c
            ON c.id=o.commitment_id),
    'balances',(SELECT COALESCE(jsonb_agg(jsonb_build_object('tenant',b.tenant_id,
        'available',b.balance_after-COALESCE(c.reserved,0),'assigned',(SELECT COALESCE(jsonb_agg(
            t.provider_account),'[]') FROM provisiond.tenant_provider_accounts t WHERE t.tenant_id=b.tenant_id))),'[]')
        FROM (SELECT DISTINCT ON (tenant_id) tenant_id,balance_after
            FROM provisiond.ledger_entries ORDER BY tenant_id,seq DESC) b
        LEFT JOIN (SELECT tenant_id,sum(reserved_sats) AS reserved FROM provisiond.commitments
            WHERE state='open' GROUP BY tenant_id) c ON c.tenant_id=b.tenant_id
        WHERE b.balance_after>COALESCE(c.reserved,0)),
    'unvalued_exposure',EXISTS(SELECT FROM provisiond.pay_first_open_exposures)
        OR EXISTS(SELECT FROM provisiond.cleanup_reports WHERE resource_kind<>'key'),
    'halt',(SELECT solvency_halt FROM provisiond.funding_health WHERE singleton),
    'holdings',(SELECT to_jsonb(h) FROM provisiond.current_holdings h),
    'credited_since',(SELECT COALESCE(sum(p.amount_sats),0) FROM provisiond.payments p,
        provisiond.current_holdings h WHERE p.created_at>=h.read_at),
    'now',to_jsonb(statement_timestamp()))";

impl Pool {
    fn held(&self) -> i64 {
        self.held_sats.unwrap_or(0)
    }
}

/// The pool inputs from the facts statement.
pub(crate) fn pool(value: &Value, held_sats: Option<i64>) -> Result<Pool> {
    let rates = value["rates"]
        .as_object()
        .context("rates")?
        .iter()
        .filter_map(|(currency, terms)| {
            let rate = Rate {
                num: terms[0].as_i64().filter(|n| *n > 0)?.into(),
                den: terms[1].as_i64().filter(|n| *n > 0)?.into(),
                haircut_bps: basis_points(&terms[2]),
            };
            Some((currency.clone(), rate))
        })
        .collect();
    Ok(Pool {
        held_sats,
        float_sats: value["float_sats"].as_i64().context("float")?,
        rates,
        halt: value["halt"].as_bool().context("missing funding health")?,
        stress: stress_inputs(value)?,
    })
}

fn basis_points(value: &Value) -> Option<i128> {
    value
        .as_i64()
        .filter(|n| (0..=10_000).contains(n))
        .map(i128::from)
}

/// `LDG-76`'s inputs from the facts statement. A margin nothing states counts as zero, which asks
/// for the most cover, and keeps the check incomplete. So does a stored offer that names no currency.
/// An unreadable setup fee counts as one.
fn stress_inputs(value: &Value) -> Result<Stress> {
    let rows = |name: &'static str| value[name].as_array().context(name);
    let text = |v: &Value| v.as_str().map(str::to_owned).context("stress identifier");
    let unstated = std::cell::Cell::new(false);
    let margin = |v: &Value| {
        basis_points(v).unwrap_or_else(|| {
            unstated.set(true);
            0
        })
    };
    let setup_fee = |v: &Value| {
        v.as_str()
            .is_none_or(|fee| fee.bytes().any(|b| !matches!(b, b'0' | b'.')))
    };
    let accounts = rows("accounts")?
        .iter()
        .map(|a| {
            let offers = match &a["offers"] {
                Value::Null => None,
                offers => Some(
                    offers
                        .as_array()
                        .context("stored listing")?
                        .iter()
                        .filter_map(|o| {
                            let currency = o["currency"].as_str();
                            unstated.set(unstated.get() || currency.is_none());
                            Some((currency?.to_owned(), setup_fee(&o["setup_fee"])))
                        })
                        .collect(),
                ),
            };
            Ok(Account {
                id: text(&a["id"])?,
                bitcoin_direct: a["bitcoin_direct"] == true,
                assignable: a["assignable"] == true,
                pay_first: a["kind"] == "lnvps",
                margin_bps: margin(&a["margin_bps"]),
                offers,
            })
        })
        .collect::<Result<_>>()?;
    let obligation = |o: &Value, setup_fee: bool| {
        Ok(Obligation {
            tenant: text(&o["tenant"])?,
            key: o["account"]
                .as_str()
                .zip(o["currency"].as_str())
                .map(|(account, currency)| (account.to_owned(), currency.to_owned())),
            margin_bps: if setup_fee {
                0
            } else {
                margin(&o["margin_bps"])
            },
            reserved_sats: o["reserved"].as_i64().context("reserved amount")?.into(),
        })
    };
    let machines = rows("machines")?.iter().map(|m| obligation(m, false));
    let creates = rows("creates")?
        .iter()
        .map(|c| obligation(c, setup_fee(&c["setup_fee"])));
    let obligations = machines.chain(creates).collect::<Result<_>>()?;
    let balances = rows("balances")?
        .iter()
        .map(|b| {
            Ok(Balance {
                tenant: text(&b["tenant"])?,
                available_sats: b["available"].as_i64().context("available balance")?.into(),
                assigned: b["assigned"]
                    .as_array()
                    .context("assigned accounts")?
                    .iter()
                    .map(text)
                    .collect::<Result<_>>()?,
            })
        })
        .collect::<Result<_>>()?;
    Ok(Stress {
        accounts,
        obligations,
        balances,
        unvalued: value["unvalued_exposure"] == true || unstated.get(),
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
    fn rate(num: i128, den: i128, haircut_bps: i128) -> Rate {
        Rate {
            num,
            den,
            haircut_bps: Some(haircut_bps),
        }
    }
    /// One declared account whose offers, by currency and setup fee, are `EUR` at zero margin.
    fn stated(held: i64, float: i64, rates: &[(&str, Rate)]) -> Pool {
        Pool {
            held_sats: Some(held),
            float_sats: float,
            rates: rates.iter().map(|(c, r)| ((*c).to_owned(), *r)).collect(),
            halt: false,
            stress: Stress {
                accounts: vec![account("a", 0, Some(&[("EUR", false)]))],
                balances: vec![balance("t", float.into(), &["a"])],
                ..Stress::default()
            },
        }
    }
    fn account(id: &str, margin_bps: i128, offers: Option<&[(&str, bool)]>) -> Account {
        Account {
            id: id.into(),
            bitcoin_direct: true,
            assignable: true,
            pay_first: false,
            margin_bps,
            offers: offers.map(|o| o.iter().map(|(c, fee)| ((*c).to_owned(), *fee)).collect()),
        }
    }
    fn balance(tenant: &str, available_sats: i128, assigned: &[&str]) -> Balance {
        Balance {
            tenant: tenant.into(),
            available_sats,
            assigned: assigned.iter().map(|a| (*a).to_owned()).collect(),
        }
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
        let pool = stated(0, 0, &[("EUR", rate(1, 1, 0))]);
        assert_eq!(
            coverage(&legs, &pool).omitted,
            BTreeSet::from(["EUR".to_owned()])
        );
    }

    /// CNF-311: legs are floored separately, valued at the current rate and summed with the float
    /// and the stress; an unrated currency is omitted and headroom never goes below zero.
    #[test]
    fn ldg75_cnf311_separate_floors_omission_and_headroom() {
        let mut rows = vec![
            Row {
                account: "credit".into(),
                ..row("c", "invoice", Some(-100), Some("2026-01"))
            },
            row("d", "invoice", Some(60), Some("2026-01")),
        ];
        let mut pool = stated(200, 100, &[("EUR", rate(1, 1, 0))]);
        let check = coverage(&derive(&rows, &[]), &pool);
        // Stress 11 on the payable and 18 on the balance.
        assert_eq!((check.required_sats, check.complete), (189, true));
        let (currencies, body) = read("a", &derive(&rows, &[]), &pool).unwrap();
        assert_eq!(currencies[0]["balance_minor"], 60);
        assert_eq!(body["headroom_sats"], 11);
        // Drawing before the payment is recorded fails the check; recording it first passes.
        pool.held_sats = Some(140);
        let (_, body) = read("a", &derive(&rows, &[]), &pool).unwrap();
        assert_eq!(
            (body["headroom_sats"].clone(), body["required_sats"].clone()),
            (json!(0), json!(189))
        );
        let paid = [rows.clone(), vec![row("p", "payment", Some(60), None)]].concat();
        assert_eq!(coverage(&derive(&paid, &[]), &pool).required_sats, 118);
        // An unrated currency is omitted from every leg.
        rows.push(Row {
            currency: "USD".into(),
            ..row("u", "invoice", Some(5), Some("2026-01"))
        });
        let check = coverage(&derive(&rows, &[]), &pool);
        assert_eq!((check.required_sats, check.complete), (189, false));
        assert_eq!(check.omitted, BTreeSet::from(["USD".to_owned()]));
        // BTC legs are millisatoshis valued without a rate and without currency stress.
        let btc = derive(
            &[Row {
                currency: "BTC".into(),
                ..row("b", "invoice", Some(10_001), Some("2026-01"))
            }],
            &[],
        );
        assert_eq!(coverage(&btc, &pool).required_sats, 111 + 18);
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
        let pool = stated(10, 3, &[("EUR", rate(1, 1, 0))]);
        let check = coverage(&derive(&rows, &[]), &pool);
        assert_eq!((check.required_sats, check.complete), (4, false));
        assert_eq!(
            check.omitted,
            BTreeSet::from(["GBP".to_owned(), "USD".to_owned()])
        );
    }

    /// LDG-76: values computed by `Provisiond.Payables.payableStress` and `balanceStress` (D-124).
    #[test]
    fn ldg76_stress_mirrors_the_lean_model() {
        // (currency, payable, rate, assigned, margin, haircut, payable stress, balance stress)
        for (currency, payable, num, den, assigned, margin, haircut, payable_part, balance_part) in [
            ("EUR", 0, 1, 1, 0, 0, 0, 0, 0),
            ("EUR", -5, 1, 1, 100, 0, 0, 0, 18),
            ("EUR", 60, 1, 1, 100, 0, 0, 11, 18),
            ("EUR", 100, 1, 1, 100, 0, 0, 18, 18),
            ("EUR", 200_000, 1, 1, 1_000_000, 1000, 500, 35_295, 18_590),
            ("EUR", 200_000, 1, 1, 1_000_000, 0, 500, 35_295, 120_449),
            ("EUR", 1, 1, 1, 1, 0, 0, 1, 1),
            ("EUR", 17, 1, 1, 17, 0, 0, 3, 3),
            ("EUR", 18, 1, 1, 18, 0, 0, 4, 4),
            (
                "EUR",
                12_345,
                1_000_000,
                42_283,
                987_654_321,
                1500,
                250,
                51_523,
                0,
            ),
            ("EUR", 7, 10, 3, 999_999, 1765, 0, 5, 0),
            ("EUR", 7, 10, 3, 999_999, 1764, 0, 5, 61),
            ("EUR", 1000, 3, 7, 5000, 10_000, 10_000, 76, 0),
            (
                "EUR",
                9_007_199_254_740_991,
                1000,
                1,
                9_007_199_254_740_991,
                1,
                1,
                1_589_505_750_836_645_471,
                1_587_386_727_694_299,
            ),
            ("BTC", 200_000_000, 1, 1000, 1_000_000, 1000, 0, 0, 0),
            ("BTC", 10_001, 1, 1000, 100, 0, 0, 0, 0),
        ] {
            assert_eq!(
                (
                    payable_stress(currency, payable, rate(num, den, haircut)),
                    balance_stress(currency, assigned, margin, haircut)
                ),
                (Some(payable_part), Some(balance_part)),
                "{currency} {payable} {num}/{den} {assigned} {margin} {haircut}"
            );
        }
    }

    /// LDG-76's worked example, and CNF-311's setup-fee, undeclared, BTC and assignment arms.
    #[test]
    fn ldg76_cnf311_assigns_each_balance_once_among_declared_accounts() {
        let legs = derive(&[row("p", "invoice", Some(200_000), Some("2026-01"))], &[]);
        let pool = |accounts: Vec<Account>| {
            let mut pool = stated(0, 1_000_000, &[("EUR", rate(1, 1, 500))]);
            pool.stress.accounts = accounts;
            pool
        };
        let verdict = |pool: &Pool| {
            let check = coverage(&legs, pool);
            assert!(check.omitted.is_empty());
            (check.required_sats, check.complete)
        };
        let eur = || account("a", 1000, Some(&[("EUR", false)]));
        assert_eq!(verdict(&pool(vec![eur()])), (1_253_885, true));
        // A setup fee passes through at cost, so it removes the margin's cover.
        let fee = account("a", 1000, Some(&[("EUR", false), ("EUR", true)]));
        assert_eq!(
            verdict(&pool(vec![fee])),
            (1_200_000 + 35_295 + 120_449, true)
        );
        let undeclared = Account {
            bitcoin_direct: false,
            ..eur()
        };
        assert_eq!(verdict(&pool(vec![undeclared])), (1_200_000, false));
        assert_eq!(
            verdict(&pool(vec![account("a", 1000, None)])),
            (1_235_295, false)
        );
        // Another account a tenant cannot reach still needs its own declaration.
        let other = Account {
            bitcoin_direct: false,
            ..account("b", 0, Some(&[]))
        };
        assert_eq!(verdict(&pool(vec![eur(), other])), (1_253_885, false));

        // The whole balance goes to the currency with the greatest stressed cost, once.
        let btc = || account("b", 0, Some(&[("BTC", false)]));
        let mut both = pool(vec![eur(), btc()]);
        both.stress.balances = vec![balance("t", 1_000_000, &["a", "b"])];
        assert_eq!(verdict(&both), (1_253_885, true));
        both.stress.balances = vec![balance("t", 1_000_000, &["b"])];
        assert_eq!(verdict(&both), (1_235_295, true));
        // With no assignment, every assignable account is open; a machine opens its own.
        both.stress.balances = vec![balance("t", 1_000_000, &[])];
        assert_eq!(verdict(&both), (1_253_885, true));
        both.stress.accounts[0].assignable = false;
        assert_eq!(verdict(&both), (1_235_295, true));
        let obligation = |reserved_sats| Obligation {
            tenant: "t".into(),
            key: Some(key()),
            margin_bps: 1000,
            reserved_sats,
        };
        both.stress.obligations = vec![obligation(0)];
        assert_eq!(verdict(&both), (1_253_885, true));

        // A reservation moves inside the balance and is not counted again. Its create keeps its
        // terms after the listing drops the offer.
        let mut committed = pool(vec![eur()]);
        committed.stress.obligations = vec![obligation(400_000)];
        committed.stress.balances = vec![balance("t", 600_000, &["a"])];
        assert_eq!(verdict(&committed), (1_253_885, true));
        committed.stress.obligations = vec![obligation(1_000_000)];
        committed.stress.balances.clear();
        committed.stress.accounts[0].offers = Some(vec![]);
        assert_eq!(verdict(&committed), (1_253_885, true));
        // A balance with nothing open to it, and a reservation nothing names, are incomplete.
        committed.stress.obligations.clear();
        committed.stress.balances = vec![balance("t", 1_000_000, &["a"])];
        assert_eq!(verdict(&committed), (1_235_295, false));
        committed.stress.balances.clear();
        committed.stress.obligations = vec![Obligation {
            key: None,
            ..obligation(1_000_000)
        }];
        assert_eq!(verdict(&committed), (1_235_295, false));
    }

    /// One declared EUR account in the facts statement's own form, at a margin of 1000 and a
    /// haircut of 500 basis points, with a balance of 1,000,000 sats.
    fn stress_facts() -> Value {
        json!({"rates":{"EUR":[1,1,500]},"float_sats":1_000_000,"halt":true,
            "unvalued_exposure":false,"machines":[],"creates":[],
            "accounts":[{"id":"a","kind":"local_simulator","bitcoin_direct":true,"assignable":true,
                "margin_bps":1000,"offers":[{"currency":"EUR","setup_fee":"0"}]}],
            "balances":[{"tenant":"t","available":1_000_000,"assigned":["a"]}]})
    }
    fn stressed(facts: &Value) -> (i128, bool) {
        let check = coverage(&BTreeMap::new(), &pool(facts, Some(0)).unwrap());
        assert!(check.omitted.is_empty());
        (check.required_sats, check.complete)
    }

    /// LDG-24/76: a machine is metered at its account's current margin, so a margin lowered after
    /// the sale is in force for it even when the listing no longer names its currency.
    #[test]
    fn ldg76_a_lowered_margin_is_in_force_for_existing_machines_and_creates() {
        let mut facts = stress_facts();
        assert_eq!(stressed(&facts), (1_018_590, true));
        facts["accounts"][0]["offers"] = json!([]);
        facts["balances"] = json!([]);
        for kind in ["machines", "creates"] {
            let mut facts = facts.clone();
            facts[kind] = json!([{"tenant":"t","account":"a","currency":"EUR","setup_fee":"0",
                "margin_bps":1000,"reserved":1_000_000}]);
            assert_eq!(stressed(&facts), (1_018_590, true), "{kind}");
            facts["accounts"][0]["margin_bps"] = json!(0);
            assert_eq!(stressed(&facts), (1_120_449, true), "{kind}");
            // A raised margin leaves the accepted one in force for a create not yet settled.
            facts["accounts"][0]["margin_bps"] = json!(2000);
            assert_eq!(stressed(&facts), (1_018_590, true), "{kind}");
        }
    }

    /// LDG-4/76, D-109: a pay-first account sells at its offer's own conversion, which has no
    /// haircut, so the current rate's haircut covers none of its cost.
    #[test]
    fn ldg76_a_pay_first_account_has_no_haircut_to_cover_its_cost() {
        let mut facts = stress_facts();
        facts["accounts"][0]["kind"] = json!("lnvps");
        assert_eq!(stressed(&facts), (1_069_519, true));
    }

    /// LDG-40/76: a stored offer whose currency cannot be read keeps the check incomplete. It does
    /// not stop the check, which would leave a shortfall without its halt.
    #[test]
    fn ldg76_an_offer_without_a_currency_is_incomplete_and_still_checked() {
        for offer in [
            json!({"setup_fee":"0"}),
            json!({"currency":7,"setup_fee":"0"}),
        ] {
            let mut facts = stress_facts();
            facts["accounts"][0]["offers"]
                .as_array_mut()
                .unwrap()
                .push(offer);
            assert_eq!(stressed(&facts), (1_018_590, false));
        }
    }

    /// LDG-76/WIR-54: an input missing only from the stress term lists no omitted currency, and an
    /// unstated holding or an unvalued exposure is incomplete too.
    #[test]
    fn ldg76_missing_inputs_are_incomplete_without_an_omitted_currency() {
        let none = BTreeMap::new();
        let mut pool = stated(100, 0, &[]);
        assert_eq!(
            coverage(&none, &pool),
            Coverage {
                required_sats: 0,
                complete: false,
                omitted: BTreeSet::new()
            },
            "the listed currency has no current rate"
        );
        pool = stated(100, 0, &[("EUR", rate(1, 1, 0))]);
        assert!(coverage(&none, &pool).complete);
        pool.rates.get_mut("EUR").unwrap().haircut_bps = None;
        assert!(!coverage(&none, &pool).complete);
        pool.rates.insert("EUR".into(), rate(1, 1, 0));
        pool.stress.unvalued = true;
        assert!(!coverage(&none, &pool).complete);
        pool.stress.unvalued = false;
        pool.held_sats = None;
        assert!(!coverage(&none, &pool).complete);
    }

    /// WIR-1a/LDG-76: valuation never wraps; a leg too large to value is incomplete, fails the read
    /// and still exceeds any held amount, so the alarm comparison stays right.
    #[test]
    fn wir1a_valuation_saturates_and_fails_the_read() {
        let huge = Leg {
            balance: i128::MAX / 2,
            ..Leg::default()
        };
        let legs = BTreeMap::from([(key(), huge)]);
        let mut pool = stated(i64::MAX, 0, &[("EUR", rate(4, 1, 0))]);
        let check = coverage(&legs, &pool);
        assert_eq!((check.required_sats, check.complete), (i128::MAX, false));
        assert!(read("b", &legs, &pool).is_err());
        // The payable alone still fits; only its stress overflows (LDG-76).
        pool.rates.insert("EUR".into(), rate(2, 1, 0));
        let check = coverage(&legs, &pool);
        assert_eq!((check.required_sats, check.complete), (i128::MAX, false));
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
        let pool = |rates: &[(&str, Rate)]| stated(0, 0, rates);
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
        assert!(refused(&[], bound, &pool(&[("EUR", rate(1000, 1, 0))])));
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
