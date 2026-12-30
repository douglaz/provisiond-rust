//! OVR-9/10a: the one way `api` reaches the engine. Each call writes on the caller's transaction, so
//! that the write, the money and the caller's receipt commit together (LDG-11). No signature here may
//! name a credential, a driver or a client; `tools/boundary.py` reads them.
use super::{CreateRequest, Resolution};
use crate::store::Transaction;
use anyhow::Result;
use futures_util::future::BoxFuture;
use serde_json::Value;

/// OPS-2: a customer's cancellation. The payload lives through execution; settlement purges it.
pub struct DeleteRequest<'a> {
    pub tenant: &'a str,
    pub key: &'a str,
    pub machine: &'a str,
    pub account: &'a str,
    pub external: &'a str,
    pub correlation: &'a str,
    pub body: &'a Value,
}
/// API-64/68: an operator's retry of a stalled episode, or the decision to keep its machine.
pub struct EpisodeAction<'a> {
    pub episode: &'a str,
    pub tenant: &'a str,
    pub verb: &'a str,
    pub principal: &'a str,
    pub body: &'a Value,
}

pub trait Enqueue: Send + Sync {
    /// LDG-11: opens the commitment and enqueues the create. Returns the operation's id.
    fn create<'a>(
        &self,
        tx: &'a mut Transaction,
        request: &'a CreateRequest,
    ) -> BoxFuture<'a, Result<String>>;
    /// API-7: enqueues a customer's delete. Returns the operation's id.
    fn delete<'a>(
        &self,
        tx: &'a mut Transaction,
        request: &'a DeleteRequest<'a>,
    ) -> BoxFuture<'a, Result<String>>;
    /// OPS-27: false when the operation no longer waits for this resolution.
    fn resolve<'a>(
        &self,
        tx: &'a mut Transaction,
        resolution: &'a Resolution,
    ) -> BoxFuture<'a, Result<bool>>;
    fn episode<'a>(
        &self,
        tx: &'a mut Transaction,
        action: &'a EpisodeAction<'a>,
    ) -> BoxFuture<'a, Result<()>>;
    /// WIR-39: enqueues the suspension of a tenant that this transaction suspended. Returns the operation's id.
    fn suspend<'a>(
        &self,
        tx: &'a mut Transaction,
        tenant: &'a str,
        correlation: &'a str,
        body: &'a Value,
    ) -> BoxFuture<'a, Result<String>>;
    /// API-63: records one account's status. `before` is the status this call found.
    fn account_status<'a>(
        &self,
        tx: &'a mut Transaction,
        account: &'a str,
        body: &'a Value,
        before: &'a mut Value,
    ) -> BoxFuture<'a, Result<Value>>;
}

pub struct Queue;
impl Enqueue for Queue {
    fn create<'a>(
        &self,
        tx: &'a mut Transaction,
        request: &'a CreateRequest,
    ) -> BoxFuture<'a, Result<String>> {
        Box::pin(tx.admit_create(request))
    }
    fn delete<'a>(
        &self,
        tx: &'a mut Transaction,
        request: &'a DeleteRequest<'a>,
    ) -> BoxFuture<'a, Result<String>> {
        Box::pin(tx.admit_delete(request))
    }
    fn resolve<'a>(
        &self,
        tx: &'a mut Transaction,
        resolution: &'a Resolution,
    ) -> BoxFuture<'a, Result<bool>> {
        Box::pin(tx.resolve(resolution))
    }
    fn episode<'a>(
        &self,
        tx: &'a mut Transaction,
        action: &'a EpisodeAction<'a>,
    ) -> BoxFuture<'a, Result<()>> {
        Box::pin(tx.episode_action(action))
    }
    fn suspend<'a>(
        &self,
        tx: &'a mut Transaction,
        tenant: &'a str,
        correlation: &'a str,
        body: &'a Value,
    ) -> BoxFuture<'a, Result<String>> {
        Box::pin(tx.admit_suspension(tenant, correlation, body))
    }
    fn account_status<'a>(
        &self,
        tx: &'a mut Transaction,
        account: &'a str,
        body: &'a Value,
        before: &'a mut Value,
    ) -> BoxFuture<'a, Result<Value>> {
        Box::pin(tx.record_account_status(account, body, before))
    }
}
