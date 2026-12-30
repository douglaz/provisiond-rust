use super::*;

/// LDG-4/D-151: a price is never understated, and keeps every digit that it has.
#[test]
fn prices_are_exact_or_rounded_up() {
    for (text, expected) in [
        ("0.0100000000000000", "0.01"),
        ("6.2300", "6.23"),
        ("0.00080000000000001", "0.00080001"),
        ("12", "12"),
    ] {
        assert_eq!(amount(units(text).unwrap()), expected);
    }
    for text in ["", ".5", "-1", "1e3", "1.2.3", "99999999999999999999"] {
        assert_eq!(units(text), None, "{text}");
    }
}

/// D-151: an ordinary build gives the token to the provider alone, whatever the account states.
#[test]
fn the_token_goes_to_one_host() {
    let stated = |origin: Value| json!({"base_url":origin});
    assert_eq!(origin(&stated(Value::Null), false).unwrap(), ORIGIN);
    for other in ["https://other.example", "http://127.0.0.1:1", ORIGIN] {
        assert!(origin(&stated(json!(other)), false).is_err(), "{other}");
    }
    assert!(origin(&stated(json!("http://127.0.0.1:1")), true).is_ok());
    assert!(origin(&stated(json!(ORIGIN)), true).is_err());
}

#[test]
fn server_names_are_valid_and_carry_the_operation() {
    let operation = "0a1b2c3d-0000-4000-8000-000000000000";
    assert_eq!(
        server_name("web.example.org", operation),
        "web-0a1b2c3d.example.org"
    );
    assert_eq!(server_name(&"a".repeat(63), operation).len(), 63);
    let long = [
        "a".repeat(63),
        "b".repeat(63),
        "c".repeat(63),
        "d".repeat(61),
    ]
    .join(".");
    assert!(server_name(&long, operation).len() <= 253);
}

/// D-151/152: anything but a type in stock with a price for the server and its address is sold out.
#[test]
fn only_a_priced_type_in_stock_is_offered() {
    let amount = |net: &str| json!({"net":net,"gross":"9"});
    let kind = json!({"name":"cpx22","prices":[{"location":"hel1","price_hourly":amount("0.0312"),
        "price_monthly":amount("19.49"),"included_traffic":11}],
        "locations":[{"name":"hel1","available":true,"deprecation":null}]});
    let pricing = json!({"currency":"USD","primary_ips":[{"type":"ipv4","prices":[
        {"location":"hel1","price_hourly":amount("0.0010")}]}]});
    let client: Client = Client {
        endpoint: http::Endpoint::parse("https://provider.example").unwrap(),
        token: Zeroizing::new("token".into()),
        marker: "project".into(),
        marked: Mutex::new(None),
        offers: serde_json::from_value(json!([{"id":"small","name":"Small","server_type":"cpx22",
            "location":"hel1","image":"ubuntu-26.04"}]))
        .unwrap(),
        currency: "USD".into(),
        gross: false,
        headroom_percent: 50,
        allow_orders: true,
        read_bound: Duration::from_secs(1),
        call_bound: Duration::from_secs(1),
        budget: Mutex::new(None),
        observer: Box::new(|_| ()),
        foreign: Box::new(|_| ()),
    };
    let terms = |kind: &Value, pricing: &Value| {
        let kind = serde_json::from_value(kind.clone()).unwrap();
        let pricing = serde_json::from_value(pricing.clone()).unwrap();
        client.terms(&client.offers[0], &[kind], &pricing)
    };
    let sold = terms(&kind, &pricing).unwrap();
    // 19.49 and 744 hours of the address; the headroom is rounded up.
    assert_eq!(sold["recurring_price"], "0.0322");
    assert_eq!(sold["month_limit"], "20.234");
    assert_eq!(
        sold["traffic_bound"],
        json!({"allowance_bytes":11,"headroom_bytes":6})
    );
    for (path, value) in [
        ("/name", json!("other")),
        ("/locations/0/available", json!(false)),
        ("/locations/0/name", json!("nbg1")),
        (
            "/locations/0/deprecation",
            json!({"announced":"2026-12-01T00:00:00Z"}),
        ),
        ("/prices/0/price_hourly/net", json!("0.0000")),
        ("/prices/0/price_hourly/net", json!("100")),
        ("/prices/0/included_traffic", json!(0)),
    ] {
        let mut changed = kind.clone();
        *changed.pointer_mut(path).unwrap() = value;
        assert_eq!(terms(&changed, &pricing), None, "{path}");
    }
    let mut unpriced = pricing.clone();
    unpriced["primary_ips"] = json!([]);
    assert_eq!(terms(&kind, &unpriced), None);
}

/// D-205: the client of `--check-provider` sends no change, whatever it is asked. The address answers nothing, so a
/// request that left would be a network error.
#[tokio::test]
async fn a_client_that_only_reads_sends_no_change() {
    let client = Client::<false> {
        endpoint: http::Endpoint::parse("http://127.0.0.1:1").unwrap(),
        token: Zeroizing::new("token".into()),
        marker: "project".into(),
        marked: Mutex::new(Some(true)),
        offers: Vec::new(),
        currency: "USD".into(),
        gross: false,
        headroom_percent: 50,
        allow_orders: true,
        read_bound: Duration::from_secs(1),
        call_bound: Duration::from_secs(1),
        budget: Mutex::new(None),
        observer: Box::new(|_| panic!("a request was sent")),
        foreign: Box::new(|_| ()),
    };
    for method in ["POST", "DELETE", "PUT", "get"] {
        let deadline = Instant::now() + Duration::from_secs(1);
        let refused = client
            .send(method, "/servers/1", None, deadline, None)
            .await;
        assert_eq!(refused.unwrap_err().0["message"], "this client only reads");
    }
}

#[test]
fn an_allowance_that_a_new_server_does_not_have_yet_is_not_a_smaller_one() {
    let read = |included: Value| {
        let server: Server = serde_json::from_value(json!({
            "id":1,"name":"first","status":"initializing","location":{"name":"nbg1"},
            "public_net":{"ipv4":null,"ipv6":null},"outgoing_traffic":0,"included_traffic":included
        }))
        .unwrap();
        server.resource(&json!("hetzner"))
    };
    assert_eq!(read(json!(0))["traffic_allowance_bytes"], Value::Null);
    assert_eq!(read(json!(0))["traffic_bytes"], 0);
    assert_eq!(read(json!(7))["traffic_allowance_bytes"], 7);
}
