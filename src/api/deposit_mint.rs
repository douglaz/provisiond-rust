//! LDG-46, API-7 and STO-55: serialize authorization and the key, then call the rail without
//! a checkout. A compare-and-swap on the attempt fences delayed and interrupted callers.
use super::*;

const WATCH_SLOT_LOCK: &str = "SELECT pg_advisory_xact_lock(1347572816,3)";

pub(super) struct Limits {
    pending: i64,
    active: i64,
}

impl Limits {
    pub(super) fn load() -> Result<Self> {
        let limit =
            |name, default| crate::environment::positive(name, default, 1000).map(|n| n as i64);
        Ok(Self {
            pending: limit("PROVISIOND_PENDING_DEPOSIT_LIMIT", 2)?,
            active: limit("PROVISIOND_ACTIVE_DEPOSIT_LIMIT", 10)?,
        })
    }

    pub(super) async fn check(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        status: &str,
    ) -> Result<()> {
        let open: i64 = tx.rows(
            "SELECT (SELECT count(*) FROM provisiond.deposits d
                WHERE d.tenant_id=$1 AND d.expires_at>statement_timestamp() AND NOT d.lightning_final
                  AND NOT EXISTS (SELECT FROM provisiond.payments p WHERE p.deposit_id=d.id))
              + (SELECT count(*) FROM provisiond.deposit_mints m WHERE m.tenant_id=$1 AND m.bridge_until>statement_timestamp())",
            &[&tenant],
        ).await?[0].get(0);
        let limit = if status == "pending" {
            self.pending
        } else {
            self.active
        };
        if open >= limit {
            return Err(Error::new(
                "rate_limited",
                "too many open deposits",
                true,
                json!({"reason":"open_deposit_limit","limit":limit,"retry_after_ms":1000}),
            )
            .into());
        }
        Ok(())
    }
}

pub(super) async fn vacant(
    tx: &mut Transaction,
    tenant: &str,
    key: &str,
    fingerprint: &str,
) -> Result<()> {
    let rows = tx.rows(
        "SELECT fingerprint FROM provisiond.deposit_mints WHERE tenant_id=$1 AND key=$2 AND bridge_until>statement_timestamp()",
        &[&tenant,&key],
    ).await?;
    if let Some(row) = rows.first() {
        let saved: &str = row.get(0);
        if saved != fingerprint {
            return Err(Error::conflict(Reason::IdempotencyMismatch).into());
        }
        return Err(in_progress().into());
    }
    Ok(())
}

fn in_progress() -> Error {
    Error::new(
        "rate_limited",
        "deposit mint in progress",
        true,
        json!({"reason":"deposit_mint_in_progress","retry_after_ms":1000}),
    )
}

pub(super) struct Request<'a> {
    pub tenant: &'a str,
    pub key: &'a str,
    pub fingerprint: &'a str,
    pub status: &'a str,
    pub amount: i64,
}

impl State {
    pub(super) async fn deposit_request(
        &self,
        mut tx: Transaction,
        deposit: deposit_mint::Request<'_>,
        audit: &Audit,
        correlation: &str,
    ) -> Result<(u16, Value)> {
        let deposit_mint::Request {
            tenant,
            key,
            fingerprint,
            status,
            amount,
        } = deposit;
        let lightning = matches!(&*self.rail, funding::Rail::Lightning(_));
        let expiry = self.deposit_expiry(&mut tx, tenant, status).await?;
        self.deposit_limits.check(&mut tx, tenant, status).await?;
        let id = uuid::Uuid::new_v4().to_string();
        let component = self.store.component();
        let to = if let funding::Rail::Simulator(_) = &*self.rail {
            funding::simulated(&id, Self::derivation_index(&mut tx).await?, amount, expiry)
        } else {
            ensure!(
                amount <= funding::nodes::LARGEST_SATS,
                Error::field("/amount_sats")
            );
            if lightning {
                // The watch set is shared by tenants and includes unresolved expired invoices.
                // Serialize reservations of its last slots with each other across API replicas.
                tx.rows(WATCH_SLOT_LOCK, &[]).await?;
                let counts = tx.rows(
                    "WITH slots AS (
                       SELECT tenant_id FROM provisiond.deposits WHERE lightning_only AND NOT lightning_final
                       UNION ALL SELECT tenant_id FROM provisiond.deposit_mints WHERE bridge_until>statement_timestamp())
                     SELECT count(*), count(*) FILTER (WHERE t.status='pending'),
                       EXISTS (SELECT FROM provisiond.machines WHERE tenant_id=$1 AND state<>'deleted')
                     FROM slots LEFT JOIN provisiond.tenants t ON t.id=slots.tenant_id",
                    &[&tenant],
                ).await?;
                let live: i64 = counts[0].get(0);
                let pending: i64 = counts[0].get(1);
                let limit = funding::lightning::WATCH_LIMIT;
                // D-212: the last quarter is for those who would lose a machine without a payment.
                let keeps_machine: bool = counts[0].get(2);
                if live >= limit
                    || !keeps_machine && live >= limit / 4 * 3
                    || status == "pending" && pending >= limit / 2
                {
                    return Err(Error::new(
                        "overloaded",
                        "Lightning deposit watch is full",
                        true,
                        json!({"retry_after_ms":3000}),
                    )
                    .into());
                }
            }
            let index = Self::derivation_index(&mut tx).await?;
            let attempt = uuid::Uuid::new_v4().to_string();
            let deadline = tokio::time::Instant::now() + Duration::from_secs(15);
            tx.rows("INSERT INTO provisiond.deposit_mints(tenant_id,key,fingerprint,attempt,bridge_until)
                VALUES($1,$2,$3,$4::text::uuid,clock_timestamp()+interval '15 seconds')
                ON CONFLICT(tenant_id,key) DO UPDATE SET fingerprint=EXCLUDED.fingerprint,
                    attempt=EXCLUDED.attempt,bridge_until=EXCLUDED.bridge_until RETURNING attempt",
                &[&tenant,&key,&fingerprint,&attempt]).await?;
            ensure!(
                component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                "deposit mint reservation unacknowledged"
            );
            ensure!(tokio::time::Instant::now() < deadline, in_progress());
            let minted = tokio::time::timeout_at(deadline, async {
                let _call = component.external(crate::store::ExternalKind::Rail)?;
                match &*self.rail {
                    funding::Rail::Nodes(nodes) => nodes.mint(amount, expiry, index).await,
                    funding::Rail::Lightning(lnd) => lnd.mint(amount, expiry, index).await,
                    funding::Rail::Simulator(_) => unreachable!(),
                }
            })
            .await
            .map_err(|_| in_progress())?;
            tx = component.begin().await?;
            tx.serialize_tenants(&[tenant]).await?;
            if lightning {
                tx.rows(WATCH_SLOT_LOCK, &[]).await?;
            }
            let held = tx.rows("DELETE FROM provisiond.deposit_mints WHERE tenant_id=$1 AND key=$2
                AND attempt=$3::text::uuid AND bridge_until>statement_timestamp() RETURNING attempt",
                &[&tenant,&key,&attempt]).await?;
            if held.is_empty() {
                return Err(in_progress().into());
            }
            let minted = match minted {
                Ok(minted) => minted,
                Err(error) => {
                    (self.trace)(
                        json!({"event":"deposit_mint_failed","error":format!("{error:#}")}),
                    );
                    ensure!(
                        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                        "failed mint reservation release unacknowledged"
                    );
                    return Err(Error::new(
                        "network",
                        "The payment rail did not make a deposit. Retry this request.",
                        true,
                        json!({}),
                    )
                    .into());
                }
            };
            let status = self.tenant_status(&mut tx, tenant).await?;
            let latest = self.deposit_expiry(&mut tx, tenant, &status).await?;
            ensure!(
                minted.expires <= latest && minted.expires > auth::now(),
                Error::conflict(Reason::SignupWindowClosed)
            );
            minted
        };
        let body = funding::deposit_body(&id, &to, amount, &self.rail, &self.p);
        tx.rows(
            "INSERT INTO provisiond.deposits(id,tenant_id,requested_sats,payment_hash,address,
            derivation_index,idempotency_key,expires_at,invoice,lightning_only)
            VALUES($1::text::uuid,$2,$3,$4,$5,$9,$6,$7::text::timestamptz,$8,$10) RETURNING id",
            &[
                &id,
                &tenant,
                &amount,
                &to.payment_hash,
                &to.address,
                &key,
                &auth::time(to.expires),
                &to.invoice,
                &to.index,
                &lightning,
            ],
        )
        .await?;
        tx.rows(
            "INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,
            resource_kind,resource_id,status,response_body,expires_at)
            VALUES('tenant',$1,$2,$3,'deposit',$4::text::uuid,200,$5::text::jsonb,
                transaction_timestamp()+$6::bigint*interval '1 second') RETURNING resource_id",
            &[
                &tenant,
                &key,
                &fingerprint,
                &id,
                &body.to_string(),
                &self.p.n("receipt_seconds"),
            ],
        )
        .await?;
        self.commit_request(&component, tx, audit, correlation)
            .await?;
        // STO-7: expose the new destination only after a checked receipt read.
        self.receipt(tenant, key, fingerprint, None)
            .await?
            .context("missing deposit receipt")
    }
}
