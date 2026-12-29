use super::*;
use crate::terms::{engine_descriptor, eur_basis};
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
    const PEM: &[u8] = include_bytes!("../../../../tests/lnvps/fixtures/loopback-tls.pem");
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

/// CNF-322: the driver states that the request never left, and only here.
fn check_never_sent(err: wire::Error, kind: &str) {
    assert_eq!(err.0["kind"], kind);
    assert_eq!(
        err.0["details"],
        json!({"status": null, "accepted": false, "never_sent": true})
    );
}

#[tokio::test]
async fn cnf322_only_a_request_without_a_sent_byte_carries_the_statement() {
    // Refused before the credential's first contact, then for the request itself.
    let socket = TcpSocket::new_v4().unwrap();
    socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let refused = client(socket.local_addr().unwrap());
    check_never_sent(
        refused.order_unpaid(1, 1, 1).await.err().unwrap(),
        "network",
    );
    *refused.contact.lock().await = Some(Contact::Accepted);
    let order = refused.order_unpaid(1, 1, 1).await.err().unwrap();
    check_never_sent(order, "network");
    let key = refused.register_ssh_key("order", "ssh-ed25519 fixture");
    check_never_sent(key.await.err().unwrap(), "network");
    check_never_sent(
        refused
            .delete_machine_observing("1", None)
            .await
            .err()
            .unwrap(),
        "network",
    );
    // A read, and a change that follows an accepted order, say nothing about it.
    for error in [
        refused.list_images().await.err().unwrap(),
        refused.disable_renewal("1").await.err().unwrap(),
        refused.request_invoice("1").await.err().unwrap(),
        refused.delete_ssh_key(1).await.err().unwrap(),
    ] {
        check_error(error, "network", None, Some(false));
    }

    // The TLS setup does not finish: the peer closes, or never answers.
    for (answers, kind) in [(false, "timeout"), (true, "network")] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut hosted = client(listener.local_addr().unwrap());
        hosted.endpoint = endpoint(&format!("https://{}", listener.local_addr().unwrap())).unwrap();
        hosted.bound = Duration::from_millis(150);
        *hosted.contact.lock().await = Some(Contact::Accepted);
        let (reply, _held) = tokio::join!(hosted.delete_machine_observing("1", None), async {
            let (stream, _) = listener.accept().await.unwrap();
            (!answers).then_some(stream)
        });
        check_never_sent(reply.err().unwrap(), kind);
    }

    // From the first byte on, the same kinds do not carry it.
    for (bytes, kind) in [(1, "network"), (usize::MAX, "timeout")] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut sent = client(listener.local_addr().unwrap());
        sent.bound = Duration::from_millis(150);
        *sent.contact.lock().await = Some(Contact::Accepted);
        let (reply, _held) = tokio::join!(sent.delete_machine_observing("1", None), async {
            let (mut stream, _) = listener.accept().await.unwrap();
            if bytes == 1 {
                stream.read_exact(&mut [0]).await.unwrap();
                return None;
            }
            Some(stream)
        });
        check_error(reply.err().unwrap(), kind, None, None);
    }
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
    let mut slow_client = client(listener.local_addr().unwrap());
    slow_client.bound = Duration::from_millis(150);
    let server = async {
        let (stream, _) = listener.accept().await.unwrap();
        sleep(Duration::from_millis(225)).await;
        drop(stream);
    };
    let (reply, ()) = tokio::join!(slow_client.list_ssh_keys(), server);
    check_error(reply.err().unwrap(), "timeout", None, Some(false));

    // PRV-5: a redirect can follow a mutation the provider already performed.
    let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, 0))
        .await
        .unwrap();
    let client = client(listener.local_addr().unwrap());
    let server = async {
        let mut contact = accept_first_contact(&listener).await;
        reply_empty_list(&mut contact).await;
        let mut stream = fixture_request(&listener, "POST /api/v1/ssh-key", true).await;
        stream
            .write_all(b"HTTP/1.0 303 See Other\r\nLocation: /api/v1/ssh-key/1\r\nContent-Length: 0\r\n\r\n")
            .await
            .unwrap();
    };
    let (reply, ()) = tokio::join!(
        client.register_ssh_key("order", "ssh-ed25519 fixture"),
        server
    );
    check_error(reply.err().unwrap(), "provider", Some(303), None);
    assert!(
        timeout(Duration::from_millis(50), listener.accept())
            .await
            .is_err()
    );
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

async fn fixture_request(
    listener: &TcpListener,
    request: &str,
    signed: bool,
) -> tokio::net::TcpStream {
    let (stream, _) = listener.accept().await.unwrap();
    let mut stream = BufReader::new(stream);
    let head = read_head(&mut stream).await;
    assert!(
        head.starts_with(&format!("{request} HTTP/")),
        "expected {request}"
    );
    assert_eq!(head.contains("\r\nAuthorization: Nostr "), signed);
    if let Some(length) = head
        .lines()
        .find_map(|line| line.strip_prefix("Content-Length: "))
    {
        stream
            .read_exact(&mut vec![0; length.parse().unwrap()])
            .await
            .unwrap();
    }
    stream.into_inner()
}

const TEMPLATES: &str = "GET /api/v1/vm/templates";
const QUOTE: &str = "POST /api/v1/vm/custom-template/price";

fn monthly_price(currency: &str, amount: u64) -> Value {
    json!({"currency":currency, "amount":amount, "interval_type":"month", "interval_amount":1})
}

fn catalogue_fixture(client: &mut Client, ids: &[&str], standard: bool) -> Value {
    client.custom_offers = custom_offers(&json!({"custom_offers": ids.iter().map(|id| {
        json!({"id":id, "name":id, "pricing_id":7, "cpu":1, "memory":1073741824_u64,
               "disk":10737418240_u64, "disk_type":"ssd", "disk_interface":"pcie", "transfer_gb":500})
    }).collect::<Vec<_>>()})).unwrap();
    let templates = if standard {
        vec![
            json!({"id":1, "name":"Standard", "region":{"id":1}, "cost_plan":monthly_price("BTC", 10_000_000)}),
        ]
    } else {
        vec![]
    };
    json!({"data":{"templates":templates, "custom_template":[{
        "id":7, "name":"Custom", "region":{"id":1}, "interval_type":"month", "interval_amount":1,
        "min_cpu":1, "max_cpu":1, "min_memory":1073741824_u64, "max_memory":1073741824_u64,
        "min_ip4":1, "max_ip4":1, "min_ip6":1, "max_ip6":1,
        "disks":[{"disk_type":"ssd", "disk_interface":"pcie", "min_disk":10737418240_u64, "max_disk":10737418240_u64}],
        "transfer":{"min":500,"max":500}
    }]}})
}

#[tokio::test]
async fn prv41_only_signed_401_rejects_the_credential() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut client = client(listener.local_addr().unwrap());
    let catalogue = catalogue_fixture(&mut client, &["fixture"], false);
    let server = async {
        reply_empty_list(&mut accept_first_contact(&listener).await).await;
        let mut standard = fixture_request(&listener, TEMPLATES, true).await;
        http::respond(&mut standard, 200, &catalogue, &[])
            .await
            .unwrap();
        let mut quote = fixture_request(&listener, QUOTE, false).await;
        http::respond(&mut quote, 401, &Value::Null, &[])
            .await
            .unwrap();
        let mut signed = fixture_request(&listener, "GET /api/v1/ssh-key", true).await;
        http::respond(&mut signed, 401, &Value::Null, &[])
            .await
            .unwrap();
    };
    let reads = async {
        let quote = client.list_offers().await.err().unwrap();
        assert!(matches!(
            &*client.contact.lock().await,
            Some(Contact::Accepted)
        ));
        let signed = client.list_ssh_keys().await.err().unwrap();
        (quote, signed)
    };
    let ((quote, signed), ()) = tokio::join!(reads, server);
    check_error(quote, "provider", Some(401), Some(false));
    check_error(signed, "authentication", Some(401), Some(false));
    assert!(matches!(
        &*client.contact.lock().await,
        Some(Contact::Refused)
    ));
}

#[tokio::test]
async fn prv50_quote_failure_preserves_orderable_standard_btc() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut client = client(listener.local_addr().unwrap());
    let catalogue = catalogue_fixture(&mut client, &["unavailable", "available"], true);
    let server = async {
        reply_empty_list(&mut accept_first_contact(&listener).await).await;
        let mut standard = fixture_request(&listener, TEMPLATES, true).await;
        http::respond(&mut standard, 200, &catalogue, &[])
            .await
            .unwrap();
        for (status, reply) in [
            (503, Value::Null),
            (200, json!({"data":monthly_price("BTC", 10_000_000)})),
        ] {
            let mut quote = fixture_request(&listener, QUOTE, false).await;
            http::respond(&mut quote, status, &reply, &[])
                .await
                .unwrap();
        }
    };
    let (offers, fixture) = tokio::join!(
        client.list_offers(),
        timeout(Duration::from_secs(2), server)
    );
    let mut offers = offers
        .expect("a custom quote failure must preserve the standard catalogue")
        .into_iter();
    fixture.unwrap();
    let descriptor = json!({"currency":"BTC", "image_id":1});
    let standard = engine_offer(offers.next().unwrap(), &descriptor);
    assert_eq!(standard["sellable"], true);
    let mut key_blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20".to_vec();
    key_blob.extend([42; 32]);
    validate_create(
        &json!({"offer":standard["id"], "image":"1", "region":"1",
        "ssh_public_keys":[format!("ssh-ed25519 {}", STANDARD.encode(key_blob))]}),
        &descriptor,
        &standard,
    )
    .unwrap();
    assert_eq!(offers.next().unwrap().id, "custom:available");
    assert!(offers.next().is_none());
}

#[tokio::test]
async fn prv50_listing_shares_deadline_with_quotes_and_rate() {
    for (ids, stalled_request) in [
        (&["ready", "stalled", "skipped"][..], QUOTE),
        (&["ready"][..], "GET /api/v1/exchange-rate"),
    ] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut client = client(listener.local_addr().unwrap());
        client.bound = Duration::from_millis(500);
        let catalogue = catalogue_fixture(&mut client, ids, true);
        let server = async {
            reply_empty_list(&mut accept_first_contact(&listener).await).await;
            let mut standard = fixture_request(&listener, TEMPLATES, true).await;
            sleep(Duration::from_millis(300)).await;
            http::respond(&mut standard, 200, &catalogue, &[])
                .await
                .unwrap();
            let mut quote = fixture_request(&listener, QUOTE, false).await;
            http::respond(
                &mut quote,
                200,
                &json!({"data":monthly_price("EUR", 450)}),
                &[],
            )
            .await
            .unwrap();
            let mut stalled = fixture_request(&listener, stalled_request, false).await;
            assert_eq!(stalled.read(&mut [0]).await.unwrap(), 0);
        };
        let read = async {
            let started = Instant::now();
            let offers = client.list_offers().await;
            assert!(
                started.elapsed() < client.bound + Duration::from_millis(150),
                "{stalled_request} exceeded the listing deadline: {:?}",
                started.elapsed()
            );
            offers.unwrap()
        };
        let (offers, fixture) = tokio::join!(read, timeout(Duration::from_secs(2), server));
        fixture.unwrap();
        assert_eq!(offers.len(), 2);
        assert_eq!(offers[0].id, "1");
        assert_eq!(offers[1].id, "custom:ready");
        assert_eq!(offers[1].recurring_price, "4.5");
        assert!(offers[1].metadata.get("quote_rate").is_none());
        assert!(
            timeout(Duration::from_millis(20), listener.accept())
                .await
                .is_err()
        );
    }
}

#[tokio::test]
async fn prv51_saved_methods_require_an_object_with_array_data() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = client(listener.local_addr().unwrap());
    let replies = [
        json!([[]]),
        json!({}),
        json!({"data":{}}),
        Value::Null,
        json!({"data":[]}),
        json!({"data":[{}]}),
    ];
    let server = async {
        reply_empty_list(&mut accept_first_contact(&listener).await).await;
        for reply in replies {
            let mut stream = fixture_request(&listener, "GET /api/v1/payment-methods", true).await;
            http::respond(&mut stream, 200, &reply, &[]).await.unwrap();
        }
    };
    let reads = async {
        for _ in 0..4 {
            check_error(
                client
                    .saved_payment_methods_empty()
                    .await
                    .expect_err("malformed reply authorized invoice"),
                "provider",
                Some(200),
                Some(false),
            );
        }
        assert!(client.saved_payment_methods_empty().await.unwrap());
        assert!(!client.saved_payment_methods_empty().await.unwrap());
    };
    tokio::join!(reads, server);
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
        check_never_sent(reply.err().unwrap(), "timeout");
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
            assert!(super::super::was_not_sent(&reply.err().unwrap()));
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
    check_never_sent(reply.err().unwrap(), "timeout");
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
    // LDG-4 (pvr-c8g1): a price one millisatoshi above a whole satoshi still sells.
    let mut msat = template.clone();
    msat["cost_plan"]["amount"] = json!(10_000_001);
    let msat = engine_offer(offer(msat).unwrap().unwrap(), &json!({}));
    assert_eq!(msat["recurring_price"], "0.00010000001");
    assert_eq!(msat["sellable"], true);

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
    let declared = engine_descriptor("lab", &config).unwrap();
    assert_eq!(declared["capabilities"], config["capabilities"]);
    assert_eq!(
        declared["ordering_channels"],
        json!([{
            "name":"orders","provider_payment":"invoiced_later","correlator":"operation_id",
            "offer_is_resource":false,"order_budget":{"limit":1,"per":60}
        }])
    );
    for field in [
        "billing_unit",
        "traffic_bound",
        "cancellation_bound",
        "rescue_address_family",
    ] {
        assert_eq!(declared.get(field), Some(&Value::Null), "{field}");
    }
    assert_eq!(
        declared["visibility_window"],
        json!({"declared_seconds":1,"sample_size":0,"unmeasured":true})
    );
    assert_eq!(
        declared["evidence_sources"],
        json!({"delete":["write_goal_state","resource_read"]})
    );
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
    // CNF-18: a channel without a valid order budget is refused.
    config["order_budget"]["limit"] = json!(0);
    assert!(engine_descriptor("lab", &config).is_err());
    config["order_budget"]["limit"] = json!(1);
    // OVR-19 (LDG-76): the bitcoin_direct declaration is a boolean, and may be omitted.
    for (declared, accepted) in [
        (json!(true), true),
        (json!(false), true),
        (json!("true"), false),
        (Value::Null, false),
    ] {
        config["bitcoin_direct"] = declared;
        assert_eq!(engine_descriptor("lab", &config).is_ok(), accepted);
    }
    config.as_object_mut().unwrap().remove("bitcoin_direct");
    config["allow_orders"] = json!("false");
    assert!(engine_descriptor("lab", &config).is_err());
    config.as_object_mut().unwrap().remove("allow_orders");
    assert!(engine_descriptor("lab", &config).is_err());
}

#[test]
fn d109_pilot_descriptor_requires_a_bounded_positive_integer() {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, 1));
    let mut config = json!({"kind":"lnvps","allow_orders":true,"base_url":format!("http://{address}"),
        "currency":"EUR","network":"regtest","image_id":1,"delivery_seconds":1,"negative_seconds":1,
        "meter_seconds":1,"call_seconds":1,"visibility_seconds":1,"resolution_seconds":1,
        "read_seconds":1,"hold_seconds":1,"margin_seconds":1,"max_rate_outage_seconds":1,"margin_bps":0});
    assert!(
        engine_descriptor("lab", &config)
            .unwrap()
            .get("internal_pilot")
            .is_none()
    );
    // OVR-19: a stated false is an omitted flag. It states no cap and enables nothing.
    config["internal_pilot"] = json!(false);
    let disabled = engine_descriptor("lab", &config).unwrap();
    assert_eq!(pilot_limit_msat(&disabled).unwrap(), None);
    assert!(eur_basis(&disabled, "custom:fixture").is_none());
    assert!(order_template("custom:fixture", &disabled).is_err());
    let largest = u64::MAX / 1000;
    let valid = json!({"max_invoice_sats":largest,"max_daily_invoice_sats":50_000,"max_monthly_invoice_sats":100_000,"dedicated_payer":true,"operator_only":true,
        "eur_rate":{"source":"lnvps_exchange_rate","max_age_seconds":900,
            "offers":["custom:fixture"],"approval":"admission record"}});
    config["internal_pilot"] = valid.clone();
    let descriptor = engine_descriptor("lab", &config).unwrap();
    assert_eq!(pilot_limit_msat(&descriptor).unwrap(), Some(largest * 1000));
    assert!(eur_basis(&descriptor, "custom:fixture").is_some());
    assert!(eur_basis(&descriptor, "custom:other").is_none());
    // OVR-19: enabling the pilot requires its positive per-invoice cap.
    let mut invalid_records = vec![Value::Null, json!(true), json!([]), json!({})];
    // CNF-380: the cap, dedicated payer, operator-only isolation and an approved basis.
    for (pointer, value) in [
        ("/max_invoice_sats", json!(0)),
        ("/max_invoice_sats", json!(-1)),
        ("/max_invoice_sats", json!(1.5)),
        ("/max_invoice_sats", json!("1")),
        ("/max_invoice_sats", json!(largest + 1)),
        ("/max_invoice_sats", Value::Null),
        ("/dedicated_payer", json!(false)),
        ("/operator_only", json!(false)),
        ("/operator_only", Value::Null),
        ("/extra", json!(true)),
        ("/eur_rate/source", json!("median")),
        ("/eur_rate/max_age_seconds", json!(0)),
        ("/eur_rate/offers", json!([])),
        ("/eur_rate/approval", json!(" ")),
    ] {
        let mut record = valid.clone();
        let (parent, key) = pointer.rsplit_once('/').unwrap();
        let fields = record.pointer_mut(parent).unwrap().as_object_mut().unwrap();
        if value.is_null() {
            fields.remove(key);
        } else {
            fields.insert(key.into(), value);
        }
        invalid_records.push(record);
    }
    for invalid in invalid_records {
        config["internal_pilot"] = invalid;
        assert_eq!(
            engine_descriptor("lab", &config).unwrap_err().to_string(),
            "invalid LNVPS internal_pilot"
        );
    }
}

#[test]
fn cnf381_pilot_requires_both_whole_sat_ceilings() {
    let max = i64::MAX as u64 / 1_000;
    let valid = json!({"max_invoice_sats":12000,"max_daily_invoice_sats":max,
        "max_monthly_invoice_sats":max,"dedicated_payer":true,"operator_only":true});
    for field in ["max_daily_invoice_sats", "max_monthly_invoice_sats"] {
        let mut pilot = valid.clone();
        pilot.as_object_mut().unwrap().remove(field);
        assert!(
            pilot_limit_msat(&json!({"internal_pilot":pilot})).is_err(),
            "missing {field}"
        );
        for value in [
            json!(0),
            json!(-1),
            json!(1.5),
            json!(1.0),
            json!("1"),
            json!(max + 1),
        ] {
            let mut pilot = valid.clone();
            pilot[field] = value;
            assert!(
                pilot_limit_msat(&json!({"internal_pilot":pilot})).is_err(),
                "{field}"
            );
        }
        let mut pilot = valid.clone();
        pilot[field] = json!(1);
        assert_eq!(
            pilot_limit_msat(&json!({"internal_pilot":pilot})).unwrap(),
            Some(12_000_000)
        );
    }
}

#[test]
fn cnf380_pilot_rejects_positional_records() {
    let config = json!({"internal_pilot":[12_000, true, true, null, [{
        "offer":"1","throttled_no_overage_gb":500,"billed_overage":true,
        "post_pay_traffic":false,"observed_on":"2026-12-17","reference":"fixture terms"
    }]]});
    assert_eq!(
        pilot_limit_msat(&config).unwrap_err().to_string(),
        "invalid LNVPS internal_pilot"
    );
}

#[test]
fn cnf380_pilot_requires_representable_rate_age() {
    let mut config = json!({"internal_pilot":{"max_invoice_sats":12_000,"max_daily_invoice_sats":50_000,"max_monthly_invoice_sats":100_000,
        "dedicated_payer":true,"operator_only":true,"eur_rate":{"source":"lnvps_exchange_rate",
        "max_age_seconds":900,"offers":["1"],"approval":"fixture admission record"}}});
    assert_eq!(pilot_limit_msat(&config).unwrap(), Some(12_000_000));
    assert!(eur_basis(&config, "1").is_some());
    for seconds in [i64::MAX as u64 + 1, i64::MAX as u64] {
        config["internal_pilot"]["eur_rate"]["max_age_seconds"] = json!(seconds);
        assert!(pilot_limit_msat(&config).is_err(), "{seconds}");
        assert!(eur_basis(&config, "1").is_none());
    }
}

#[test]
fn d109_custom_and_eur_require_the_pilot_and_proven_traffic_terms() {
    use crate::pricing::indicative_eur_rate;
    use crate::terms::{RATE_SOURCE, fresh_pay_first_rate, pay_first_rate, sellable};
    let mut descriptor = json!({"kind":"lnvps","provider_payment":"pay_first","stop_cost":true,
        "capabilities":["delete_machine"],"currency":"EUR","margin_bps":0,
        "meter_seconds":1,"call_seconds":1,"visibility_seconds":1,"resolution_seconds":1,
        "read_seconds":1,"hold_seconds":1,"margin_seconds":1});
    let observed = Utc::now();
    let quote = indicative_eur_rate("41218.25", observed, RATE_SOURCE).unwrap();
    let mut offer = json!({"id":"custom:fixture","kind":"virtual","currency":"EUR","recurring_price":"4.5",
        "setup_fee":"0","recurring_period":"month","period_seconds":MONTH_BOUND,
        "billing_unit":{"seconds":MONTH_BOUND,"native_floor":null},"cancellation_bound":Utc::now().date_naive().to_string(),
        "traffic_bound":{"throttled_no_overage_gb":500},"attachments":[],"sellable":true,
        "metadata":{"quote_rate":quote}});
    assert!(!sellable(&offer, &descriptor));
    assert!(order_template("custom:fixture", &descriptor).is_err());
    descriptor["internal_pilot"] = json!({"max_invoice_sats":10_000,"max_daily_invoice_sats":50_000,"max_monthly_invoice_sats":100_000,"dedicated_payer":true,
        "operator_only":true});
    assert!(
        !sellable(&offer, &descriptor),
        "OVR-20: EUR needs an approved basis"
    );
    descriptor["internal_pilot"]["eur_rate"] = json!({"source":"lnvps_exchange_rate",
        "max_age_seconds":900,"offers":["custom:fixture"],"approval":"admission record"});
    assert!(
        !sellable(&offer, &descriptor),
        "PRV-13b: a throttle needs dated evidence"
    );
    descriptor["internal_pilot"]["traffic_evidence"] = json!([{"offer":"custom:fixture",
        "throttled_no_overage_gb":500,"billed_overage":false,"post_pay_traffic":false,
        "observed_on":"2026-12-17","reference":"admission record"}]);
    assert!(sellable(&offer, &descriptor));
    offer["id"] = json!("1");
    offer["traffic_bound"] = json!("unlimited");
    assert!(
        !sellable(&offer, &descriptor),
        "the basis is approved per offer"
    );
    offer["id"] = json!("custom:fixture");
    offer["traffic_bound"] = json!({"throttled_no_overage_gb":500});
    // OVR-20: acceptance needs a fresh observation; the claim reuses the accepted rate.
    let boundary = observed + chrono::TimeDelta::seconds(900);
    let tick = chrono::TimeDelta::milliseconds(1);
    assert_eq!(
        fresh_pay_first_rate(&offer, &descriptor, boundary),
        Some(quote.clone())
    );
    assert_eq!(
        fresh_pay_first_rate(&offer, &descriptor, observed - tick),
        None
    );
    assert_eq!(
        fresh_pay_first_rate(&offer, &descriptor, boundary + tick),
        None
    );
    assert_eq!(pay_first_rate(&offer, &descriptor), Some(quote));
    for numerator in [json!(0), json!("NaN"), json!(null)] {
        offer["metadata"]["quote_rate"]["rate_num"] = numerator;
        assert_eq!(pay_first_rate(&offer, &descriptor), None);
    }
    offer["metadata"]
        .as_object_mut()
        .unwrap()
        .remove("quote_rate");
    assert_eq!(fresh_pay_first_rate(&offer, &descriptor, observed), None);
    assert!(
        sellable(&offer, &descriptor),
        "a missing current rate leaves the sale terms"
    );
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
    let descriptor = serde_json::to_value(crate::terms::declaration(
        &client.account,
        client.allow_orders,
    ))
    .unwrap();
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
    // The provider saw one refusal. This is a local error with no upstream status.
    let prevented = second.order_unpaid(1, 1, 1).await.err().unwrap();
    assert_eq!(prevented.0["kind"], "authentication");
    assert!(prevented.0["details"]["status"].is_null());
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
