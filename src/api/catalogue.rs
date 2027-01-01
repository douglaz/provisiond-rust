use super::{State, gate, pricing};
use crate::wire::Error;
use anyhow::{Context, Result};
use serde_json::{Value, json};
use std::collections::BTreeMap;

impl State {
    // WIR-29: the operator inventory includes the status of every configured account.
    pub(super) async fn operator_providers(&self) -> Result<Value> {
        let accounts: Vec<_> = self.catalog.keys().collect();
        let mut result = self
            .store
            .value(
                r"SELECT jsonb_build_object('providers',COALESCE(jsonb_agg(jsonb_build_object(
                'account', provider_account, 'status', status
            ) ORDER BY provider_account), '[]'::jsonb))::text
            FROM provisiond.provider_account_status
            WHERE $1::text::jsonb ? provider_account",
                &[&json!(accounts).to_string()],
            )
            .await?;
        for provider in result["providers"]
            .as_array_mut()
            .context("provider list")?
        {
            let account = provider["account"].as_str().context("provider account")?;
            let descriptor = self.catalog.get(account).context("configured descriptor")?;
            provider["kind"] = descriptor["kind"].clone();
            provider["capabilities"] = descriptor["capabilities"].clone();
        }
        Ok(result)
    }

    // WIR-29/30: both customer routes use assigned healthy accounts and
    // build rows from the same stored listing and customer price shape.
    pub(super) async fn provider_catalogue(
        &self,
        tenant: &str,
        named: Option<&str>,
        bare_metal: bool,
    ) -> Result<Value> {
        let currencies: BTreeMap<_, _> = self
            .catalog
            .iter()
            .map(|(account, descriptor)| (account, descriptor["currency"].as_str()))
            .collect();
        // WIR-29: `now` is the clock that decides a create's ready_by (OPS-53).
        let read = self.store.value(
            r"SELECT jsonb_build_object('now', provisiond.wire_time(clock_timestamp()),
                'accounts', COALESCE(jsonb_agg(jsonb_build_object(
                    'account', a.provider_account, 'offers', COALESCE(l.offers, '[]'::jsonb),
                    'read_at', provisiond.wire_time(l.read_at), 'rate', r.value,
                    'rate_available', r.available,
                    'effective_visibility', ceil(COALESCE((
                        SELECT max(extract(epoch FROM o.observed_at-o.dispatched_at))
                        FROM provisiond.provider_observations o WHERE o.provider_account=a.provider_account
                    ), 0))
                ) ORDER BY a.provider_account), '[]'::jsonb))::text
                FROM provisiond.tenant_provider_accounts a
                JOIN provisiond.provider_account_status s USING (provider_account)
                LEFT JOIN provisiond.offer_listings l USING (provider_account)
                LEFT JOIN provisiond.current_rates r ON r.currency=($3::text::jsonb->>a.provider_account)
                WHERE a.tenant_id=$1 AND s.status='healthy'
                  AND $3::text::jsonb ? a.provider_account
                  AND ($2::text IS NULL OR a.provider_account=$2)",
            &[&tenant, &named, &json!(currencies).to_string()],
        ).await?;
        let rows = read["accounts"].as_array().context("provider list")?;
        if named.is_some() && rows.is_empty() {
            return Err(Error::missing().into());
        }
        let now = chrono::Utc::now();
        let mut providers = Vec::new();
        let mut offers = Vec::new();
        for row in rows {
            let account = row["account"].as_str().context("provider account")?;
            let descriptor = self.catalog.get(account).context("configured descriptor")?;
            providers.push(json!({"account":account,"kind":descriptor["kind"],"capabilities":descriptor["capabilities"]}));
            let pay_first = pricing::pay_first(descriptor);
            if !pricing::has(descriptor, "list_offers") {
                if named.is_some() {
                    return Err(Error::new(
                        "unsupported",
                        "listing unavailable",
                        false,
                        json!({"provider_account":account,"capability":"list_offers"}),
                    )
                    .into());
                }
                continue;
            }
            if row["rate_available"] != true && !pay_first {
                if named.is_some() {
                    return Err(gate("rate_unavailable").into());
                }
                continue;
            }
            // PRV-36/STO-53: use the same effective wind-down window as admission.
            let descriptor = pricing::with_visibility(
                descriptor,
                row["effective_visibility"].as_i64().unwrap_or(0),
            );
            offers.extend(offer_rows(account, &descriptor, row, now, bare_metal)?);
        }
        Ok(if named.is_some() {
            json!({"offers":offers,"now":read["now"]})
        } else {
            json!({"providers":providers,"offers":offers,"now":read["now"]})
        })
    }
}

fn offer_rows(
    account: &str,
    d: &Value,
    v: &Value,
    now: chrono::DateTime<chrono::Utc>,
    bare_metal: bool,
) -> Result<Vec<Value>> {
    let pay_first = pricing::pay_first(d);
    let mut out = Vec::new();
    for o in v["offers"].as_array().context("listing")? {
        // D-223: a caller may pay before it orders, so what this account cannot order is not listed.
        let ordering = pricing::capability(o["kind"].as_str().unwrap_or(""));
        if (!bare_metal && o["kind"] == "bare_metal")
            || !pricing::has(d, ordering)
            || !crate::terms::sellable_at(o, d, now.date_naive())
        {
            continue;
        }
        let min = pricing::wind_seconds(d)?;
        let rate = if pay_first {
            // OVR-20: withhold a converted quote without a fresh approved rate.
            let Some(rate) = crate::terms::fresh_pay_first_rate(o, d, now) else {
                continue;
            };
            rate
        } else {
            v["rate"].clone()
        };
        let Ok(price) = crate::terms::customer_quote(o, d, &rate, min) else {
            continue;
        };
        // LDG-64, WIR-30: the bound does not reach a pay-first machine, whose period is already paid.
        let bound = if pay_first {
            &Value::Null
        } else {
            &d["max_rate_outage_seconds"]
        };
        let (traffic, disclosure) = pricing::traffic_disclosure(o, d);
        let unit = pricing::declared_billing_unit(o, d).context("listed billing unit")?;
        out.push(json!({"provider_account":account,"id":o["id"],"name":o["name"],"kind":o["kind"],"architecture":o["architecture"],"image":o["image"],"size":o["size"],"regions":o["regions"],"recurring_price":{"amount_sats":price.recurring_sats,"period":if pay_first {"month"} else {"hour"}},"setup_fee_sats":price.setup["sats"],"first_unit_sats":price.unit.as_ref().map_or(json!(0),|u|u["sats"].clone()),"billing_unit_seconds":unit["seconds"],"min_runway_seconds":min,"quoted_at":v["read_at"],"binding":false,"max_rate_outage_seconds":bound,"traffic_bound":traffic,"traffic_disclosure":disclosure,"install_strategies":o["install_strategies"],"max_image_bytes":null,"included_install":o["included_install"],"min_ready_seconds":o["min_ready_seconds"],"guest_requirements":o["guest_requirements"]}));
    }
    Ok(out)
}
