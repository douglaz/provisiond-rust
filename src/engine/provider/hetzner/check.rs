//! D-205: what one account would sell and hold now, read once at the provider by the driver's own code.
use super::*;
use crate::{pricing, terms};

/// One line for each offer and one for the project. The client can send nothing but GET.
pub(in crate::engine) async fn read(descriptor: &Value) -> anyhow::Result<Vec<Value>> {
    use anyhow::Context as _;
    let caps = terms::caps(descriptor)?.context("account without caps")?;
    let client = Client::<false>::configured(descriptor, |_| (), |_| ())?;
    let until = || Instant::now() + client.read_bound;
    let (types, pricing) = client.catalogue(until()).await.map_err(told)?;
    let images: Vec<Image> = client
        .all("images", "&type=system", until())
        .await
        .map_err(told)?;
    let mut lines = Vec::new();
    for offer in &client.offers {
        let kind = offer.kind(&types);
        let price = kind.and_then(|kind| client.price(offer, kind, &pricing));
        let price = price.unwrap_or(Value::Null);
        let holds = price["recurring_price"]
            .as_str()
            .map(|hour| {
                let whole = terms::MONTH_HOURS.into();
                pricing::begun_cost(hour, price["month_limit"].as_str(), whole, 2)
            })
            .transpose()?
            .map(|cents| caps.servers.min(caps.month_cents / cents.max(1)));
        lines.push(json!({
            "offer": offer.id, "server_type": offer.server_type, "location": offer.location,
            "in_stock": kind.is_some_and(|kind| offer.in_stock(kind)),
            "currency": client.currency,
            "an_hour_with_address": price["recurring_price"], "a_month_at_most_with_address": price["month_limit"],
            "image": offer.image, "architecture": kind.and_then(ServerType::processor),
            // The provider has one image of a name for each architecture, and takes the one of the server type.
            "image_exists": kind.is_some_and(|kind| images.iter().any(|image| {
                image.name.as_ref() == Some(&offer.image) && image.architecture == kind.architecture
            })),
            "traffic": price["traffic_bound"], "caps_hold": holds,
        }));
    }
    let keys: Vec<SshKey> = client.all("ssh_keys", "", until()).await.map_err(told)?;
    let servers: Vec<Server> = client.all("servers", "", until()).await.map_err(told)?;
    let addresses: Vec<PrimaryIp> = client.all("primary_ips", "", until()).await.map_err(told)?;
    lines.push(json!({
        "currency": client.currency, "project_marked": keys.iter().any(|key| key.name == client.marker),
        "servers": servers.len(), "ssh_keys": keys.len(), "addresses": addresses.len(),
    }));
    Ok(lines)
}

#[derive(Deserialize)]
struct Image {
    name: Option<String>,
    architecture: String,
}

fn told(error: wire::Error) -> anyhow::Error {
    let (message, status) = (&error.0["message"], &error.0["details"]["status"]);
    anyhow::anyhow!("{}, HTTP status {status}", message.as_str().unwrap_or(""))
}
