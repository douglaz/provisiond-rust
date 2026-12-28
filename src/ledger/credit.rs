//! STO-30/31, LDG-47: a settled payment and its ledger credit, in one transaction.
use super::{Entry, append, serialize};
use crate::store::Transaction;
use anyhow::{Context, Result, ensure};

#[derive(Clone)]
pub struct Payment {
    pub deposit: String,
    pub rail: String,
    pub reference: String,
    pub amount_sats: i64,
    pub observed_at: String,
    pub settled_at: String,
}
/// The payment's reference is already stored for another deposit, rail or amount. Payments are kept
/// for good, so a repeat meets the same row.
#[derive(Debug)]
pub struct PaymentConflict;
impl std::fmt::Display for PaymentConflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("payment identity conflict")
    }
}
impl std::error::Error for PaymentConflict {}
impl Transaction {
    pub async fn serialize_tenants(&mut self, tenants: &[&str]) -> Result<()> {
        let result = serialize(self, tenants).await;
        self.spoil(result.is_err());
        result
    }
    pub async fn credit_payment(&mut self, p: &Payment) -> Result<String> {
        let result = self.credit_payment_inner(p).await;
        self.spoil(result.is_err());
        result
    }
    async fn credit_payment_inner(&mut self, p: &Payment) -> Result<String> {
        ensure!(
            p.amount_sats > 0 && matches!(p.rail.as_str(), "lightning" | "onchain"),
            "invalid settled payment"
        );
        let rows=self.rows("SELECT COALESCE(attributed_tenant_id,tenant_id) FROM provisiond.deposits WHERE id=$1::text::uuid",&[&p.deposit]).await?;
        let tenant: String = rows.first().context("unknown deposit")?.get(0);
        serialize(self, &[&tenant]).await?;
        let prior=self.rows("SELECT id::text,deposit_id::text,rail,amount_sats FROM provisiond.payments WHERE payment_ref=$1",&[&p.reference]).await?;
        if let Some(row) = prior.first() {
            ensure!(
                row.get::<_, String>(1) == p.deposit
                    && row.get::<_, String>(2) == p.rail
                    && row.get::<_, i64>(3) == p.amount_sats,
                PaymentConflict
            );
            return Ok(row.get(0));
        }
        let key = format!("payment:{}", p.reference);
        let (entry, _) = append(
            self,
            Entry {
                tenant: &tenant,
                key: &key,
                kind: "topup",
                amount: p.amount_sats,
                deposit: Some(&p.deposit),
                operation: None,
                machine: None,
                commitment: None,
                conversion: None,
            },
        )
        .await?;
        if crate::store::test_defect("payment_atomic") {
            return Ok(entry);
        }
        let rows=self.rows("INSERT INTO provisiond.payments(deposit_id,rail,payment_ref,amount_sats,ledger_entry_id,credited_tenant_id,observed_at,settled_at) VALUES($1::text::uuid,$2,$3,$4,$5::text::uuid,$6,$7::text::timestamptz,$8::text::timestamptz) RETURNING id::text",&[&p.deposit,&p.rail,&p.reference,&p.amount_sats,&entry,&tenant,&p.observed_at,&p.settled_at]).await?;
        Ok(rows[0].get(0))
    }
}
