//! Packet A1 live journey for the disposable loopback LNVPS stack.
use anyhow::{Context, Result, ensure};
use k256::{elliptic_curve::rand_core::OsRng, schnorr::SigningKey};
use provisiond::lnvps::{Client, Machine, MachineState, RequestEvidence, read_public_catalogue};
use serde::Serialize;
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs::{self, File},
    path::Path,
    sync::{Arc, Mutex},
};

const USAGE: &str = "Usage: lnvps-probe [--reads-only] LOOPBACK_URL SSH_PUBLIC_KEY_FILE EVIDENCE_DIR\n       lnvps-probe --public-catalog HTTPS_URL";
const MISSING: &str = "18446744073709551615";

#[tokio::main]
async fn main() -> std::process::ExitCode {
    match run().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            std::process::ExitCode::FAILURE
        }
    }
}

async fn run() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args == ["--help"] {
        println!("{USAGE}\n--reads-only runs steps 2 and 5 without opening the SSH key file.");
        return Ok(());
    }
    if let [flag, base] = args.as_slice() {
        if flag == "--public-catalog" {
            let catalogue = read_public_catalogue(base).await?;
            println!("{}", serde_json::to_string_pretty(&catalogue)?);
            return Ok(());
        }
    }
    let (reads_only, positional) = match args.as_slice() {
        [flag, tail @ ..] if flag == "--reads-only" => (true, tail),
        other => (false, other),
    };
    let [base, key_path, directory] = positional else {
        anyhow::bail!(USAGE);
    };
    ensure!(positional.iter().all(|p| !p.starts_with('-')), USAGE);
    ensure!(
        base.starts_with("http://"),
        "the authenticated journey requires loopback HTTP"
    );
    let dir = Path::new(directory);
    fs::create_dir_all(dir).context("create evidence directory")?;
    let summary = new_file(dir, "summary.json")?;

    let requests = Arc::new(Mutex::new(Vec::new()));
    let observed = Arc::clone(&requests);
    let mut step = 2;
    let outcome = async {
        let client = Client::new(base, "a1-probe".into(), SigningKey::random(&mut OsRng))?
            .with_observer(move |entry| observed.lock().expect("request evidence").push(entry));
        let public_key = if reads_only {
            None
        } else {
            Some(fs::read_to_string(key_path).context("read SSH public key file")?)
        };
        journey(&client, public_key.as_deref(), dir, &requests, &mut step).await?;
        let trace = requests.lock().expect("request evidence");
        ensure!(
            trace.len() == if reads_only { 8 } else { 17 },
            "incomplete request evidence"
        );
        verify_signing(&trace)?;
        Ok::<_, anyhow::Error>(())
    }
    .await;
    serde_json::to_writer_pretty(
        summary,
        &json!({
            "result": if outcome.is_ok() { "pass" } else { "fail" },
            "reads_only": reads_only,
            "failed_step": outcome.is_err().then_some(step),
            "error": outcome.as_ref().err().map(ToString::to_string),
            "requests": *requests.lock().expect("request evidence"),
        }),
    )
    .context("write summary")?;
    outcome
}

async fn journey(
    client: &Client,
    public_key: Option<&str>,
    dir: &Path,
    requests: &Mutex<Vec<RequestEvidence>>,
    step: &mut u8,
) -> Result<()> {
    let offers = client.list_offers().await?;
    let first_contact = {
        let trace = requests.lock().expect("request evidence");
        let [contact, catalogue] = trace.as_slice() else {
            anyhow::bail!("expected a separate first contact before the catalogue request");
        };
        ensure!(
            contact.method == "GET"
                && contact.url.ends_with("/api/v1/ssh-key")
                && contact
                    .status
                    .is_some_and(|status| (200..300).contains(&status))
                && catalogue.method == "GET"
                && catalogue.url.ends_with("/api/v1/vm/templates"),
            "expected a successful SSH-key list as the first contact"
        );
        serde_json::to_value(contact)?
    };
    let [offer] = offers.as_slice() else {
        anyhow::bail!("expected the one seeded VM offer");
    };
    ensure!(
        offer.name == "lab-tiny"
            && offer.kind == "virtual"
            && offer.currency == "BTC"
            && offer.recurring_price == "0.0001"
            && offer.recurring_period == "month"
            && offer.setup_fee == "0"
            && offer.billing_unit.is_none()
            && offer.billing_unit_seconds.is_none()
            && !offer.sellable,
        "seeded offer differs from the declared BTC monthly terms"
    );
    let images = client.list_images().await?;
    let [image] = images.as_slice() else {
        anyhow::bail!("expected the one seeded image");
    };
    ensure!(
        image.distribution == "debian" && image.flavour == "lab" && image.version == "13",
        "expected the seeded Debian 13 image"
    );
    let keys = client.list_ssh_keys().await?;
    let machines = client.list_machines().await?;
    ensure!(
        keys.is_empty() && machines.is_empty(),
        "expected a fresh account"
    );
    let missing = client
        .get_machine(MISSING)
        .await
        .err()
        .context("missing machine unexpectedly read back")?;
    ensure!(
        missing.0["kind"] == "not_found"
            && missing.0["details"]["status"] == 404
            && missing.0["details"]["accepted"] == false,
        "missing machine did not return PRV-5 absence"
    );
    write_step(
        dir,
        "02-reads.json",
        &json!({
            "first_contact": first_contact,
            "offers": offers, "images": images, "keys": keys, "machines": machines, "missing": missing.0,
        }),
    )?;

    let mut order = None;
    if let Some(public_key) = public_key {
        *step = 3;
        let name = "a1-probe";
        let public_key = public_key.trim_end();
        let expected_body = json!({"name": name, "key_data": public_key});
        let digest = format!("{:x}", Sha256::digest(expected_body.to_string()));
        let key = client.register_ssh_key(name, public_key).await?;
        {
            // LNVPS replies identify the registered key but omit its public key material.
            let trace = requests.lock().expect("request evidence");
            let post = trace
                .last()
                .context("missing SSH key registration evidence")?;
            ensure!(
                post.method == "POST"
                    && post.url.ends_with("/api/v1/ssh-key")
                    && post.payload_digest.as_deref() == Some(digest.as_str()),
                "registration did not send the requested SSH public key"
            );
        }
        let keys = client.list_ssh_keys().await?;
        ensure!(
            key.name == name && keys.as_slice() == std::slice::from_ref(&key),
            "registered key did not read back"
        );
        write_step(
            dir,
            "03-key.json",
            &json!({"registered": key, "listed": keys}),
        )?;

        *step = 4;
        let template_id = offer.id.parse()?;
        let ordered = client.order_unpaid(template_id, image.id, key.id).await?;
        let machine = client.get_machine(&ordered.external_id).await?;
        let machines = client.list_machines().await?;
        let [listed] = machines.as_slice() else {
            anyhow::bail!("expected one order in the machine list");
        };
        let subscription_id = ordered
            .subscription_id
            .context("order has no subscription")?;
        for vm in [&ordered, &machine, listed] {
            check_unpaid(vm, &ordered.external_id, subscription_id)?;
            ensure!(
                vm.template_id == template_id && vm.image_id == image.id && vm.ssh_key_id == key.id,
                "machine does not match the ordered template, image and key"
            );
        }
        let subscription = client
            .get_subscription(&subscription_id.to_string())
            .await?;
        ensure!(
            !subscription.is_active
                && subscription.expires.is_none()
                && subscription.auto_renewal_enabled,
            "expected an inactive subscription with no expiry and renewal on"
        );
        let payments = client.list_payments(&subscription_id.to_string()).await?;
        ensure!(
            payments.data.is_empty() && payments.total == 0 && payments.offset == 0,
            "expected an empty subscription payment list"
        );
        write_step(
            dir,
            "04-order.json",
            &json!({
                "order": ordered, "machine": machine, "listed": machines, "subscription": subscription,
                "payments": payments,
            }),
        )?;
        order = Some(subscription_id.to_string());
    }

    *step = 5;
    client.list_machines().await?;
    client.list_machines().await?;
    {
        let trace = requests.lock().expect("request evidence");
        verify_signing(&trace)?;
        let pair = trace
            .last_chunk::<2>()
            .context("missing signing read evidence")?;
        let [first, second] = pair;
        ensure!(
            first.method == "GET"
                && second.method == "GET"
                && first.url == second.url
                && first.url.ends_with("/api/v1/vm")
                && first.status == Some(200)
                && second.status == Some(200),
            "expected two accepted identical authenticated reads"
        );
        write_step(dir, "05-signing.json", pair)?;
    }

    if let Some(id) = order {
        *step = 6;
        let patched = client.disable_renewal(&id).await?;
        let readback = client.get_subscription(&id).await?;
        ensure!(
            !patched.auto_renewal_enabled
                && !readback.auto_renewal_enabled
                && !readback.is_active
                && readback.expires.is_none(),
            "renewal did not read back off on the inactive subscription"
        );
        write_step(
            dir,
            "06-renewal.json",
            &json!({"patched": patched, "readback": readback}),
        )?;
    }
    Ok(())
}

fn check_unpaid(vm: &Machine<'_>, id: &str, subscription_id: u64) -> Result<()> {
    ensure!(
        vm.external_id == id
            && vm.subscription_id == Some(subscription_id)
            && vm.state == MachineState::Requested
            && vm.expires.is_none()
            && vm.public_ips.is_empty(),
        "machine is not the expected undelivered order"
    );
    Ok(())
}

fn verify_signing(requests: &[RequestEvidence]) -> Result<()> {
    let mut ids = BTreeSet::new();
    for request in requests {
        ensure!(
            request.kind == Some(27235)
                && request.binding_matches
                && request.status.is_some()
                && request.tag_names.iter().filter(|tag| *tag == "u").count() == 1
                && request
                    .tag_names
                    .iter()
                    .filter(|tag| *tag == "method")
                    .count()
                    == 1
                && request
                    .tag_names
                    .iter()
                    .filter(|tag| *tag == "payload")
                    .count()
                    == usize::from(request.method != "GET")
                && request.payload_digest.is_some() == (request.method != "GET"),
            "a request did not carry the required NIP-98 binding"
        );
        ensure!(
            request.event_id.as_ref().is_some_and(|id| ids.insert(id)),
            "a request reused an event id or lacked one"
        );
    }
    Ok(())
}

fn new_file(dir: &Path, name: &str) -> Result<File> {
    File::create_new(dir.join(name)).with_context(|| format!("create {name}"))
}

fn write_step(dir: &Path, name: &str, evidence: &(impl Serialize + ?Sized)) -> Result<()> {
    serde_json::to_writer_pretty(new_file(dir, name)?, evidence)
        .with_context(|| format!("write {name}"))
}
