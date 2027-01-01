//! PRV-13c/31/42/44: exact auction terms, with the mandatory IPv4 add-on.
use serde_json::{Value, json};

const SCALE: u64 = 100_000_000;

pub(super) struct Offer {
    pub(super) monthly: u64,
    pub(super) hourly: u64,
    pub(super) id: u64,
    pub(super) view: Value,
}

/// The Cloud driver's eight decimal places. An auction term with additional
/// nonzero digits is unreadable rather than a price we can silently round.
fn units(value: &Value) -> Option<u64> {
    let text = value.as_str()?;
    let (whole, fraction) = text.split_once('.').unwrap_or((text, ""));
    let digits = |s: &str| s.bytes().all(|b| b.is_ascii_digit());
    if whole.is_empty() || !digits(whole) || !digits(fraction) {
        return None;
    }
    let fraction = fraction.trim_end_matches('0');
    if fraction.len() > 8 {
        return None;
    }
    format!("{whole}{fraction:0<8}").parse().ok()
}

fn amount(value: u64) -> String {
    format!("{}.{:08}", value / SCALE, value % SCALE)
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_owned()
}

pub(super) fn region(dc: &str) -> Option<String> {
    let (name, number) = dc.split_once("-DC")?;
    let (letters, digits) = name.split_at(name.find(|c: char| c.is_ascii_digit())?);
    (!letters.is_empty()
        && letters.bytes().all(|c| c.is_ascii_uppercase())
        && digits.bytes().all(|c| c.is_ascii_digit())
        && !number.is_empty()
        && number.bytes().all(|c| c.is_ascii_digit()))
    .then(|| name.to_ascii_lowercase())
}

fn x86(product: &Value) -> bool {
    if let Some(architecture) = product.get("architecture") {
        return matches!(architecture.as_str(), Some("x86_64" | "amd64"));
    }
    // Robot's deprecated distribution architecture says only how many bits.
    // Restrict the inference to named x86-64 processor families.
    let cpu = product["cpu"].as_str().unwrap_or("");
    let x86_64_families = [
        "Intel Core i3",
        "Intel Core i5",
        "Intel Core i7",
        "Intel Core i9",
        "Intel Xeon E-",
        "Intel Xeon E3",
        "Intel Xeon E5",
        "Intel Xeon E7",
        "Intel Xeon W-",
        "Intel Xeon Gold",
        "Intel Xeon Silver",
        "Intel Xeon Platinum",
        "AMD Ryzen ",
        "AMD EPYC ",
        "AMD Athlon 64 ",
    ];
    // The market writes both "Xeon" and "XEON".
    x86_64_families.iter().any(|prefix| {
        cpu.get(..prefix.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(prefix))
    }) && product
        .get("arch")
        .or_else(|| product.get("@deprecated arch"))
        .is_none_or(|v| v == &json!([64]))
}

pub(super) fn read(product: &Value, settings: &Value, today: &str) -> Option<Offer> {
    let id = product["id"].as_u64().filter(|id| *id > 0)?;
    let name = product["name"]
        .as_str()
        .filter(|n| !n.is_empty() && !n.contains(char::is_control))?;
    let region = region(product["datacenter"].as_str()?)?;
    let memory = product["memory_size"].as_u64()?;
    if product["traffic"] != "unlimited"
        || product["network_speed"]
            .as_str()
            .is_some_and(|s| s.trim().to_ascii_lowercase().starts_with("10 gbit"))
        || !x86(product)
        || memory < settings["min_memory_gb"].as_u64()?
    {
        return None;
    }
    let positive = |key: &str| product[key].as_u64().filter(|n| *n > 0);
    let disks = positive("hdd_count")?.checked_mul(positive("hdd_size")?)?;
    // The published drive fields describe a uniform set. A second group in
    // the description has no exact size in those fields.
    let drive_groups = product["description"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .filter(|line| {
            line.as_bytes().first().is_some_and(u8::is_ascii_digit)
                && line
                    .to_ascii_uppercase()
                    .split_whitespace()
                    .any(|word| matches!(word, "HDD" | "SSD" | "NVME"))
        })
        .count();
    if drive_groups > 1 {
        return None;
    }
    let processor = product["cpu"]
        .as_str()
        .filter(|s| !s.is_empty() && !s.contains(char::is_control))?;
    let cores = match product.get("cpu_cores") {
        None | Some(Value::Null) => None,
        Some(_) => Some(positive("cpu_cores")?),
    };
    let mut addons = product["orderable_addons"]
        .as_array()?
        .iter()
        .filter(|addon| addon["id"] == "primary_ipv4");
    let ipv4 = addons.next()?;
    if addons.next().is_some() || ipv4["min"].as_u64()? > 1 || ipv4["max"].as_u64()? < 1 {
        return None;
    }
    let location = region.to_ascii_uppercase();
    let mut prices = ipv4["prices"]
        .as_array()?
        .iter()
        .filter(|p| p["location"] == location);
    let ip = prices.next()?;
    if prices.next().is_some()
        || [
            units(&product["price_setup"]),
            units(&product["price_setup_vat"]),
            units(&ip["price_setup"]["net"]),
            units(&ip["price_setup"]["gross"]),
        ] != [Some(0); 4]
    {
        return None;
    }
    let (hour, month, ip_hour, ip_month) = if settings["price_basis"] == "gross" {
        ("price_hourly_vat", "price_vat", "hourly_gross", "gross")
    } else {
        ("price_hourly", "price", "hourly_net", "net")
    };
    let hourly = units(&product[hour])?.checked_add(units(&ip["price"][ip_hour])?)?;
    let monthly = units(&product[month])?.checked_add(units(&ip["price"][ip_month])?)?;
    if hourly == 0
        || hourly > 100 * SCALE
        || monthly == 0
        || monthly
            > settings["max_offer_month_cents"]
                .as_u64()?
                .checked_mul(SCALE / 100)?
    {
        return None;
    }
    // PRV-31: the auction bound is the provider's current day, confirmed per server.
    Some(Offer {
        id,
        monthly,
        hourly,
        view: json!({
            "id":id.to_string(),"name":name,"kind":"bare_metal","regions":[region],
            "recurring_price":amount(hourly),"month_limit":amount(monthly),"recurring_period":"hour",
            "setup_fee":"0","currency":"EUR","period_seconds":3600,
            "billing_unit":{"seconds":3600,"native_floor":null},
            "install_strategies":[],"cancellation_bound":today,"attachments":[],
            "traffic_bound":"unlimited","sellable":true,
            "image":settings["image"],"architecture":"x86_64",
            "included_install":settings["image"],"min_ready_seconds":settings["min_ready_seconds"],
            "guest_requirements":"The SSH port must stay reachable during the first boot.",
            "metadata":{"processor":processor,"drive_count":product["hdd_count"],"drive_size_gb":product["hdd_size"]},
            "size":{"cpus":cores,"cpus_shared":false,"memory_gb":memory,"disk_gb":disks},
        }),
    })
}
