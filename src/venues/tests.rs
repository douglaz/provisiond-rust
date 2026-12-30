use super::*;
use crate::ledger::rates::Price;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use serde_json::json;
use std::sync::Arc;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    time::timeout,
};

/// Each venue's reply as it was read once by hand on 2026-12-29, about 17:15 UTC.
const REPLIES: [(&str, &str); 5] = [
    (
        "kraken",
        r#"{"error":[],"result":{"XXBTZEUR":[["45219.00000","0.00020000",1798564502.1044972,"b","l","",112078702]],"last":"1798564502104497286"}}"#,
    ),
    (
        "bitvavo",
        r#"[{"id":"00000000-0000-0431-0000-000003c65643","timestamp":1798564528728,"amount":"0.00110358","price":"45189","side":"buy"}]"#,
    ),
    (
        "binance",
        r#"[{"id":180017506,"price":"45184.39000000","qty":"0.00241000","quoteQty":"108.89437990","time":1798564527826,"isBuyerMaker":false,"isBestMatch":true}]"#,
    ),
    (
        "bitstamp",
        r#"[{"amount": "0.01039939", "date": "1798564501", "price": "45208.67", "tid": "718458442", "type": "0"}, {"amount": "0.01762269", "date": "1798564493", "price": "45208.67", "tid": "718458368", "type": "0"}]"#,
    ),
    (
        "okx",
        r#"{"code":"0","data":[{"instId":"BTC-EUR","tradeId":"17003542","px":"45224.1","sz":"0.00048875","side":"buy","ts":"1798564483955","source":"0"}],"msg":""}"#,
    ),
];

fn layout(name: &str) -> &'static Layout {
    LAYOUTS.iter().find(|layout| layout.name == name).unwrap()
}

fn read(name: &str, reply: &str) -> Result<Trade, &'static str> {
    let now = DateTime::from_timestamp(1_798_564_530, 0).unwrap();
    layout(name).newest(&http::exact(reply.as_bytes()).unwrap(), now)
}

/// LDG-4/59: the exact price, in satoshis for one cent, and the trade's own time.
#[test]
fn ldg59_each_venue_gives_its_last_trade_with_that_trades_time() {
    let expected = [
        (1_000_000, 45_219, "2026-12-29T17:15:02.104497200Z"),
        (1_000_000, 45_189, "2026-12-29T17:15:28.728Z"),
        (100_000_000, 4_518_439, "2026-12-29T17:15:27.826Z"),
        (100_000_000, 4_520_867, "2026-12-29T17:15:01Z"),
        (10_000_000, 452_241, "2026-12-29T17:14:43.955Z"),
    ];
    for ((name, reply), (num, den, at)) in REPLIES.into_iter().zip(expected) {
        let trade = read(name, reply).unwrap();
        assert_eq!(trade.price.satoshis(2), Some(Price { num, den }), "{name}");
        assert_eq!(Some(trade.at), at.parse().ok(), "{name}");
        // LDG-61: over a verified connection to the venue's own host.
        let endpoint = Endpoint::parse(layout(name).origin).unwrap();
        assert!(
            endpoint.is_https() && endpoint.authority().contains(name),
            "{name}"
        );
    }
    // D-206: the pair that converts, as it was read once on 2026-12-30.
    let reply = r#"{"error":[],"result":{"ZEURZUSD":[["1.06264","100.00000000",1798564502.1044972,"b","l","",7]],"last":"1"}}"#;
    let now = DateTime::from_timestamp(1_798_564_530, 0).unwrap();
    let trade = USD_PER_EUR.newest(&http::exact(reply.as_bytes()).unwrap(), now);
    assert_eq!(trade.unwrap().price.to_string(), "1.06264");
    assert!(read("kraken", reply).is_err());
}

#[test]
fn ldg59_what_is_no_dated_price_of_the_pair_is_no_quote() {
    let [(_, kraken), (_, bitvavo), _, (_, bitstamp), (_, okx)] = REPLIES;
    for (name, reply, from, to, why) in [
        ("kraken", kraken, "XXBTZEUR", "XETHZEUR", "unexpected_reply"),
        ("okx", okx, "BTC-EUR", "BTC-USDT", "wrong_pair"),
        (
            "kraken",
            kraken,
            "1798564502.1044972",
            "null",
            "no_trade_time",
        ),
        (
            "kraken",
            kraken,
            "1798564502.1044972",
            "1.7985645e9",
            "no_trade_time",
        ),
        (
            "bitvavo",
            bitvavo,
            "\"timestamp\"",
            "\"received\"",
            "no_trade_time",
        ),
        (
            "bitvavo",
            bitvavo,
            "1798564528728",
            "1798564532001",
            "trade_in_the_future",
        ),
        ("bitstamp", bitstamp, "1798564501", "-1", "no_trade_time"),
        (
            "bitvavo",
            bitvavo,
            "\"price\"",
            "\"cost\"",
            "no_usable_price",
        ),
        ("bitvavo", bitvavo, "\"45189\"", "45189", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "0", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "0.00000", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "-45189", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "+45189", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "4.5189e4", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "45189.", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "45,189", "no_usable_price"),
        ("bitvavo", bitvavo, "45189", "45189000", "no_usable_price"),
        (
            "bitvavo",
            bitvavo,
            "45189",
            "45189.000001",
            "no_usable_price",
        ),
        ("bitvavo", bitvavo, "45189", "NaN", "no_usable_price"),
    ] {
        assert!(reply.contains(from), "{name} {from}");
        let changed = reply.replacen(from, to, 1);
        assert_eq!(read(name, &changed).err(), Some(why), "{changed}");
    }
    assert_eq!(read("binance", "[]").err(), Some("no_trade"));
}

/// `pvr-03pb`: every price that is accepted leaves the runway arithmetic of an offer in its range, at the
/// highest margin and haircut that can be stated. An hourly price has at most eight digits after the point
/// and is at most 100 (D-151).
#[test]
fn ldg33_the_longest_accepted_prices_keep_a_runway() {
    for text in ["9999999.99999", "0.00001", "45184.39", "1"] {
        let price = Decimal::read(text).unwrap().satoshis(2).unwrap();
        for (recurring, period) in [
            ("0.01", 2_678_400),
            ("9999.99", 2_678_400),
            ("0.00000001", 3600),
            ("0.00912347", 3600),
            ("99.99999999", 3600),
        ] {
            let offer =
                json!({"currency":"EUR","recurring_price":recurring,"period_seconds":period});
            let descriptor = json!({"margin_bps":9_999,"meter_seconds":60,"call_seconds":60,
                "visibility_seconds":60,"resolution_seconds":60,"read_seconds":60,"hold_seconds":60,
                "margin_seconds":60});
            let rate = json!({"currency":"EUR","minor_scale":2,"haircut_bps":9_999,
                "rate_num":price.num,"rate_den":price.den});
            crate::pricing::runway_price(&offer, &descriptor, &rate)
                .unwrap_or_else(|error| panic!("{text} {recurring}: {error:#}"));
        }
    }
}

struct Server {
    listener: TcpListener,
    acceptor: tokio_rustls::TlsAcceptor,
    roots: rustls::RootCertStore,
}

impl Server {
    async fn start() -> Self {
        const PEM: &[u8] = include_bytes!("../../tests/lnvps/fixtures/loopback-tls.pem");
        let mut certificates = CertificateDer::pem_slice_iter(PEM);
        let own = certificates.next().unwrap().unwrap();
        let mut roots = rustls::RootCertStore::empty();
        roots.add(certificates.next().unwrap().unwrap()).unwrap();
        let config = rustls::ServerConfig::builder_with_provider(http::tls_provider())
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(vec![own], PrivateKeyDer::from_pem_slice(PEM).unwrap())
            .unwrap();
        Self {
            listener: TcpListener::bind("127.0.0.1:0").await.unwrap(),
            acceptor: tokio_rustls::TlsAcceptor::from(Arc::new(config)),
            roots,
        }
    }
    fn venue(&self, name: &str) -> Venue {
        let origin = format!("https://{}", self.listener.local_addr().unwrap());
        let mut venue = Venue::at(layout(name), &origin).unwrap();
        venue.endpoint.set_test_roots(self.roots.clone());
        venue
    }
    /// Answers one request and returns it.
    async fn answer(&self, reply: &str) -> String {
        let (stream, _) = self.listener.accept().await.unwrap();
        let mut stream = self.acceptor.accept(stream).await.unwrap();
        let mut head = Vec::new();
        while !head.ends_with(b"\r\n\r\n") {
            head.push(stream.read_u8().await.unwrap());
        }
        // A client that has read enough may be gone before the end.
        let _ = stream.write_all(reply.as_bytes()).await;
        let _ = stream.shutdown().await;
        String::from_utf8(head).unwrap()
    }
}

fn ok(body: &str) -> String {
    format!(
        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    )
}

#[tokio::test]
async fn ldg61_a_read_is_verified_anonymous_bounded_and_follows_no_redirect() {
    let server = Server::start().await;
    let now = Utc::now().timestamp_millis();
    let body = REPLIES[1].1.replace("1798564528728", &now.to_string());
    let venue = server.venue("bitvavo");
    let (quote, head) = tokio::join!(venue.last_trade(), async {
        server.answer(&ok(&body)).await
    });
    assert_eq!(quote.unwrap().price.to_string(), "45189.00000");
    assert!(head.starts_with("GET /v2/BTC-EUR/trades?limit=1 HTTP/1.1\r\n"));
    let named: Vec<_> = head
        .lines()
        .filter_map(|line| line.split(':').next())
        .collect();
    assert_eq!(named[1..5], ["Host", "User-Agent", "Accept", "Connection"]);
    assert!(head.contains("User-Agent: http-client\r\n") && !head.contains("provisiond"));

    let elsewhere =
        "HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1/\r\nContent-Length: 0\r\n\r\n";
    let cut = "HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n[]";
    let large = ok(&format!("[{}]", " ".repeat(65_536)));
    for (reply, why) in [
        (elsewhere, "status_302"),
        (cut, "unreadable_reply"),
        (&large, "unreadable_reply"),
        (&ok("<html>"), "not_json"),
    ] {
        let (quote, _) = tokio::join!(venue.last_trade(), server.answer(reply));
        assert_eq!(quote.unwrap_err(), why);
    }
    // Nobody followed the redirect.
    let next = timeout(Duration::from_millis(50), server.listener.accept());
    assert!(next.await.is_err());

    // A server that the system's authorities do not vouch for.
    let origin = format!("https://{}", server.listener.local_addr().unwrap());
    let stranger = Venue::at(layout("bitvavo"), &origin).unwrap();
    let (quote, refused) = tokio::join!(stranger.last_trade(), async {
        let (stream, _) = server.listener.accept().await.unwrap();
        server.acceptor.accept(stream).await.is_err()
    });
    assert!(refused);
    assert_eq!(quote.unwrap_err(), "unreachable");

    // One that accepts and says nothing holds a pass no longer than its own bound.
    let bound = Duration::from_millis(100);
    let silent = http::read_public(&venue.endpoint, "/", bound).await;
    assert_eq!(silent.err().unwrap().kind(), std::io::ErrorKind::TimedOut);
}

#[tokio::test]
async fn ldg59_a_venue_that_limits_requests_is_left_alone() {
    let server = Server::start().await;
    let limited = "HTTP/1.1 429 Too Many Requests\r\nretry-after: 120\r\nContent-Length: 0\r\n\r\n";
    let empty = ok("[]");
    let kraken = ok(r#"{"error":["EGeneral:Too many requests"]}"#);
    for (name, reply, why, least) in [
        ("binance", limited, "status_429", 119),
        ("kraken", kraken.as_str(), "refused", 59),
    ] {
        let venue = server.venue(name);
        let (quote, _) = tokio::join!(venue.last_trade(), server.answer(reply));
        assert_eq!(quote.unwrap_err(), why);
        let until = venue.resting.lock().unwrap().unwrap();
        let left = until - Instant::now();
        assert!((least..=least + 1).contains(&left.as_secs()), "{left:?}");
        // No connection is made meanwhile.
        assert_eq!(venue.last_trade().await.unwrap_err(), "resting");
        *venue.resting.lock().unwrap() = Some(Instant::now());
        let (quote, _) = tokio::join!(venue.last_trade(), server.answer(&empty));
        assert_ne!(quote.unwrap_err(), "resting");
    }
    let date = (Utc::now() + TimeDelta::seconds(300)).to_rfc2822();
    assert!((298..=300).contains(&seconds_asked(&date)));
}
