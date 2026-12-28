use super::*;
use crate::engine::provider::lnvps::invoice::tests::{TRIAL_HASH, at};
use chrono::TimeDelta;
use k256::{elliptic_curve::rand_core::OsRng, schnorr::SigningKey};
use std::sync::{Mutex, atomic::AtomicI64};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    time::timeout,
};

struct Fixture {
    provider: crate::engine::provider::Driver,
    steps: Mutex<Vec<(String, Value)>>,
    timestamp: AtomicI64,
    expire: bool,
}

impl Steps for Fixture {
    async fn pause(&self, until: tokio::time::Instant) -> Result<()> {
        tokio::time::sleep_until(until).await;
        Ok(())
    }

    async fn call(
        &self,
        path: &str,
        mut fields: Value,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<Value> {
        fields["operation"] = json!("fixture-operation");
        let descriptor = json!({"account":"fixture","allow_orders":true,"image_id":1});
        let reply = crate::engine::credentials::read_before(
            deadline,
            self.provider.call_entered(&descriptor, path, &fields),
        )
        .await?;
        if self.expire && path == "/payments" {
            self.timestamp.fetch_add(601, Ordering::Relaxed);
        }
        Ok(reply)
    }

    async fn decide_invoice(&self, value: Value) -> Result<()> {
        let payable = value["status"] == "recorded";
        let hash = value["decoded"]["payment_hash"].clone();
        self.record("invoice", value).await?;
        if payable {
            self.record("payable", json!({"status":"payable","payment_hash":hash}))
                .await
        } else {
            Err(failure("provider", "LNVPS invoice refused").into())
        }
    }

    async fn record(&self, step: &str, value: Value) -> Result<()> {
        let mut history = self.steps.lock().unwrap();
        if !matches!(
            step,
            "payment_listing" | "delivery_in_progress" | "resolution_read"
        ) {
            assert!(!history.iter().any(|(name, _)| name == step));
        }
        history.push((step.into(), value));
        Ok(())
    }

    fn now(&self) -> DateTime<Utc> {
        DateTime::from_timestamp(self.timestamp.load(Ordering::Relaxed), 0).unwrap()
    }
}

#[derive(Debug, Clone, Copy)]
enum Fault {
    OrderLost,
    RenewalOn,
    SavedPaymentMethod,
    CreditOn,
    CreditUnreadable,
    InvoiceLost,
    Amount,
    Network,
    Hash,
    Invalid,
    Expired,
    ExpiredPartial,
    ExpiredAfterSecondInvoice,
    Undelivered,
    Provisioning,
    ProvisioningEnds,
    ProvisioningExpiryGap,
    StalledDelivery,
    Delete {
        status: u16,
        absent_on: u32,
        credit_fails: bool,
        partial_404: &'static [u8],
    },
    None,
}

async fn provider(listener: TcpListener, fixture: &Fixture, fault: Fault) {
    let prefix = match fault {
        Fault::Amount => "lnbcrt100000010p",
        Fault::Network => "lntb100u",
        _ => "lnbcrt100u",
    };
    let mut encoded = at(prefix, fixture.now().timestamp());
    if matches!(fault, Fault::Invalid) {
        encoded.push('q');
    }
    let payment_id = if matches!(fault, Fault::Hash) {
        "different"
    } else {
        TRIAL_HASH
    };
    let paid = matches!(
        fault,
        Fault::Undelivered
            | Fault::Provisioning
            | Fault::ProvisioningEnds
            | Fault::ProvisioningExpiryGap
            | Fault::StalledDelivery
            | Fault::None
    );
    let expiry = fixture.now() + TimeDelta::seconds(600);
    let vm = json!({"id":1,"created":fixture.now(),"expires":null,"image":{"id":1},"mac_address":"ff:ff:ff:ff:ff:ff",
        "template":{"id":1,"region":{"id":1}},"ssh_key":{"id":1},"ip_assignments":[],
        "status":{"state":"unknown"},"subscription_id":1});
    let mut counts = std::collections::HashMap::new();
    loop {
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        let mut head = String::new();
        while !head.ends_with("\r\n\r\n") {
            assert_ne!(stream.read_line(&mut head).await.unwrap(), 0);
        }
        let len = head
            .lines()
            .find_map(|line| line.strip_prefix("Content-Length: "))
            .map_or(0, |len| len.parse().unwrap());
        let mut body = vec![0; len];
        stream.read_exact(&mut body).await.unwrap();
        let (line, version) = head.lines().next().unwrap().rsplit_once(' ').unwrap();
        let expected = match line {
            "GET /api/v1/vm/1" | "DELETE /api/v1/vm/1" => "HTTP/1.1",
            _ => "HTTP/1.0",
        };
        assert_eq!(version, expected);
        let count = counts.entry(line.to_owned()).or_insert(0);
        *count += 1;
        assert!(
            *count == 1
                || matches!(
                    line,
                    "GET /api/v1/subscriptions/1/payments" | "GET /api/v1/vm/1"
                ),
            "{line}"
        );
        let has_step = |name| {
            fixture
                .steps
                .lock()
                .unwrap()
                .iter()
                .any(|(step, _)| step == name)
        };
        let data = match line {
            "GET /api/v1/ssh-key" => json!([]),
            "POST /api/v1/ssh-key" => {
                assert_eq!(
                    serde_json::from_slice::<Value>(&body).unwrap()["name"],
                    "fixture-operation"
                );
                json!({"id":1,"name":"fixture-operation"})
            }
            "POST /api/v1/vm" => {
                assert!(has_step("ssh_key"));
                if matches!(fault, Fault::OrderLost) {
                    continue;
                }
                vm.clone()
            }
            "PATCH /api/v1/subscriptions/1" | "GET /api/v1/subscriptions/1" => {
                let read = line.starts_with("GET");
                assert!(has_step(if read { "renewal_change" } else { "order" }));
                json!({"id":1,"expires":null,"is_active":false,"auto_renewal_enabled":read && matches!(fault, Fault::RenewalOn)})
            }
            "GET /api/v1/payment-methods" => {
                assert!(has_step("renewal_read") && !has_step("invoice_requested"));
                if matches!(fault, Fault::SavedPaymentMethod) {
                    json!([{"id":1}])
                } else {
                    json!([])
                }
            }
            "GET /api/v1/account/credit" => {
                if let Fault::Delete { credit_fails, .. } = fault {
                    assert!(has_step("delete_gone") && has_step("provider_credit_requested"));
                    assert!(fixture.steps.lock().unwrap().iter().any(|(step, read)| {
                        step == "resolution_read" && read["http_status"] == 404
                    }));
                    if credit_fails {
                        status_reply(stream, 500).await;
                        continue;
                    }
                    json!({"auto_apply":false,"balances":[{"currency":"BTC","balance":9999902}]})
                } else {
                    assert!(has_step("saved_payment_methods") && !has_step("invoice_requested"));
                    if matches!(fault, Fault::CreditUnreadable) {
                        json!({"balances":[]})
                    } else {
                        json!({"auto_apply":matches!(fault, Fault::CreditOn),"balances":[]})
                    }
                }
            }
            "GET /api/v1/vm/1/renew" => {
                assert!(
                    !matches!(fault, Fault::SavedPaymentMethod),
                    "saved method must refuse the invoice request"
                );
                assert!(has_step("invoice_requested") && has_step("credit_setting"));
                assert!(!matches!(fault, Fault::CreditOn | Fault::CreditUnreadable));
                if matches!(fault, Fault::InvoiceLost) {
                    continue;
                }
                json!({"id":payment_id,"vm_id":1,"data":{"lightning":encoded}})
            }
            "GET /api/v1/subscriptions/1/payments" => {
                assert!(has_step("payable"));
                let mut page = json!({"total":if matches!(fault, Fault::ExpiredPartial) {2} else {1},"limit":50,"offset":0,
                    "data":[{"id":payment_id,"subscription_id":1,"expires":expiry,"is_paid":paid,"data":{"lightning":encoded}}]});
                if matches!(fault, Fault::ExpiredAfterSecondInvoice) && *count == 1 {
                    page["total"] = json!(2);
                    page["data"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"id":"another-invoice",
                        "subscription_id":1,"expires":expiry+TimeDelta::days(1),"is_paid":false}));
                }
                respond(stream, page).await;
                continue;
            }
            "DELETE /api/v1/vm/1" => {
                let Fault::Delete { status, .. } = fault else {
                    panic!("unexpected delete")
                };
                assert!(!has_step("delete_request"));
                if status != 200 {
                    status_reply(stream, status).await;
                    continue;
                }
                Value::Null
            }
            "GET /api/v1/vm/1" => {
                if let Fault::Delete {
                    absent_on,
                    partial_404,
                    ..
                } = fault
                {
                    let recorded_reads = fixture
                        .steps
                        .lock()
                        .unwrap()
                        .iter()
                        .filter(|(name, _)| name == "resolution_read")
                        .count();
                    assert_eq!(recorded_reads, *count as usize - 1);
                    if *count == 1 && !partial_404.is_empty() {
                        stream.get_mut().write_all(partial_404).await.unwrap();
                        continue;
                    }
                    if *count >= absent_on {
                        status_reply(stream, 404).await;
                        continue;
                    }
                    respond(stream, json!({"data":vm})).await;
                    continue;
                }
                assert!(has_step("payment"));
                if matches!(fault, Fault::StalledDelivery) {
                    assert_eq!(stream.read(&mut [0_u8]).await.unwrap(), 0);
                    continue;
                }
                let mut vm = vm.clone();
                if matches!(fault, Fault::None) {
                    vm["expires"] = json!(expiry);
                    vm["status"]["state"] = json!("running");
                    vm["ip_assignments"] = json!([{"ip":"192.0.2.1/24"}]);
                } else if matches!(fault, Fault::Provisioning) {
                    vm["status"]["state"] = json!("creating");
                } else if matches!(fault, Fault::ProvisioningEnds) {
                    vm["status"]["state"] = match *count {
                        1 => json!("creating"),
                        2 => json!("stopped"),
                        _ => continue,
                    };
                } else if matches!(fault, Fault::ProvisioningExpiryGap) {
                    vm["status"]["state"] = match *count {
                        1 => json!("creating"),
                        2 => json!("running"),
                        _ => continue,
                    };
                    if *count == 2 {
                        vm["ip_assignments"] = json!([{"ip":"192.0.2.1/24"}]);
                    }
                }
                vm
            }
            _ => panic!("unexpected provider request {line}"),
        };
        respond(stream, json!({"data":data})).await;
    }
}

async fn respond(mut stream: BufReader<tokio::net::TcpStream>, reply: Value) {
    let body = reply.to_string();
    let response = format!(
        "HTTP/1.0 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    stream
        .get_mut()
        .write_all(response.as_bytes())
        .await
        .unwrap();
}

async fn status_reply(mut stream: BufReader<tokio::net::TcpStream>, status: u16) {
    let header = format!("HTTP/1.1 {status} response\r\nContent-Length: 0\r\n\r\n");
    stream.get_mut().write_all(header.as_bytes()).await.unwrap();
}

fn fixture(listener: &TcpListener, fault: Fault) -> Fixture {
    let client = crate::engine::provider::lnvps::Client::new(
        &format!("http://{}", listener.local_addr().unwrap()),
        "fixture".into(),
        SigningKey::random(&mut OsRng),
    )
    .unwrap();
    Fixture {
        provider: crate::engine::provider::Driver::Lnvps(Box::new(client)),
        steps: Mutex::default(),
        timestamp: AtomicI64::new(Utc::now().timestamp()),
        expire: matches!(
            fault,
            Fault::Expired | Fault::ExpiredPartial | Fault::ExpiredAfterSecondInvoice
        ),
    }
}

/// What the worker makes of a failure once a step-9 call has begun.
fn settled(error: anyhow::Error) -> Outcome {
    let mut error = driver_failure(&error).0;
    let status = crate::engine::provider::settle_failure(&mut error, true, "create_machine");
    Outcome::Settled {
        status: status.into(),
        result: Value::Null,
        error,
    }
}

async fn run_fixture(fault: Fault) -> (Outcome, Vec<(String, Value)>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let fixture = fixture(&listener, fault);
    let terms = Terms {
        template: OrderTemplate::Standard(1),
        public_key: "ssh-ed25519 fixture",
        limit_msat: 10_000_000,
        basis: Value::Null,
    };
    let delivery = Duration::from_millis(
        if matches!(
            fault,
            Fault::Provisioning | Fault::ProvisioningEnds | Fault::ProvisioningExpiryGap
        ) {
            250
        } else {
            60
        },
    );
    let outcome = timeout(Duration::from_secs(5), async {
        tokio::select! {
            answer = run(&fixture, terms, "regtest", delivery, Duration::from_millis(10)) => answer.unwrap_or_else(settled),
            () = provider(listener, &fixture, fault) => panic!("fixture listener stopped"),
        }
    }).await.unwrap_or_else(|_| panic!("{fault:?} did not settle within the test bound"));
    (outcome, fixture.steps.into_inner().unwrap())
}

fn pilot(max_invoice_sats: u64) -> Value {
    json!({"internal_pilot":{"max_invoice_sats":max_invoice_sats,"max_daily_invoice_sats":50_000,"max_monthly_invoice_sats":100_000,"dedicated_payer":true,
        "operator_only":true}})
}

#[test]
fn d109_queued_order_keeps_its_accepted_invoice_ceiling() {
    let request = json!({"offer":"1","ssh_public_keys":["ssh-ed25519 fixture"]});
    let accepted = json!({
        "offer":{"currency":"BTC","recurring_price":"0.0001","setup_fee":"0"},
        "rate":pricing::btc_rate(),
        "pricing_descriptor":pilot(9_000)
    });
    for (descriptor, expected_msat) in [
        (pilot(12_000), 9_000_000),
        (json!({}), 9_000_000),
        (pilot(8_000), 8_000_000),
    ] {
        let terms = Terms::new(&request, &accepted, &accepted["offer"], &descriptor).unwrap();
        assert_eq!(terms.limit_msat, expected_msat);
    }
}

#[test]
fn cnf379_invoice_ceiling_uses_the_claimed_price_and_the_least_cap() {
    let eur = |cap| {
        let mut descriptor = pilot(cap);
        descriptor["internal_pilot"]["eur_rate"] = json!({"source":"lnvps_exchange_rate",
            "max_age_seconds":900,"offers":["custom:fixture"],"approval":"admission record"});
        descriptor
    };
    let rate = json!({"currency":"EUR","minor_scale":2,"rate_num":1_000_000,"rate_den":42_283,
        "source":"lnvps_exchange_rate","observed_at":"2026-12-17T00:00:00Z","haircut_bps":0});
    let offer = |period: &str, setup: &str, currency: &str| json!({"currency":currency,"recurring_price":period,"setup_fee":setup});
    let accepted = |admitted: Value| json!({"offer":offer("5", "0", "EUR"),"rate":rate,"pricing_descriptor":admitted});
    let request = json!({"offer":"custom:fixture","ssh_public_keys":["ssh-ed25519 fixture"]});
    let terms = |admitted, current: &Value, dispatched: &Value| {
        Terms::new(&request, &accepted(admitted), current, dispatched)
    };
    let now = DateTime::from_timestamp(1_700_000_000, 0).unwrap();
    let invoice = |amount_msat, network| invoice::Invoice {
        payee_pubkey: String::new(),
        fields: invoice::InvoiceFields {
            payment_hash: TRIAL_HASH.into(),
            amount_msat,
            currency: "BTC",
            network,
            timestamp: now,
            expires_at: now + TimeDelta::hours(1),
        },
    };
    let refusal = |terms: &Terms, amount, network| {
        invoice_refusal(
            Some(&invoice(amount, network)),
            &json!(TRIAL_HASH),
            terms.limit_msat,
            "regtest",
            now,
        )
    };
    // Admission accepted 500 cents; the claim re-check accepted 450 with zero setup.
    let claimed = terms(eur(12_000), &offer("4.5", "0", "EUR"), &eur(12_000)).unwrap();
    assert_eq!(claimed.limit_msat, 10_643_000);
    assert_eq!(claimed.basis["approval"], "admission record");
    assert_eq!(claimed.basis["rounding_rule_version"], "ceil-v1");
    assert_eq!(refusal(&claimed, Some(10_643_000), "regtest"), None);
    for (amount, network, reason) in [
        (Some(10_643_001), "regtest", "amount"),
        (None, "regtest", "amount"),
        (Some(10_643_000), "bitcoin", "network"),
    ] {
        assert_eq!(refusal(&claimed, amount, network), Some(reason));
    }
    // Setup is added before one rounding: ceil(450 c) = 10,643, not 9,461 + 1,183 sats.
    let setup = terms(eur(12_000), &offer("4", "0.5", "EUR"), &eur(12_000)).unwrap();
    assert_eq!(setup.limit_msat, 10_643_000);
    assert_eq!(
        (&setup.basis["period_minor"], &setup.basis["setup_minor"]),
        (&json!(400), &json!(50))
    );
    for (admitted, dispatched) in [(10_000, 12_000), (12_000, 10_000)] {
        let capped = terms(eur(admitted), &offer("4.5", "0", "EUR"), &eur(dispatched)).unwrap();
        assert_eq!(capped.limit_msat, 10_000_000, "{admitted}/{dispatched}");
    }
    // Refused before any key upload or order: unapproved pair, absent basis, missing cap.
    for (admitted, current, dispatched) in [
        (eur(12_000), offer("4.5", "0", "BTC"), eur(12_000)),
        (pilot(12_000), offer("4.5", "0", "EUR"), eur(12_000)),
        (eur(12_000), offer("4.5", "0", "EUR"), pilot(12_000)),
        (json!({}), offer("4.5", "0", "EUR"), eur(12_000)),
        (eur(12_000), offer("4.5", "0", "EUR"), json!({})),
    ] {
        let error = terms(admitted, &current, &dispatched).err().unwrap();
        assert_eq!(
            error.downcast::<Error>().unwrap().0["details"]["reason"],
            "offer_not_sellable"
        );
    }
    // A matching BTC pair compares exact millisatoshis without whole-satoshi rounding.
    let btc = json!({"offer":offer("0.000106", "0", "BTC"),"rate":pricing::btc_rate(),
        "pricing_descriptor":{}});
    let request = json!({"offer":"1","ssh_public_keys":["ssh-ed25519 fixture"]});
    let exact = Terms::new(&request, &btc, &btc["offer"], &json!({})).unwrap();
    assert_eq!(exact.limit_msat, 10_600_000);
    assert_eq!(refusal(&exact, Some(10_600_000), "regtest"), None);
    assert_eq!(refusal(&exact, Some(10_600_001), "regtest"), Some("amount"));
}

#[tokio::test]
async fn prv51_loopback_outcomes_are_recorded_before_the_next_call() {
    for (fault, last, value) in [
        (Fault::OrderLost, "order", json!(null)),
        (Fault::RenewalOn, "renewal_read", json!(true)),
        (
            Fault::SavedPaymentMethod,
            "saved_payment_methods",
            json!(false),
        ),
        (Fault::CreditOn, "credit_setting", json!("refused")),
        (Fault::CreditUnreadable, "credit_setting", json!("refused")),
        (Fault::InvoiceLost, "invoice", json!("unavailable")),
        (Fault::Amount, "invoice", json!("amount")),
        (Fault::Network, "invoice", json!("network")),
        (Fault::Hash, "invoice", json!("hash")),
        (Fault::Invalid, "invoice", json!("undecodable")),
        (Fault::Undelivered, "delivery", json!("unconfirmed")),
        (Fault::StalledDelivery, "delivery", json!("unconfirmed")),
        (Fault::None, "delivery", json!("delivered")),
    ] {
        let (outcome, history) = run_fixture(fault).await;
        match (fault, outcome) {
            (Fault::None, Outcome::PayFirstCreate { machine, .. }) => {
                assert_eq!(machine["external_id"], "1");
                assert!(history.iter().any(|(step, read)|
                    step == "credit_setting" && read["auto_apply"] == false));
            }
            (fault, Outcome::Settled { status, error, .. }) if !matches!(fault, Fault::None) => {
                assert_eq!(status, "needs_reconciliation", "{fault:?}");
                assert_eq!(
                    error["details"]["accepted"],
                    if matches!(fault, Fault::OrderLost) {
                        Value::Null
                    } else {
                        json!(true)
                    }
                );
            }
            _ => panic!("unexpected outcome for {fault:?}"),
        }
        let (step, end) = history.last().unwrap();
        let field = match fault {
            Fault::OrderLost => "accepted",
            Fault::RenewalOn => "auto_renewal_enabled",
            Fault::SavedPaymentMethod => "empty",
            Fault::Amount | Fault::Network | Fault::Hash | Fault::Invalid => "reason",
            _ => "status",
        };
        assert_eq!(step, last, "{fault:?}");
        assert_eq!(end[field], value, "{fault:?}");
    }
}

#[tokio::test]
async fn prv51_worker_retains_only_complete_unpaid_expiry_proof() {
    for (fault, complete) in [(Fault::Expired, true), (Fault::ExpiredPartial, false)] {
        let (outcome, history) = run_fixture(fault).await;
        assert!(matches!(
            outcome,
            Outcome::Settled { status, .. } if status == "needs_reconciliation"
        ));
        let (step, payment) = history.last().unwrap();
        assert_eq!(step, "payment");
        assert_eq!(payment["status"], "unpaid_expired");
        assert_eq!(payment["all_unpaid_expired"], complete, "{fault:?}");
        assert_eq!(payment["payment_hashes"], json!([TRIAL_HASH]));
        assert!(
            instant(&payment["read_at"]).unwrap()
                > instant(&payment["invoice_expiries"][TRIAL_HASH]).unwrap()
        );
    }
}

#[tokio::test]
async fn ops33_worker_records_the_paid_provisioning_match() {
    let (outcome, history) = run_fixture(Fault::Provisioning).await;
    assert!(matches!(
        outcome,
        Outcome::Settled { status, .. } if status == "needs_reconciliation"
    ));
    let [(_, payment), (step, progress), (_, delivery)] =
        history.as_slice().last_chunk::<3>().unwrap();
    assert_eq!(step, "delivery_in_progress");
    assert_eq!(payment["status"], "paid");
    assert_eq!(progress["machine"]["subscription_id"], 1);
    assert_eq!(progress["machine"]["state"], "provisioning");
    assert_eq!(delivery["status"], "unconfirmed");
}

#[tokio::test]
async fn prv51_worker_retains_an_invoice_omitted_from_the_terminal_page() {
    let (_, history) = run_fixture(Fault::ExpiredAfterSecondInvoice).await;
    let [(listing_step, listing), (payment_step, payment)] =
        history.as_slice().last_chunk::<2>().unwrap();
    assert_eq!(listing_step, "payment_listing");
    assert!(
        instant(&listing["invoice_expiries"]["another-invoice"]).unwrap()
            > instant(&payment["read_at"]).unwrap()
    );
    assert_eq!(payment_step, "payment");
    assert_eq!(payment["payment_hashes"], json!([TRIAL_HASH]));
    assert_eq!(payment["all_unpaid_expired"], true);
}

#[tokio::test]
async fn ops33_worker_records_when_confirmed_provisioning_ends() {
    let (_, history) = run_fixture(Fault::ProvisioningEnds).await;
    let states: Vec<_> = history
        .iter()
        .filter(|(step, _)| step == "delivery_in_progress")
        .map(|(_, read)| read["machine"]["state"].as_str().unwrap())
        .collect();
    assert_eq!(states, ["provisioning", "stopped"]);
    let (_, stopped) = &history[history.len() - 2];
    assert_eq!(stopped["matched_in_progress"], false);
}

#[tokio::test]
async fn ops33_running_with_address_and_unconfirmed_expiry_keeps_the_paid_match() {
    let (outcome, history) = run_fixture(Fault::ProvisioningExpiryGap).await;
    assert!(matches!(outcome, Outcome::Settled { status, .. } if status == "needs_reconciliation"));
    let progress: Vec<_> = history
        .iter()
        .filter(|(step, _)| step == "delivery_in_progress")
        .collect();
    let [(_, progress)] = progress.as_slice() else {
        panic!("the incomplete reading and outage must not clear the match");
    };
    assert_eq!(progress["matched_in_progress"], true);
    let now = Utc::now();
    let mut vm = json!({"external_id":"1","subscription_id":1,"state":"running",
        "public_ips":["192.0.2.1"],"expires":null});
    assert_eq!(provisioning_match(&vm, "1", "1"), None);
    vm["expires"] = json!(now - TimeDelta::seconds(1));
    assert!(!delivered(&vm, "1", "1", now));
    assert_eq!(provisioning_match(&vm, "1", "1"), None);

    assert_eq!(provisioning_match(&Value::Null, "1", "1"), Some(false));
}

#[tokio::test]
async fn prv13_queued_delete_waits_for_absence_and_records_credit_once() {
    let rejected_replies: &[&[u8]] = &[
        b"HTTP/1.1 404 Not\rFound\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 404\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.0 404 Not Found\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 404 Not Found\r\n",
        b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\na",
        b"HTTP/1.1 404 Not Found\r\nContent-Length : 2\r\n\r\na",
    ];
    let cases = [
        (200, 1, false, &b""[..]),
        (200, 2, true, &b""[..]),
        (200, u32::MAX, false, &b""[..]),
        (404, 1, false, &b""[..]),
        (409, 1, false, &b""[..]),
    ];
    let partial = rejected_replies
        .iter()
        .map(|&reply| (200, u32::MAX, false, reply));
    for (status, absent_on, credit_fails, partial_404) in cases.into_iter().chain(partial) {
        let fault = Fault::Delete {
            status,
            absent_on,
            credit_fails,
            partial_404,
        };
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let steps = fixture(&listener, fault);
        let result = tokio::select! {
            result = deletion::run_delete(&steps, "1", Duration::from_millis(200), Duration::from_millis(35)) => result,
            () = provider(listener, &steps, fault) => panic!("fixture listener stopped"),
        };
        let history = steps.steps.into_inner().unwrap();
        assert_eq!(history[0].0, "delete_request");
        if status == 409 || absent_on == u32::MAX {
            let error = driver_failure(&result.expect_err("unconfirmed delete must not succeed"));
            assert_eq!(error.0["details"]["accepted"], status != 409);
            assert!(!history.iter().any(|(step, _)| step == "provider_credit"));
            assert_eq!(
                history.iter().any(|(step, _)| step == "resolution_read"),
                status != 409
            );
            if !partial_404.is_empty() {
                assert_eq!(history[1].1["status"], "failed");
            }
        } else {
            assert_eq!(history[0].1["already_absent"], status == 404);
            let reads: Vec<_> = history
                .iter()
                .filter(|(step, _)| step == "resolution_read")
                .collect();
            assert_eq!(reads.len(), absent_on as usize);
            assert!(
                reads[..reads.len() - 1]
                    .iter()
                    .all(|(_, read)| read["status"] == "present")
            );
            assert_eq!(reads.last().unwrap().1["status"], "absent");
            let Ok(Outcome::DeleteGone { observed_at }) = result else {
                panic!("expected gone")
            };
            assert_eq!(json!(observed_at), reads.last().unwrap().1["read_at"]);
            let (name, credit) = history.last().unwrap();
            assert_eq!(name, "provider_credit");
            assert_eq!(credit["refund"], false);
            if credit_fails {
                assert_eq!(credit["status"], "failed");
            } else {
                assert_eq!(credit["auto_apply"], false);
                assert_eq!(credit["balances"][0]["balance"], 9999902);
            }
        }
    }
}

#[tokio::test]
async fn ops27_pay_first_delete_resolution_waits_while_present() {
    let fault = Fault::Delete {
        status: 200,
        absent_on: 2,
        credit_fails: false,
        partial_404: b"",
    };
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let steps = fixture(&listener, fault);
    tokio::select! {
        () = async {
            assert_eq!(deletion::pending_delete(&steps, "1", &Value::Null).await.unwrap(), None);
            assert!(deletion::pending_delete(&steps, "1", &Value::Null).await.unwrap().is_some());
        } => (),
        () = provider(listener, &steps, fault) => panic!("fixture listener stopped"),
    }
    let history = steps.steps.into_inner().unwrap();
    assert_eq!(
        history
            .iter()
            .map(|(step, _)| step.as_str())
            .collect::<Vec<_>>(),
        [
            "resolution_read",
            "resolution_read",
            "delete_gone",
            "provider_credit_requested",
            "provider_credit"
        ]
    );
}

#[tokio::test]
async fn ops27_delete_replays_a_durable_404_before_the_gone_step() {
    let fault = Fault::Delete {
        status: 200,
        absent_on: 1,
        credit_fails: false,
        partial_404: b"",
    };
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let steps = fixture(&listener, fault);
    let at = steps.now() - TimeDelta::seconds(1);
    let read = json!({"status":"absent","http_status":404,"external_id":"1","read_at":at});
    let history = json!({"resolution_read":read});
    let result = tokio::select! {
        answer = async {
            let first = steps.call("/get", json!({"external_id":"1"}), None).await.unwrap();
            assert!(first.is_null());
            steps.record("resolution_read", history["resolution_read"].clone()).await.unwrap();
            deletion::pending_delete(&steps, "1", &history).await.unwrap()
        } => answer,
        () = provider(listener, &steps, fault) => panic!("fixture listener stopped"),
    };
    assert_eq!(result, Some(at));
    let saved = steps.steps.into_inner().unwrap();
    assert_eq!(
        saved[1],
        ("delete_gone".to_owned(), history["resolution_read"].clone())
    );
    assert_eq!(saved.last().unwrap().0, "provider_credit");
}

// PRV-51: compare adjacent instants at the invoice time-policy boundaries.
#[test]
fn invoice_time_policy_checks_the_second_at_each_boundary() {
    let now = DateTime::from_timestamp(1_800_000_000, 0).unwrap();
    for (offset, lifetime, expected) in [
        (300, 86_400, None),
        (301, 86_400, Some("future_timestamp")),
        (300, 86_401, Some("excessive_expiry")),
        (-600, 600, Some("expired")),
        (-599, 600, None),
    ] {
        let timestamp = now + TimeDelta::seconds(offset);
        let invoice = invoice::Invoice {
            payee_pubkey: String::new(),
            fields: invoice::InvoiceFields {
                payment_hash: TRIAL_HASH.into(),
                amount_msat: Some(10_643_000),
                currency: "BTC",
                network: "regtest",
                timestamp,
                expires_at: timestamp + TimeDelta::seconds(lifetime),
            },
        };
        assert_eq!(
            invoice_refusal(
                Some(&invoice),
                &json!(TRIAL_HASH),
                10_643_000,
                "regtest",
                now
            ),
            expected
        );
    }
}
