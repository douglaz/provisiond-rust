//! The fields used from LND's lightning.proto, invoices.proto and router.proto.
use prost::Message;

#[derive(Message)]
pub(super) struct Empty {}

#[derive(Message)]
pub(super) struct Info {
    #[prost(string, tag = "1")]
    pub key: String,
    #[prost(message, repeated, tag = "16")]
    pub chains: Vec<Chain>,
}

#[derive(Message)]
pub(super) struct Chain {
    #[prost(string, tag = "2")]
    pub network: String,
}

#[derive(Message)]
pub(super) struct Add {
    #[prost(string, tag = "1")]
    pub memo: String,
    #[prost(int64, tag = "5")]
    pub value: i64,
    #[prost(int64, tag = "11")]
    pub expiry: i64,
}

#[derive(Message)]
pub(super) struct Added {
    #[prost(bytes = "vec", tag = "1")]
    pub hash: Vec<u8>,
    #[prost(string, tag = "2")]
    pub invoice: String,
}

#[derive(Message)]
pub(super) struct Lookup {
    #[prost(bytes = "vec", tag = "2")]
    pub hash: Vec<u8>,
}

#[derive(Message)]
pub(super) struct Invoice {
    #[prost(bytes = "vec", tag = "4")]
    pub hash: Vec<u8>,
    #[prost(int64, tag = "8")]
    pub settled_at: i64,
    #[prost(string, tag = "9")]
    pub invoice: String,
    #[prost(int64, tag = "20")]
    pub paid_msat: i64,
    #[prost(int32, tag = "21")]
    pub state: i32,
}

#[derive(Message)]
pub(super) struct Balance {
    #[prost(message, tag = "3")]
    pub local: Option<Amount>,
}

#[derive(Message)]
pub(super) struct Amount {
    #[prost(uint64, tag = "1")]
    pub sat: u64,
}

#[derive(Message)]
pub(super) struct CancelProbe {
    #[prost(bytes = "vec", tag = "1")]
    pub hash: Vec<u8>,
}

#[derive(Message)]
pub(super) struct AddressProbe {
    #[prost(int32, tag = "1")]
    pub address_type: i32,
}

#[derive(Message)]
pub(super) struct PaymentProbe {
    #[prost(string, tag = "5")]
    pub invoice: String,
}

#[derive(Message)]
pub(super) struct CoinsProbe {
    #[prost(string, tag = "1")]
    pub address: String,
}

#[derive(Message)]
pub(super) struct ListProbe {
    #[prost(uint64, tag = "4")]
    pub after: u64,
    #[prost(uint64, tag = "5")]
    pub maximum: u64,
}
