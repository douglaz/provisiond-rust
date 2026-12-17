use super::*;
use k256::elliptic_curve::rand_core::OsRng;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use std::net::{Ipv4Addr, Ipv6Addr, SocketAddr};
use tokio::{
    io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpSocket},
    time::{sleep, timeout},
};

const URL: &str = "http://127.0.0.1:28000/api/v1/subscriptions/1";
const PAYLOAD: &[u8] = br#"{"auto_renewal_enabled":false}"#;

fn key() -> SigningKey {
    // Public scalar from BIP-340 test vector 0.
    let mut scalar = [0; 32];
    scalar[31] = 3;
    SigningKey::from_bytes(&scalar).unwrap()
}

fn client(address: SocketAddr) -> Client {
    client_with_key(address, SigningKey::random(&mut OsRng))
}

fn client_with_key(address: SocketAddr, key: SigningKey) -> Client {
    Client::new(&format!("http://{address}"), "lab".into(), key).unwrap()
}

#[tokio::test]
async fn prv5_prv12_https_verifies_the_peer_binding_and_absence() {
    const PEM: &[u8] = include_bytes!("../../tests/lnvps/fixtures/loopback-tls.pem");
    let mut certs = CertificateDer::pem_slice_iter(PEM);
    let server = certs.next().unwrap().unwrap();
    let mut roots = rustls::RootCertStore::empty();
    roots.add(certs.next().unwrap().unwrap()).unwrap();
    let config = rustls::ServerConfig::builder_with_provider(http::tls_provider())
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(vec![server], PrivateKeyDer::from_pem_slice(PEM).unwrap())
        .unwrap();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
    let ipv4 = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
    let ipv6 = TcpListener::bind((Ipv6Addr::LOCALHOST, 0)).await.unwrap();
    let address = ipv4.local_addr().unwrap();

    let mut client = Client::new(&format!("https://{address}/"), "lab".into(), key())
        .unwrap()
        .with_observer(|entry| assert!(entry.binding_matches));
    client.endpoint.set_test_roots(roots.clone());
    let server = async {
        let empty = "HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"data\":[]}";
        for (path, response) in [
            (SSH_KEYS_PATH, empty),
            ("/api/v1/image", empty),
            (
                "/api/v1/vm/1",
                "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n",
            ),
            (
                "/api/v1/vm/2",
                "HTTP/1.1 404 Not Found\r\nContent-Length: 1\r\n\r\n",
            ),
        ] {
            let (stream, _) = ipv4.accept().await.unwrap();
            let mut stream = BufReader::new(acceptor.accept(stream).await.unwrap());
            let head = read_head(&mut stream).await;
            assert!(head.starts_with(&format!("GET {path} HTTP/1.1\r\n")));
            let auth = head
                .lines()
                .find_map(|line| line.strip_prefix("Authorization: Nostr "))
                .unwrap();
            let event: Event = serde_json::from_slice(&STANDARD.decode(auth).unwrap()).unwrap();
            assert_eq!(event.tags[0], ["u", &format!("https://{address}{path}")]);
            stream.write_all(response.as_bytes()).await.unwrap();
            stream.shutdown().await.unwrap();
        }
    };
    let reads = async {
        assert!(client.list_images().await.unwrap().is_empty());
        let missing = client.get_machine("1").await.err().unwrap();
        assert_eq!(missing.0["kind"], "not_found");
        assert_eq!(missing.0["details"]["status"], 404);
        assert!(missing.0["details"]["reply_observed_at"].is_string());
        check_error(
            client.get_machine("2").await.err().unwrap(),
            "network",
            None,
            Some(false),
        );
    };
    timeout(Duration::from_secs(5), async {
        tokio::join!(reads, server)
    })
    .await
    .unwrap();

    for (listener, trusted) in [(&ipv4, false), (&ipv6, true)] {
        let mut client = Client::new(
            &format!("https://{}", listener.local_addr().unwrap()),
            "lab".into(),
            SigningKey::random(&mut OsRng),
        )
        .unwrap();
        if trusted {
            client.endpoint.set_test_roots(roots.clone());
        }
        let (result, handshake) = timeout(Duration::from_secs(5), async {
            tokio::join!(client.list_images(), async {
                let (stream, _) = listener.accept().await.unwrap();
                acceptor.accept(stream).await
            })
        })
        .await
        .unwrap();
        assert!(handshake.is_err());
        check_error(
            result.err().expect("TLS verification must fail"),
            "network",
            None,
            Some(false),
        );
    }
    let origin = endpoint(&format!("https://{}:443/", Ipv4Addr::LOCALHOST))
        .unwrap()
        .origin();
    assert_eq!(origin, format!("https://{}", Ipv4Addr::LOCALHOST));
}

#[test]
fn nip98_id_signature_body_and_freshness() {
    let key = key();
    let sign = |nonce| Event::sign(&key, 1797181462, nonce, URL, "PATCH", Some(PAYLOAD)).unwrap();
    let event = sign(Uuid::from_u128(1));
    assert_eq!(
        event.id,
        "2e8eee3d78eab42d8b750d0f77ebae58ceb2c5461135a1ec77379fd7f9d8367f"
    );
    let signature = "150eef36012614a7f1266c68caba1d9f3678fcc0eab927b440c0d1c1f428921c46ecb0a79ac9858b2f5ec88cb7114666799718e4658d10bf09cc8391b94d4f3e";
    assert_eq!(event.sig, signature);
    let raw: Vec<_> = (0..signature.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&signature[i..i + 2], 16).unwrap())
        .collect();
    key.verifying_key()
        .verify_raw(&event.id_digest(), &raw.as_slice().try_into().unwrap())
        .unwrap();
    assert_eq!(
        event.tags[3],
        [
            "payload",
            "d8237a6cb4d77029f362ccafc89ba4ab14dfcb87fbd355fac58cb6333789fbbf"
        ]
    );
    assert_ne!(sign(Uuid::new_v4()).id, sign(Uuid::new_v4()).id);
}

fn check_error(err: wire::Error, kind: &str, status: Option<u16>, accepted: Option<bool>) {
    assert_eq!(err.0["kind"], kind);
    assert_eq!(
        err.0["details"],
        json!({"status": status, "accepted": accepted})
    );
    assert_eq!(err.0["retryable"], false);
    assert!(!err.to_string().contains("provider-private-text"));
}

#[tokio::test]
async fn prv5_http_status_transport_and_deadline() {
    for (status, kind) in [
        (401, "authentication"),
        (404, "not_found"),
        (409, "conflict"),
        (429, "rate_limited"),
        (500, "provider"),
    ] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = client(listener.local_addr().unwrap());
        let server = async {
            let mut contact = accept_first_contact(&listener).await;
            reply_empty_list(&mut contact).await;
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let head = read_head(&mut stream).await;
            assert!(head.starts_with("GET /api/v1/ssh-key HTTP/1.0\r\n"));
            stream
                .get_mut()
                .write_all(
                    format!("HTTP/1.0 {status} Error\r\n\r\nprovider-private-text").as_bytes(),
                )
                .await
                .unwrap();
        };
        let (reply, ()) = tokio::join!(client.list_ssh_keys(), server);
        check_error(reply.err().unwrap(), kind, Some(status), Some(false));
    }

    let socket = TcpSocket::new_v4().unwrap();
    socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let refused = client(socket.local_addr().unwrap());
    check_error(
        refused.list_ssh_keys().await.err().unwrap(),
        "network",
        None,
        Some(false),
    );

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut client = client(listener.local_addr().unwrap());
    client.bound = Duration::from_millis(150);
    let server = async {
        let (stream, _) = listener.accept().await.unwrap();
        sleep(Duration::from_millis(225)).await;
        drop(stream);
    };
    let (reply, ()) = tokio::join!(client.list_ssh_keys(), server);
    check_error(reply.err().unwrap(), "timeout", None, Some(false));
}

async fn read_head(stream: &mut (impl AsyncBufRead + Unpin)) -> String {
    let mut head = String::new();
    while !head.ends_with("\r\n\r\n") {
        assert_ne!(stream.read_line(&mut head).await.unwrap(), 0);
    }
    head
}

async fn accept_first_contact(listener: &TcpListener) -> BufReader<tokio::net::TcpStream> {
    let (stream, _) = listener.accept().await.unwrap();
    let mut stream = BufReader::new(stream);
    assert!(
        read_head(&mut stream)
            .await
            .starts_with("GET /api/v1/ssh-key HTTP/1.0\r\n"),
        "first request must be the dedicated SSH-key list"
    );
    stream
}

async fn reply_empty_list(stream: &mut BufReader<tokio::net::TcpStream>) {
    stream
        .get_mut()
        .write_all(b"HTTP/1.0 200 OK\r\nContent-Length: 11\r\n\r\n{\"data\":[]}")
        .await
        .unwrap();
}

#[tokio::test]
async fn prv52_first_contact_precedes_concurrent_operations_on_the_same_credential() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let first = client(listener.local_addr().unwrap());
    let second = client_with_key(listener.local_addr().unwrap(), first.key.clone());
    let server = async {
        let mut contact = accept_first_contact(&listener).await;
        assert!(
            timeout(Duration::from_millis(50), listener.accept())
                .await
                .is_err()
        );
        reply_empty_list(&mut contact).await;
        let mut paths = Vec::new();
        for _ in 0..2 {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let head = read_head(&mut stream).await;
            paths.push(head.lines().next().unwrap().to_owned());
            reply_empty_list(&mut stream).await;
        }
        paths.sort();
        assert_eq!(
            paths,
            ["GET /api/v1/image HTTP/1.0", "GET /api/v1/vm HTTP/1.0"]
        );
    };
    let (images, machines, ()) = timeout(Duration::from_secs(5), async {
        tokio::join!(first.list_images(), second.list_machines(), server)
    })
    .await
    .expect("first contact and both waiting operations must finish");
    assert!(images.unwrap().is_empty() && machines.unwrap().is_empty());
}

#[tokio::test]
async fn prv52_waiting_operation_times_out_during_another_contacts_attempt() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let first = client(listener.local_addr().unwrap());
    let mut second = client_with_key(listener.local_addr().unwrap(), first.key.clone());
    second.bound = Duration::from_millis(50);
    let waiting_operation = async {
        let _contact = accept_first_contact(&listener).await;
        let reply = timeout(Duration::from_millis(500), second.order_unpaid(1, 1, 1))
            .await
            .expect("a waiting operation must finish within its own deadline");
        check_error(reply.err().unwrap(), "timeout", None, Some(false));
        assert!(
            timeout(Duration::from_millis(50), listener.accept())
                .await
                .is_err()
        );
    };
    tokio::select! {
        () = waiting_operation => {}
        _ = first.get_machine("1") => panic!("the held contact must still be pending"),
    }
}

#[tokio::test]
async fn prv52_failed_contact_prevents_the_operation_and_never_reports_absence() {
    for (status, kind) in [(404, "provider"), (401, "authentication")] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let first = client(listener.local_addr().unwrap());
        let server = async {
            let mut contact = accept_first_contact(&listener).await;
            contact
                .get_mut()
                .write_all(
                    format!("HTTP/1.0 {status} Error\r\nContent-Length: 0\r\n\r\n").as_bytes(),
                )
                .await
                .unwrap();
        };
        let (reply, ()) = tokio::join!(first.get_machine("1"), server);
        check_error(reply.err().unwrap(), kind, Some(status), Some(false));
        assert!(
            timeout(Duration::from_millis(50), listener.accept())
                .await
                .is_err()
        );
        if status == 401 {
            let second = client_with_key(listener.local_addr().unwrap(), first.key.clone());
            let reply = timeout(Duration::from_millis(150), second.order_unpaid(1, 1, 1))
                .await
                .expect("an authentication failure must stop later sends on the credential");
            check_error(reply.err().unwrap(), kind, Some(status), Some(false));
        }
    }
}

#[tokio::test]
async fn prv5_order_deadline_prevents_the_first_write_after_connect() {
    use std::{future::poll_fn, task::Poll};

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut client = client(listener.local_addr().unwrap());
    client.bound = Duration::from_millis(100);
    let server = async {
        let mut contact = accept_first_contact(&listener).await;
        reply_empty_list(&mut contact).await;
    };
    let (contact, ()) = tokio::join!(
        client.first_contact(Instant::now() + Duration::from_secs(5)),
        server
    );
    drop(contact.unwrap());

    let mut order = std::pin::pin!(client.order_unpaid(1, 1, 1));
    // Hold the call at the connect await until the socket is ready and the deadline has passed.
    poll_fn(|cx| {
        assert!(order.as_mut().poll(cx).is_pending());
        Poll::Ready(())
    })
    .await;
    let (mut stream, _) = timeout(Duration::from_secs(1), listener.accept())
        .await
        .expect("the order must start connecting before its deadline")
        .unwrap();
    sleep(client.bound).await;

    let reply = order.await;
    let mut received = Vec::new();
    stream.read_to_end(&mut received).await.unwrap();
    assert!(received.is_empty(), "order bytes sent after the deadline");
    check_error(reply.err().unwrap(), "timeout", None, Some(false));
}

#[tokio::test]
async fn prv5_lost_order_reply_is_ambiguous_and_only_sent_once() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = client(listener.local_addr().unwrap());
    let server = async {
        let mut contact = accept_first_contact(&listener).await;
        reply_empty_list(&mut contact).await;
        let (stream, _) = listener.accept().await.unwrap();
        let mut reader = BufReader::new(stream);
        let head = read_head(&mut reader).await;
        assert!(head.starts_with("POST /api/v1/vm HTTP/1.0\r\n"));
        let len = head
            .lines()
            .find_map(|line| line.strip_prefix("Content-Length: "))
            .unwrap()
            .parse()
            .unwrap();
        let mut body = vec![0; len];
        reader.read_exact(&mut body).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&body).unwrap(),
            json!({"template_id": 1, "image_id": 1, "ssh_key_id": 1})
        );
        drop(reader);
    };
    let (reply, ()) = tokio::join!(client.order_unpaid(1, 1, 1), server);
    check_error(reply.err().unwrap(), "network", None, None);
    assert!(
        timeout(Duration::from_millis(100), listener.accept())
            .await
            .is_err()
    );
}

#[test]
fn dom9_and_prv12_trial_shapes() {
    // Relevant fields from the trial's boot-3-api-vm.json and order-create.json.
    let template = json!({
        "id":1, "name":"lab-tiny", "region":{"id":1,"name":"lab"},
        "cost_plan":{"id":1,"currency":"BTC","amount":10000000,"interval_amount":1,"interval_type":"month"}
    });
    let monthly = offer(template.clone()).unwrap().unwrap();
    assert_eq!(monthly.recurring_price, "0.0001");
    assert_eq!(monthly.recurring_period, "month");
    assert_eq!(monthly.setup_fee, "0");
    assert!(monthly.billing_unit.is_none() && !monthly.sellable);
    let mut sub_sat = template.clone();
    sub_sat["cost_plan"]["amount"] = json!(1);
    let sub_sat = offer(sub_sat).unwrap().unwrap();
    assert_eq!(sub_sat.recurring_price, "0.00000000001");
    assert!(sub_sat.first_unit_sats.is_none() && !sub_sat.sellable);

    let mut vm = json!({"id":1,"created":"2026-12-13T17:04:22Z","expires":null,
        "mac_address":"ff:ff:ff:ff:ff:ff","image":{"id":1},"template":template,
        "ssh_key":{"id":1},"ip_assignments":[],"status":{"state":"unknown"},"subscription_id":1});
    let map = |raw| {
        serde_json::from_value::<Vm>(raw)
            .unwrap()
            .machine("lab")
            .unwrap()
    };
    assert_eq!(map(vm.clone()).state, MachineState::Requested);
    vm["expires"] = json!("2027-01-13T17:04:29Z");
    vm["status"]["state"] = json!("running");
    vm["ip_assignments"] = json!([{"ip":"10.77.0.2/24","reverse_dns":null}]);
    let paid = map(vm);
    assert_eq!(paid.state, MachineState::Running);
    assert_eq!(paid.public_ips, ["10.77.0.2".parse::<IpAddr>().unwrap()]);

    let sub: Subscription = serde_json::from_str(
        r#"{"id":1,"expires":null,"is_active":false,"auto_renewal_enabled":false}"#,
    )
    .unwrap();
    assert!(!sub.is_active && !sub.auto_renewal_enabled && sub.expires.is_none());
}

#[test]
fn dom16_disabled_account_keeps_read_and_delete_capabilities() {
    let mut config = json!({
        "kind":"local_simulator", "account":"lab",
        "capabilities":["list_offers","provision_virtual","delete_machine"],
        "allow_orders":true, "channel":"orders", "channels":["orders"],
        "correlator":"operation_id", "temporary_keys":false, "offer_is_resource":false,
        "delete_shape":"immediate_destroy", "surviving_attachments":[], "negative_seconds":60,
        "order_budget":{"limit":1,"per_seconds":60}, "stop_cost":true,
        "margin_bps":0, "max_rate_outage_seconds":60, "meter_seconds":1,
        "call_seconds":1, "visibility_seconds":1, "resolution_seconds":1,
        "read_seconds":1, "hold_seconds":1, "margin_seconds":1
    });
    assert_eq!(engine_descriptor("lab", &config).unwrap(), config);
    config["allow_orders"] = json!(false);
    assert!(
        crate::pricing::validate_descriptor(&config).is_err(),
        "a persisted effective descriptor must not retain disabled ordering"
    );
    assert_eq!(
        engine_descriptor("lab", &config).unwrap()["capabilities"],
        json!(["list_offers", "delete_machine"])
    );
    config["capabilities"][1] = json!("unknown");
    assert!(engine_descriptor("lab", &config).is_err());
    config["capabilities"][1] = json!("provision_virtual");
    config["allow_orders"] = json!("false");
    assert!(engine_descriptor("lab", &config).is_err());
    config.as_object_mut().unwrap().remove("allow_orders");
    assert!(engine_descriptor("lab", &config).is_err());
}

#[test]
fn prv6_loopback_prv44_declaration_and_dom16_refusal() {
    for address in [
        "http://192.0.2.1:80",
        "http://localhost:80",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:80/redirect",
    ] {
        assert!(
            Client::new(address, "lab".into(), key()).is_err(),
            "{address}"
        );
    }
    for id in [
        "",
        "+1",
        "1/renew",
        "1%2f",
        "1?",
        "1#",
        "18446744073709551616",
    ] {
        assert!(decimal_id(id).is_err(), "{id}");
    }
    let client = client("127.0.0.1:80".parse().unwrap());
    let descriptor = serde_json::to_value(client.describe_capabilities()).unwrap();
    assert_eq!(
        descriptor["capabilities"],
        json!(["list_offers", "delete_machine"])
    );
    assert_eq!(descriptor["stop_cost"], true);
    assert_eq!(descriptor["delete_shape"], "immediate_destroy");
    assert_eq!(descriptor["allow_orders"], false);
    assert_eq!(
        descriptor["ordering_channels"][0]["provider_payment"],
        "pay_first"
    );
    assert_eq!(descriptor["ordering_channels"][0]["correlator"], "none");
    assert!(crate::pricing::validate_descriptor(&descriptor).is_err());
    assert!(format!("{client:?}").contains(wire::REDACTED));
}

#[tokio::test]
async fn prv41_late_authentication_failure_stops_the_shared_credential() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let first = client(address);
    let server = async {
        reply_empty_list(&mut accept_first_contact(&listener).await).await;
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        assert!(
            read_head(&mut stream)
                .await
                .starts_with("GET /api/v1/vm HTTP/1.0")
        );
        stream
            .get_mut()
            .write_all(b"HTTP/1.0 401 Error\r\nContent-Length: 0\r\n\r\n")
            .await
            .unwrap();
    };
    let (reply, ()) = tokio::join!(first.list_machines(), server);
    check_error(
        reply.err().unwrap(),
        "authentication",
        Some(401),
        Some(false),
    );
    let second = client_with_key(address, first.key.clone());
    check_error(
        second.order_unpaid(1, 1, 1).await.err().unwrap(),
        "authentication",
        Some(401),
        Some(false),
    );
    assert!(
        timeout(Duration::from_millis(30), listener.accept())
            .await
            .is_err()
    );
}

#[test]
fn prv13_prv51_adapter_allows_only_the_declared_calls() {
    for (method, path) in [
        ("POST", "/api/v1/vm/1/renew"),
        ("DELETE", "/api/v1/vm"),
        ("DELETE", "/api/v1/vm/abc"),
        ("DELETE", "/api/v1/vm/1/renew"),
        ("DELETE", "/api/v1/ssh-key/invalid"),
        ("PATCH", "/api/v1/account/credit"),
        ("POST", "/api/v1/account/credit/topup"),
        ("GET", "/api/v1/account/credit/events"),
        ("GET", "/api/v1/account/credit?auto_apply=true"),
        ("POST", "/api/v1/vm/1/pay"),
        ("GET", "/api/v1/vm/1/start"),
        ("POST", "/api/v1/subscriptions/1/payments"),
        ("GET", "/api/v1/vm/1/renew?credit=true"),
    ] {
        assert!(!allowed_request(method, path), "{method} {path}");
    }
    assert!(allowed_request("GET", "/api/v1/vm/1/renew"));
    assert!(allowed_request("DELETE", "/api/v1/vm/1"));
    assert!(allowed_request("DELETE", "/api/v1/ssh-key/1"));
    assert!(allowed_request("GET", "/api/v1/account/credit"));
}
