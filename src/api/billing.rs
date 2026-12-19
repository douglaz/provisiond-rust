//! API-66/67, WIR-53/54, STO-57, LDG-75: operator provider billing.
use super::*;
use crate::payables;

/// `WIR-1`: a UTC instant with second precision and a `Z` suffix.
fn wire_instant(value: &Value) -> Option<chrono::DateTime<chrono::Utc>> {
    let text = value.as_str()?;
    (text.len() == 20 && text.ends_with('Z'))
        .then(|| chrono::DateTime::parse_from_rfc3339(text).ok())
        .flatten()
        .map(|t| t.with_timezone(&chrono::Utc))
}

/// `LDG-68`: a UTC calendar month, `YYYY-MM`.
fn billing_period(value: &str) -> bool {
    value.len() == 7
        && value.bytes().enumerate().all(|(i, b)| match i {
            4 => b == b'-',
            _ => b.is_ascii_digit(),
        })
        && chrono::NaiveDate::parse_from_str(&format!("{value}-01"), "%Y-%m-%d").is_ok()
}

/// An opaque reference: no spaces, names or contact strings (`WIR-50`'s constraint).
fn reference(value: &Value) -> bool {
    value.as_str().is_some_and(super::operator::opaque)
}

const FIELDS: [&str; 8] = [
    "kind",
    "currency",
    "amount_minor",
    "provider_ref",
    "billing_period",
    "occurred_at",
    "voids_row_id",
    "operator_ref",
];

/// `WIR-53`/`STO-57`: every field explicit, nullable ones as `null`, and each kind's shape.
/// Unknown and invalid known members are one rejected set (`WIR-2`, `WIR-9a`).
fn validate(body: &Value) -> Result<(), Error> {
    let mut bad = wire::unknown(body, &FIELDS);
    if !body.is_object() {
        return wire::least(bad);
    }
    for field in FIELDS {
        if body.get(field).is_none() {
            bad.push(wire::pointer(field));
        }
    }
    let kind = body["kind"].as_str().unwrap_or("");
    if !matches!(kind, "invoice" | "payment" | "void") {
        bad.push("/kind".into());
    }
    if !body["currency"]
        .as_str()
        .is_some_and(|c| c.len() == 3 && c.bytes().all(|b| b.is_ascii_uppercase()))
    {
        bad.push("/currency".into());
    }
    if wire_instant(&body["occurred_at"]).is_none() {
        bad.push("/occurred_at".into());
    }
    if !reference(&body["operator_ref"]) {
        bad.push("/operator_ref".into());
    }
    let amount = body["amount_minor"].as_i64();
    let (amount_ok, reference_ok, period_ok, voids_ok) = match kind {
        "invoice" => (
            amount.is_some(),
            reference(&body["provider_ref"]),
            body["billing_period"].as_str().is_some_and(billing_period),
            body["voids_row_id"].is_null(),
        ),
        "payment" => (
            amount.is_some_and(|a| a > 0),
            reference(&body["provider_ref"]),
            body["billing_period"].is_null(),
            body["voids_row_id"].is_null(),
        ),
        "void" => (
            body["amount_minor"].is_null(),
            body["provider_ref"].is_null(),
            body["billing_period"].is_null(),
            body["voids_row_id"]
                .as_str()
                .is_some_and(|id| uuid::Uuid::parse_str(id).is_ok() && id.len() == 36),
        ),
        _ => (true, true, true, true),
    };
    for (ok, field) in [
        (amount_ok, "/amount_minor"),
        (reference_ok, "/provider_ref"),
        (period_ok, "/billing_period"),
        (voids_ok, "/voids_row_id"),
    ] {
        if !ok {
            bad.push(field.into());
        }
    }
    wire::least(bad)
}

impl State {
    /// `WIR-50`: the path names a configured provider account.
    async fn billing_account(&self, account: &str) -> Result<()> {
        let known = self
            .store
            .value(
                "SELECT to_jsonb(EXISTS(SELECT 1 FROM provisiond.provider_accounts WHERE account=$1))::text",
                &[&account],
            )
            .await?;
        if known != true {
            return Err(Error::field("/provider_account").into());
        }
        Ok(())
    }

    /// `API-67`/`WIR-54`: one read-only statement, so one snapshot; no provider call and no
    /// write. Calculations cover every row, not just the returned page.
    pub(super) async fn billing_read(
        &self,
        r: &Request,
        principal: &str,
        account: &str,
    ) -> Result<Value> {
        self.billing_account(account).await?;
        let limit = wire::page_limit(super::query(&r.target, "limit")?.as_deref())?;
        let scope = json!(["billing", principal, account]).to_string();
        let cursor = match super::query(&r.target, "cursor")? {
            Some(token) => Some(
                self.admission
                    .open(&token)
                    .and_then(|v| serde_json::from_str::<Value>(&v).ok())
                    .filter(|v| v["scope"] == scope)
                    .ok_or_else(|| Error::field("/cursor"))?,
            ),
            None => None,
        };
        let time = cursor.as_ref().and_then(|c| c["time"].as_str());
        let id = cursor.as_ref().and_then(|c| c["id"].as_str());
        let sql = format!(
            "SELECT ({facts} || jsonb_build_object(
                'page',(SELECT COALESCE(jsonb_agg(jsonb_build_object('row',provisiond.provider_billing_row(b),
                        'time',b.created_at::text,'id',b.id) ORDER BY b.created_at DESC,b.id),'[]')
                    FROM (SELECT * FROM provisiond.provider_billing b WHERE provider_account=$1
                          AND ($2::text IS NULL OR created_at<$2::text::timestamptz
                               OR (created_at=$2::text::timestamptz AND id::text>$3))
                          ORDER BY created_at DESC,id LIMIT $4) b),
                'orders',(SELECT COALESCE(jsonb_agg(body ORDER BY operation_id::text COLLATE \"C\"),'[]')
                    FROM provisiond.pay_first_billing_orders WHERE provider_account=$1)))::text",
            facts = payables::FACTS
        );
        let facts = self
            .store
            .value(&sql, &[&account, &time, &id, &(limit + 1)])
            .await?;
        let (rows, costs) = payables::facts(&facts)?;
        let pool = payables::pool(&facts, self.p.held_sats().unwrap_or(0))?;
        let legs = payables::derive(&rows, &costs);
        let (currencies, coverage, _) = payables::read(account, &legs, &pool)?;
        let mut page = facts["page"].as_array().context("billing page")?.clone();
        let more = page.len() > limit as usize;
        page.truncate(limit as usize);
        let next = more.then(|| page.last()).flatten().map(|last| {
            self.admission
                .seal(&json!({"scope":scope,"time":last["time"],"id":last["id"]}).to_string())
        });
        Ok(json!({"provider_account":account,"currencies":currencies,
            "rows":page.iter().map(|v|v["row"].clone()).collect::<Vec<_>>(),
            "next_cursor":next,"coverage":coverage,"pay_first_orders":facts["orders"]}))
    }

    /// `API-66`/`WIR-53`: record an invoice, payment or void. Synchronous, no operation, no
    /// provider call and no tenant money. Admitted during a solvency halt and without a rate.
    pub(super) async fn record_billing(
        &self,
        r: &Request,
        correlation: &str,
        principal: &str,
        account: &str,
    ) -> Result<(u16, Value)> {
        // SEC-32/39: the authenticated intent and the observed outcome, without amounts.
        let body = wire::parse(&r.body).ok();
        let field = |name: &str| body.as_ref().map_or(Value::Null, |b| b[name].clone());
        let audit = json!({"event":"operator_decision","correlation_id":correlation,
            "principal":principal,"tenant":null,"admin_override":null,"target":account,
            "target_kind":"provider_account","verb":"record-billing",
            "reason":field("operator_ref").as_str().filter(|r| super::operator::opaque(r)),
            "billing_kind":field("kind").as_str().filter(|k| matches!(*k, "invoice" | "payment" | "void")),
            "currency":field("currency").as_str().filter(|c| c.len() == 3 && c.bytes().all(|b| b.is_ascii_uppercase()))});
        let mut intent = audit.clone();
        intent["outcome"] = json!("intent");
        (self.trace)(intent);
        let mut outcome = "refused";
        let result = async {
            let key = r
                .headers
                .get("idempotency-key")
                .filter(|key| {
                    (8..=200).contains(&key.len())
                        && key
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
                })
                .ok_or_else(|| Error::field("/idempotency_key"))?;
            self.billing_account(account).await?;
            let body = wire::parse(&r.body)?;
            validate(&body)?;
            self.record_billing_transaction(r, principal, account, key, &body, &mut outcome)
                .await
        }
        .await;
        let mut event = audit;
        event["outcome"] = json!(outcome);
        event["error_kind"] = json!(
            result
                .as_ref()
                .err()
                .and_then(|error| error.downcast_ref::<Error>())
                .map(|error| error.0["kind"].clone())
        );
        (self.trace)(event);
        result
    }

    async fn record_billing_transaction(
        &self,
        r: &Request,
        principal: &str,
        account: &str,
        key: &str,
        body: &Value,
        outcome: &mut &'static str,
    ) -> Result<(u16, Value)> {
        let fingerprint = wire::fingerprint(&r.method, &r.target, body);
        let component = self.store.component();
        let mut tx = component.begin().await?;
        // API-10: one principal owns a key across all routes.
        tx.rows(
            "SELECT pg_advisory_xact_lock(1347572817,hashtext($1))",
            &[&principal],
        )
        .await?;
        let prior=tx.rows("SELECT fingerprint,status,response_body::text,expires_at<=transaction_timestamp(),provisiond.wire_time(expires_at) FROM provisiond.idempotency_records WHERE scope_kind='operator' AND scope_id=$1 AND key=$2",&[&principal,&key]).await?;
        if let Some(prior) = prior.first() {
            if prior.get::<_, String>(0) != fingerprint {
                return Err(Error::conflict("idempotency_mismatch").into());
            }
            if prior.get::<_, bool>(3) {
                return Err(Error::new(
                    "gone",
                    "receipt retention ended",
                    false,
                    json!({"retained_until":prior.get::<_, String>(4)}),
                )
                .into());
            }
            let response = (
                prior.get::<_, i32>(1) as u16,
                serde_json::from_str(&prior.get::<_, String>(2))?,
            );
            tx.rollback().await?;
            *outcome = "replayed";
            return Ok(response);
        }
        // API-66: serialize recording per account, so concurrent invoices newly cover one month
        // once in their reported true-ups and a reference or void target is checked once.
        tx.rows(
            "SELECT pg_advisory_xact_lock(1347572821,hashtext($1))",
            &[&account],
        )
        .await?;
        let kind = body["kind"].as_str().context("validated kind")?;
        let currency = body["currency"].as_str().context("validated currency")?;
        // The target's canonical lowercase id, as the facts carry it: a request may spell the
        // UUID in either case, and the simulation and the insert must name the same row.
        let mut target = None;
        if kind == "void" {
            let requested = body["voids_row_id"].as_str().context("validated target")?;
            let found=tx.rows("SELECT kind,provider_account=$2 AND currency=$3,EXISTS(SELECT 1 FROM provisiond.provider_billing v WHERE v.voids_row_id=t.id),t.id::text FROM provisiond.provider_billing t WHERE id=$1::text::uuid",&[&requested,&account,&currency]).await?;
            let Some(found) = found.first() else {
                return Err(Error::field("/voids_row_id").into());
            };
            target = Some(found.get::<_, String>(3));
            // STO-57: a void of a void or of another account/currency is invalid; a second void
            // of one target is a state conflict with no second removal.
            if found.get::<_, String>(0) == "void" || !found.get::<_, bool>(1) {
                return Err(Error::field("/voids_row_id").into());
            }
            if found.get::<_, bool>(2) {
                return Err(Error::conflict("state").into());
            }
        } else if !tx.rows("SELECT 1 FROM provisiond.provider_billing WHERE provider_account=$1 AND kind=$2 AND provider_ref=$3",&[&account,&kind,&body["provider_ref"].as_str()]).await?.is_empty() {
            // STO-57: references are reserved permanently, even after a void.
            return Err(Error::conflict("state").into());
        }
        let facts = tx
            .rows(&format!("SELECT {}::text", payables::FACTS), &[])
            .await?;
        let facts: Value = serde_json::from_str(&facts[0].get::<_, String>(0))?;
        let (mut rows, costs) = payables::facts(&facts)?;
        // WIR-1a: a row whose true-up, or whose effect on this account's derived amounts or the
        // deployment check, leaves the wire's integer range is refused, never stored.
        let refused = || {
            Error::field(if kind == "void" {
                "/voids_row_id"
            } else {
                "/amount_minor"
            })
        };
        let true_up = if kind == "invoice" {
            let now = chrono::DateTime::parse_from_rfc3339(facts["now"].as_str().context("now")?)?
                .with_timezone(&chrono::Utc);
            payables::true_up(
                &rows,
                &costs,
                &(account.to_owned(), currency.to_owned()),
                body["billing_period"]
                    .as_str()
                    .context("validated period")?,
                body["amount_minor"].as_i64().context("validated amount")?,
                now,
            )
            .map_err(|_| refused())?
        } else {
            None
        };
        let pool = payables::pool(&facts, self.p.held_sats().unwrap_or(0))?;
        let before = payables::derive(&rows, &costs);
        rows.push(payables::Row {
            id: String::new(),
            account: account.to_owned(),
            currency: currency.to_owned(),
            kind: kind.to_owned(),
            amount: body["amount_minor"].as_i64(),
            period: body["billing_period"].as_str().map(str::to_owned),
            voids: target.clone(),
        });
        if payables::leaves_wire_range(account, &before, &payables::derive(&rows, &costs), &pool) {
            return Err(refused().into());
        }
        let row = tx.rows("INSERT INTO provisiond.provider_billing AS b(provider_account,currency,kind,amount_minor,provider_ref,billing_period,occurred_at,voids_row_id,operator_ref) VALUES($1,$2,$3,$4,$5,$6,$7::text::timestamptz,$8::text::uuid,$9) RETURNING b.id::text,provisiond.provider_billing_row(b)::text",&[&account,&currency,&kind,&body["amount_minor"].as_i64(),&body["provider_ref"].as_str(),&body["billing_period"].as_str(),&body["occurred_at"].as_str(),&target,&body["operator_ref"].as_str()]).await?;
        let id: String = row[0].get(0);
        let response = json!({"row":serde_json::from_str::<Value>(&row[0].get::<_, String>(1))?,
            "true_up_minor":true_up});
        // STO-35: the row and the exact result receipt commit together.
        tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('operator',$1,$2,$3,'provider_billing',$4::text::uuid,200,$5::text::jsonb,transaction_timestamp()+$6::bigint*interval '1 second') RETURNING resource_id",&[&principal,&key,&fingerprint,&id,&response.to_string(),&self.p.n("receipt_seconds")]).await?;
        *outcome = "uncertain";
        ensure!(
            component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "billing record unacknowledged; resend same key"
        );
        *outcome = "acknowledged";
        Ok((200, response))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn invoice() -> Value {
        json!({"kind": "invoice", "currency": "USD", "amount_minor": 4200,
            "provider_ref": "invoice-2026-09", "billing_period": "2026-09",
            "occurred_at": "2026-10-02T00:00:00Z", "voids_row_id": null,
            "operator_ref": "opref-billing-19"})
    }
    fn refused(body: Value) -> String {
        validate(&body).expect_err("refused").0["details"]["field"]
            .as_str()
            .unwrap()
            .to_owned()
    }

    /// WIR-53, STO-57, CNF-309: the fixtures validate; each kind refuses the other kinds'
    /// fields, non-positive payments and implicit nulls.
    #[test]
    fn wir53_sto57_record_fields_follow_each_kind() {
        validate(&invoice()).unwrap();
        let void = json!({"kind": "void", "currency": "USD", "amount_minor": null,
            "provider_ref": null, "billing_period": null,
            "occurred_at": "2026-10-03T00:00:00Z",
            "voids_row_id": "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11",
            "operator_ref": "opref-billing-20"});
        validate(&void).unwrap();
        let mut zero = invoice();
        zero["amount_minor"] = json!(0);
        validate(&zero).unwrap();
        let mut credit = invoice();
        credit["amount_minor"] = json!(-20);
        validate(&credit).unwrap();
        let mut payment = invoice();
        payment["kind"] = json!("payment");
        payment["billing_period"] = Value::Null;
        validate(&payment).unwrap();
        for amount in [0, -1] {
            let mut bad = payment.clone();
            bad["amount_minor"] = json!(amount);
            assert_eq!(refused(bad), "/amount_minor");
        }
        let cases: [(&str, Value, &str); 13] = [
            ("billing_period", Value::Null, "/billing_period"),
            ("billing_period", json!("2026-13"), "/billing_period"),
            ("billing_period", json!("2026- 1"), "/billing_period"),
            ("billing_period", json!(" 2026-1"), "/billing_period"),
            ("billing_period", json!("+2026-1"), "/billing_period"),
            ("billing_period", json!("-2026-1"), "/billing_period"),
            (
                "voids_row_id",
                json!("0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11"),
                "/voids_row_id",
            ),
            ("provider_ref", Value::Null, "/provider_ref"),
            ("provider_ref", json!("has space"), "/provider_ref"),
            ("currency", json!("usd"), "/currency"),
            (
                "occurred_at",
                json!("2026-10-02T00:00:00+00:00"),
                "/occurred_at",
            ),
            ("kind", json!("refund"), "/kind"),
            ("operator_ref", json!(""), "/operator_ref"),
        ];
        for (field, value, pointer) in cases {
            let mut bad = invoice();
            bad[field] = value;
            assert_eq!(refused(bad), pointer, "{field}");
        }
        let mut amount = void.clone();
        amount["amount_minor"] = json!(1);
        assert_eq!(refused(amount), "/amount_minor");
        let mut missing = invoice();
        missing.as_object_mut().unwrap().remove("voids_row_id");
        assert_eq!(refused(missing), "/voids_row_id");
        let mut unknown = invoice();
        unknown["note"] = json!("x");
        assert_eq!(refused(unknown), "/note");
    }

    /// WIR-2/WIR-9a: unknown and invalid known members form one rejected set; the least
    /// pointer names it, whichever kind of rejection it is.
    #[test]
    fn wir2_wir9a_least_pointer_spans_unknown_and_invalid_fields() {
        let mut body = invoice();
        body["amount_minor"] = json!("4200");
        body["note"] = json!("x");
        assert_eq!(refused(body.clone()), "/amount_minor");
        body["a"] = json!(1);
        assert_eq!(refused(body), "/a");
        let mut missing = invoice();
        missing.as_object_mut().unwrap().remove("currency");
        missing["zone"] = json!("x");
        assert_eq!(refused(missing), "/currency");
    }

    /// WIR-32: any base-10 integer limit is clamped to 1-200, however large; anything else is
    /// refused at `/limit`.
    #[test]
    fn wir32_limit_clamps_every_base10_integer() {
        let limit =
            |v: &str| wire::page_limit(Some(v)).map_err(|e| e.0["details"]["field"].clone());
        assert_eq!(wire::page_limit(None).unwrap(), 50);
        assert_eq!(limit("0"), Ok(1));
        assert_eq!(limit("201"), Ok(200));
        assert_eq!(limit("99999999999999999999999"), Ok(200));
        assert_eq!(limit("-99999999999999999999999"), Ok(1));
        assert_eq!(limit("+7"), Ok(7));
        for bad in ["", "-", "1.5", "1e3", "abc", " 5", "0x10"] {
            assert_eq!(limit(bad), Err(json!("/limit")), "{bad:?}");
        }
    }
}
