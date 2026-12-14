use super::*;
use crate::lnvps::invoice::tests::{TRIAL_HASH, at};
use chrono::TimeDelta;
use k256::{elliptic_curve::rand_core::OsRng, schnorr::SigningKey};
use std::sync::{Mutex, atomic::AtomicI64};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    time::timeout,
};

struct Fixture {
    provider: crate::provider::Driver,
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
        let reply = crate::engine::reconciliation::read_before(
            deadline,
            self.provider.call_entered(&descriptor, path, &fields),
        )
        .await?;
        if self.expire && path == "/payments" {
            self.timestamp.fetch_add(601, Ordering::Relaxed);
        }
        Ok(reply)
    }

    async fn record(&self, step: &str, value: Value) -> Result<()> {
        let mut history = self.steps.lock().unwrap();
        if !matches!(step, "payment_listing" | "delivery_in_progress") {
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
    StalledDelivery,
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
        let line = head.lines().next().unwrap().trim_end_matches(" HTTP/1.0");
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
            "GET /api/v1/vm/1/renew" => {
                assert!(has_step("invoice_requested") && has_step("renewal_read"));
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
            "GET /api/v1/vm/1" => {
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

async fn run_fixture(fault: Fault) -> (Outcome, Vec<(String, Value)>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = crate::lnvps::Client::new(
        &format!("http://{}", listener.local_addr().unwrap()),
        "fixture".into(),
        SigningKey::random(&mut OsRng),
    )
    .unwrap();
    let fixture = Fixture {
        provider: crate::provider::Driver::Lnvps(Box::new(client)),
        steps: Mutex::default(),
        timestamp: AtomicI64::new(Utc::now().timestamp()),
        expire: matches!(
            fault,
            Fault::Expired | Fault::ExpiredPartial | Fault::ExpiredAfterSecondInvoice
        ),
    };
    let terms = Terms {
        template_id: 1,
        public_key: "ssh-ed25519 fixture",
        limit_msat: 10_000_000,
    };
    let delivery = Duration::from_millis(
        if matches!(fault, Fault::Provisioning | Fault::ProvisioningEnds) {
            250
        } else {
            60
        },
    );
    let outcome = timeout(Duration::from_secs(5), async {
        tokio::select! {
            answer = run(&fixture, terms, "regtest", delivery, Duration::from_millis(10)) => answer.unwrap(),
            () = provider(listener, &fixture, fault) => panic!("fixture listener stopped"),
        }
    }).await.unwrap_or_else(|_| panic!("{fault:?} did not settle within the test bound"));
    (outcome, fixture.steps.into_inner().unwrap())
}

#[tokio::test]
async fn prv51_loopback_outcomes_are_recorded_before_the_next_call() {
    for (fault, last, value) in [
        (Fault::OrderLost, "order", json!(null)),
        (Fault::RenewalOn, "renewal_read", json!(true)),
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
                assert_eq!(machine["external_id"], "1")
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
