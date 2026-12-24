//! DOM-9, PRV-44/50: public catalogue reads and operator-pinned custom quotes.
use super::*;
use anyhow::{Context, ensure};
use serde_json::value::RawValue;
use std::collections::BTreeSet;

const CATALOGUE_PATH: &str = "/api/v1/vm/templates";
const IMAGES_PATH: &str = "/api/v1/image";
const RATES_PATH: &str = "/api/v1/exchange-rate";
const CUSTOM_PRICE_PATH: &str = "/api/v1/vm/custom-template/price";

#[derive(Deserialize)]
pub(super) struct Catalogue {
    templates: Vec<Value>,
    custom_template: Option<Vec<CustomTemplate>>,
}

impl Catalogue {
    fn split(self) -> Option<(Vec<Offer>, Vec<CustomTemplate>)> {
        let mut offers = Vec::new();
        for raw in self.templates {
            offers.extend(offer(raw)?);
        }
        Some((offers, self.custom_template.unwrap_or_default()))
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
enum DiskType {
    Hdd,
    Ssd,
    #[serde(other)]
    Unknown,
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
enum DiskInterface {
    Sata,
    Scsi,
    Pcie,
    #[serde(other)]
    Unknown,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct CustomOffer {
    id: String,
    name: String,
    pricing_id: u64,
    cpu: u16,
    memory: u64,
    disk: u64,
    disk_type: DiskType,
    disk_interface: DiskInterface,
    transfer_gb: u32,
    #[serde(default = "one_address")]
    ip4_count: u16,
    #[serde(default = "one_address")]
    ip6_count: u16,
}

fn one_address() -> u16 {
    1
}

pub(super) fn valid_offer_name(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 249
        && id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
}

pub(super) fn custom_offers(config: &Value) -> anyhow::Result<Vec<CustomOffer>> {
    let Some(settings) = config.get("custom_offers") else {
        return Ok(Vec::new());
    };
    let offers: Vec<CustomOffer> = serde_json::from_value(settings.clone())
        .map_err(|_| anyhow::anyhow!("invalid LNVPS custom_offers"))?;
    let mut ids = BTreeSet::new();
    for offer in &offers {
        ensure!(
            valid_offer_name(&offer.id)
                && ids.insert(offer.id.as_str())
                && !offer.name.trim().is_empty()
                && !offer.name.chars().any(char::is_control)
                && offer.pricing_id > 0
                && offer.cpu > 0
                && offer.memory > 0
                && offer.disk > 0
                && offer.disk_type != DiskType::Unknown
                && offer.disk_interface != DiskInterface::Unknown
                && offer.transfer_gb > 0,
            "invalid or duplicate LNVPS custom offer"
        );
    }
    Ok(offers)
}

impl CustomOffer {
    fn spec(&self) -> Value {
        json!({
            "pricing_id":self.pricing_id, "cpu":self.cpu, "memory":self.memory, "disk":self.disk,
            "disk_type":self.disk_type, "disk_interface":self.disk_interface, "transfer_gb":self.transfer_gb,
            "ip4_count":self.ip4_count, "ip6_count":self.ip6_count,
        })
    }
}

#[derive(Deserialize)]
struct CustomTemplate {
    id: u64,
    name: String,
    region: Id,
    interval_type: String,
    interval_amount: u64,
    min_cpu: u16,
    max_cpu: u16,
    min_memory: u64,
    max_memory: u64,
    min_ip4: u16,
    max_ip4: u16,
    min_ip6: u16,
    max_ip6: u16,
    disks: Vec<DiskBound>,
    transfer: Option<TransferBound>,
}

#[derive(Deserialize)]
struct DiskBound {
    min_disk: u64,
    max_disk: u64,
    disk_type: DiskType,
    disk_interface: DiskInterface,
}

#[derive(Deserialize)]
struct TransferBound {
    min: u32,
    max: u32,
}

impl CustomTemplate {
    fn monthly(&self) -> bool {
        self.interval_type == "month" && self.interval_amount == 1
    }

    fn matches(&self, offer: &CustomOffer) -> bool {
        self.monthly()
            && (self.min_cpu..=self.max_cpu).contains(&offer.cpu)
            && (self.min_memory..=self.max_memory).contains(&offer.memory)
            && (self.min_ip4..=self.max_ip4).contains(&offer.ip4_count)
            && (self.min_ip6..=self.max_ip6).contains(&offer.ip6_count)
            && self
                .transfer
                .as_ref()
                .is_some_and(|b| (b.min..=b.max).contains(&offer.transfer_gb))
            && self.disks.iter().any(|disk| {
                disk.disk_type == offer.disk_type
                    && disk.disk_interface == offer.disk_interface
                    && (disk.min_disk..=disk.max_disk).contains(&offer.disk)
            })
    }

    fn minimum(&self) -> Option<CustomOffer> {
        let disk = self
            .disks
            .iter()
            .filter(|disk| {
                disk.disk_type != DiskType::Unknown && disk.disk_interface != DiskInterface::Unknown
            })
            .min_by_key(|disk| disk.min_disk)?;
        Some(CustomOffer {
            id: self.id.to_string(),
            name: self.name.clone(),
            pricing_id: self.id,
            cpu: self.min_cpu.max(1),
            memory: self.min_memory.max(1),
            disk: disk.min_disk.max(1),
            disk_type: disk.disk_type,
            disk_interface: disk.disk_interface,
            transfer_gb: self.transfer.as_ref()?.min.max(1),
            ip4_count: self.min_ip4,
            ip6_count: self.min_ip6,
        })
    }
}

#[derive(Deserialize, Serialize)]
pub struct ExchangeRates {
    pub base: String,
    pub updated: DateTime<Utc>,
    // Keep the wire decimal text for exact rational conversion.
    pub rates: BTreeMap<String, Box<RawValue>>,
}

#[derive(Serialize)]
pub struct PublicCatalogue {
    pub offers: Vec<Offer>,
    pub images: Vec<Image>,
    pub exchange_rates: ExchangeRates,
}

/// PRV-50: the public probe has no signer or path to authenticated requests.
pub async fn read_public_catalogue(base_url: &str) -> Result<PublicCatalogue> {
    let endpoint = endpoint(base_url)?;
    if !endpoint.is_https() {
        return Err(invalid_request("public catalogue requires HTTPS"));
    }
    let public = PublicReads {
        endpoint: &endpoint,
    };
    let deadline = || Instant::now() + Duration::from_secs(10);
    let (mut offers, templates) = public
        .request::<Catalogue>("GET", CATALOGUE_PATH, None, deadline())
        .await?
        .map(Catalogue::split)?;
    let images = public
        .request("GET", IMAGES_PATH, None, deadline())
        .await?
        .data;
    let exchange_rates = public.exchange_rates(deadline()).await?;
    let minimum = templates
        .iter()
        .filter(|template| template.monthly())
        .find_map(|template| template.minimum().filter(|offer| template.matches(offer)));
    if let Some(minimum) = minimum {
        offers.extend(
            public
                .custom_quotes(&templates, &[minimum], deadline(), true)
                .await?,
        );
    }
    Ok(PublicCatalogue {
        offers,
        images,
        exchange_rates,
    })
}

impl Client {
    pub(super) fn custom_order_spec(&self, id: &str) -> Option<Value> {
        self.custom_offers
            .iter()
            .find(|offer| offer.id == id)
            .map(CustomOffer::spec)
    }

    /// PRV-50, DOM-9: internal catalogue, including native custom quotes.
    pub async fn list_offers(&self) -> Result<Vec<Offer>> {
        let deadline = Instant::now() + self.bound;
        let (mut offers, templates) = self
            .exchange_until::<Envelope<Catalogue>>(
                "GET",
                CATALOGUE_PATH,
                None,
                false,
                deadline,
                None,
            )
            .await?
            .unpack()
            .map(Catalogue::split)?;
        let public = self.public_reads();
        let mut custom = public
            .custom_quotes(&templates, &self.custom_offers, deadline, offers.is_empty())
            .await?;
        let mut quoted = custom
            .iter_mut()
            .chain(offers.iter_mut().filter(|_| self.internal_pilot))
            .filter(|offer| offer.currency == "EUR");
        if let Some(first) = quoted.next().filter(|_| Instant::now() < deadline) {
            // DOM-9: the native price remains valid without an indicative conversion.
            let quote_rate = public
                .exchange_rates(deadline)
                .await
                .ok()
                .and_then(|rates| rates.eur_snapshot().ok());
            if let Some(quote_rate) = quote_rate {
                for offer in std::iter::once(first).chain(quoted) {
                    offer.metadata["quote_rate"] = quote_rate.clone();
                }
            }
        }
        offers.extend(custom);
        Ok(offers)
    }

    pub async fn exchange_rates(&self) -> Result<ExchangeRates> {
        self.public_reads()
            .exchange_rates(Instant::now() + self.bound)
            .await
    }

    fn public_reads(&self) -> PublicReads<'_> {
        PublicReads {
            endpoint: &self.endpoint,
        }
    }
}

struct PublicReads<'a> {
    endpoint: &'a http::Endpoint,
}

impl PublicReads<'_> {
    async fn request<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        deadline: Instant,
    ) -> Result<Decoded<T>> {
        debug_assert!(matches!(
            (method, path),
            ("GET", CATALOGUE_PATH | IMAGES_PATH | RATES_PATH) | ("POST", CUSTOM_PRICE_PATH),
        ));
        let body = body.map(|value| value.to_string().into_bytes());
        let request = provider_request(self.endpoint, method, path, body);
        let reply = send_request::<Envelope<T>>(
            self.endpoint,
            &request,
            false,
            deadline,
            false,
            None,
            None,
        )
        .await?;
        Ok(reply.unpack())
    }

    async fn exchange_rates(&self, deadline: Instant) -> Result<ExchangeRates> {
        self.request::<ExchangeRates>("GET", RATES_PATH, None, deadline)
            .await?
            .map(|reply| {
                (reply.base == "BTC"
                    && reply.rates.values().all(|value| {
                        value
                            .get()
                            .as_bytes()
                            .first()
                            .is_some_and(u8::is_ascii_digit)
                    }))
                .then_some(reply)
            })
    }

    async fn custom_quotes(
        &self,
        templates: &[CustomTemplate],
        offers: &[CustomOffer],
        deadline: Instant,
        require_quote: bool,
    ) -> Result<Vec<Offer>> {
        let mut quoted = Vec::new();
        let mut first_failure = None;
        for offer in offers {
            if Instant::now() >= deadline {
                first_failure.get_or_insert_with(|| {
                    error(
                        "timeout",
                        "LNVPS custom quote deadline elapsed",
                        None,
                        Some(false),
                    )
                });
                break;
            }
            let mut matching = templates
                .iter()
                .filter(|template| template.id == offer.pricing_id);
            let Some(template) = matching.next() else {
                continue;
            };
            if matching.next().is_some() || !template.matches(offer) {
                continue;
            }
            let spec = offer.spec();
            let cp = match self
                .request::<CostPlan>("POST", CUSTOM_PRICE_PATH, Some(spec.clone()), deadline)
                .await
            {
                Ok(reply) => reply.data,
                Err(failure) => {
                    first_failure.get_or_insert(failure);
                    continue;
                }
            };
            if !matches!(cp.currency.as_str(), "EUR" | "BTC")
                || cp.amount == 0
                || cp.interval_amount != 1
                || cp.interval_type != "month"
            {
                continue;
            }
            quoted.extend(catalogue_offer(
                format!("custom:{}", offer.id),
                offer.name.clone(),
                template.region.id,
                cp,
                Some(TrafficBound::ThrottledNoOverage(offer.transfer_gb)),
                json!({"custom_spec":spec}),
            ));
        }
        // PRV-50: preserve usable offers when optional quote reads fail.
        if let Some(failure) = first_failure.filter(|_| require_quote && quoted.is_empty()) {
            return Err(failure);
        }
        Ok(quoted)
    }
}

impl ExchangeRates {
    fn eur_snapshot(&self) -> anyhow::Result<Value> {
        let rate = self.rates.get("EUR").context("missing EUR exchange rate")?;
        crate::pricing::indicative_eur_rate(rate.get(), self.updated)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn prv50_required_quote_times_out_before_first_attempt() {
        let address = std::net::SocketAddr::from((std::net::Ipv4Addr::LOCALHOST, 1));
        let endpoint = endpoint(&format!("http://{address}")).unwrap();
        let public = PublicReads {
            endpoint: &endpoint,
        };
        let offers = custom_offers(&json!({"custom_offers":[{
            "id":"fixture","name":"Fixture","pricing_id":1,"cpu":1,"memory":1,"disk":1,
            "disk_type":"ssd","disk_interface":"pcie","transfer_gb":1
        }]}))
        .unwrap();
        let result = public
            .custom_quotes(&[], &offers, Instant::now(), true)
            .await;
        assert_eq!(
            result.err().map(|error| error.0["kind"].clone()),
            Some(json!("timeout"))
        );
    }
}
