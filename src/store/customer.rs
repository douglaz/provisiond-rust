//! WIR-11/15/16/25/26/27, API-54: read-only customer projections.
use super::{CloseUnlessFinished, DiscardUnlessFinished, Param, Store};
use anyhow::{Context, Result};
use serde_json::Value;
impl super::Session {
    pub async fn value(&self, sql: &str, params: &[Param<'_>]) -> Result<Value> {
        let mut guard = CloseUnlessFinished(Some(self));
        let result =
            tokio::time::timeout(self.settings.call_bound, self.client.query(sql, params)).await;
        guard.0 = None;
        match result {
            Ok(rows) => {
                let rows = rows?;
                let text: String = rows.first().context("missing read result")?.get(0);
                Ok(serde_json::from_str(&text)?)
            }
            Err(e) => {
                self.close();
                Err(e).context("read call deadline")
            }
        }
    }
}
impl super::Transaction {
    /// API-57, SEC-43, STO-36: the assignment policy. The tenant gets the healthy assignable account with the
    /// fewest tenants, or none where no such account exists.
    pub async fn assign_account(&mut self, tenant: &str) -> Result<Option<String>> {
        self.rows("SELECT pg_advisory_xact_lock(1347572815,0)", &[])
            .await?;
        let assigned=self.rows("INSERT INTO provisiond.tenant_provider_accounts(tenant_id,provider_account,policy_version) SELECT $1,a.account,'least-assigned-v1' FROM provisiond.provider_accounts a JOIN provisiond.provider_account_status s ON s.provider_account=a.account WHERE a.assignable AND s.status='healthy' ORDER BY (SELECT count(*) FROM provisiond.tenant_provider_accounts t WHERE t.provider_account=a.account),a.account LIMIT 1 FOR UPDATE OF s RETURNING provider_account",&[&tenant]).await?;
        Ok(assigned.first().map(|row| row.get(0)))
    }
}
impl Store {
    pub async fn value(&self, sql: &str, params: &[Param<'_>]) -> Result<Value> {
        self.read_session().await?.value(sql, params).await
    }
    /// STO-7: even a replay body must pass a newly sampled same-session check.
    pub async fn destination_value(&self, sql: &str, params: &[Param<'_>]) -> Result<Value> {
        let mut last = None;
        for attempt in 1..=2 {
            let mut held = DiscardUnlessFinished(Some(self.read_session().await?));
            let s = held.0.as_ref().expect("session");
            let result=async{
                let v=s.value(sql,params).await?;
                if !v.is_null() && v.get("resource_kind").is_none_or(|kind|kind=="deposit") {
                    (self.trace)(serde_json::json!({"event":"destination_read","session":s.pid,"attempt":attempt}));
                    s.check("post_read").await?;
                }
                anyhow::Ok(v)
            }.await;
            let s = held.0.take().expect("session");
            match result {
                Ok(v) => {
                    if !v.is_null() && v.get("resource_kind").is_none_or(|kind| kind == "deposit") {
                        (self.trace)(
                            serde_json::json!({"event":"destination_exposed","session":s.pid,"attempt":attempt}),
                        );
                    }
                    return Ok(v);
                }
                Err(e) => {
                    drop(s.take());
                    last = Some(e);
                }
            }
        }
        Err(last.expect("two attempts"))
    }
}
impl super::Transaction {
    /// PRV-44: the account's stated terms, with the visibility window this store has measured.
    pub async fn effective_descriptor(&mut self, account: &str) -> Result<Value> {
        let row=self.rows("SELECT descriptor::text,ceil(greatest((descriptor->>'visibility_seconds')::numeric,COALESCE((SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account=$1),0)))::bigint FROM provisiond.provider_accounts WHERE account=$1",&[&account]).await?.remove(0);
        let mut descriptor: Value = serde_json::from_str(&row.get::<_, String>(0))?;
        if descriptor["kind"] != "local_simulator" {
            descriptor = crate::terms::engine_descriptor(account, &descriptor)?;
        }
        Ok(crate::pricing::with_visibility(&descriptor, row.get(1)))
    }
}

#[cfg(feature = "store-test-hooks")]
impl Store {
    pub async fn test_overload_entry(&self, correlation: &str, key_digest: &str) -> Result<()> {
        let session = self.read_session().await?;
        session
            .query("BEGIN READ WRITE /* isolated overload sensitivity control */")
            .await?;
        (self.trace)(
            serde_json::json!({"event":"http_business_begin","correlation_id":correlation,"key_digest":key_digest,"session":session.pid,"defect":true}),
        );
        session.query("ROLLBACK").await?;
        Ok(())
    }
}
