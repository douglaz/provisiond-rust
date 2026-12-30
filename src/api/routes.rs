//! API-48, WIR-34, CNF-149, CNF-151: the one routing table. Both listeners reach a handler only
//! through a row here, so an endpoint cannot exist without one. The tests below compare the rows
//! with the pinned surface table and the pinned list of synchronous endpoints.

/// What a row does. A route without one is not built.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Act {
    Token,
    Enrol,
    Enrolment,
    Revoke,
    Deposit,
    DepositRead,
    Providers,
    Offers,
    Balance,
    Machines,
    Machine,
    Create,
    Delete,
    Extend,
    Operations,
    Operation,
    Resolve,
    Episodes,
    Episode,
    Keep,
    Retry,
    RecordStatus,
    RecordBilling,
    Billing,
    InvitationList,
    InvitationCreate,
    InvitationWithdraw,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Listener {
    Customer,
    /// WIR-34: hidden from a customer.
    Operator,
    /// The same path on each listener, with that listener's authority.
    Both,
}
use Listener::{Both, Customer, Operator};

/// API-1, API-48: how the row answers once it succeeds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Answer {
    /// `200` with the result.
    Now,
    /// `202` with an operation.
    Later,
}
use Answer::{Later, Now};

pub(super) struct Route {
    pub method: &'static str,
    pub path: &'static str,
    pub listener: Listener,
    pub answer: Answer,
    pub act: Option<Act>,
}

const fn row(
    method: &'static str,
    path: &'static str,
    listener: Listener,
    answer: Answer,
    act: Option<Act>,
) -> Route {
    Route {
        method,
        path,
        listener,
        answer,
        act,
    }
}

#[rustfmt::skip]
pub(super) const ROUTES: [Route; 44] = [
    row("GET", "/v1/providers", Both, Now, Some(Act::Providers)),
    row("GET", "/v1/providers/{account}/offers", Customer, Now, Some(Act::Offers)),
    row("GET", "/v1/machines", Customer, Now, Some(Act::Machines)),
    row("POST", "/v1/machines", Customer, Later, Some(Act::Create)),
    row("GET", "/v1/machines/{id}", Customer, Now, Some(Act::Machine)),
    row("POST", "/v1/machines/{id}/actions/refresh", Customer, Later, None),
    row("POST", "/v1/machines/{id}/actions/power", Customer, Later, None),
    row("POST", "/v1/machines/{id}/actions/rescue-inventory", Customer, Later, None),
    row("POST", "/v1/machines/{id}/actions/install", Customer, Later, None),
    row("POST", "/v1/machines/{id}/actions/reverse-dns", Customer, Later, None),
    row("POST", "/v1/machines/{id}/actions/delete", Customer, Later, Some(Act::Delete)),
    row("GET", "/v1/operations", Both, Now, Some(Act::Operations)),
    row("GET", "/v1/operations/{id}", Both, Now, Some(Act::Operation)),
    row("GET", "/v1/episodes", Operator, Now, Some(Act::Episodes)),
    row("GET", "/v1/episodes/{id}", Operator, Now, Some(Act::Episode)),
    row("POST", "/v1/episodes/{id}/actions/retry", Operator, Now, Some(Act::Retry)),
    row("POST", "/v1/episodes/{id}/actions/keep", Operator, Now, Some(Act::Keep)),
    row("POST", "/v1/enrol/token", Customer, Now, Some(Act::Token)),
    row("POST", "/v1/enrol", Customer, Now, Some(Act::Enrol)),
    row("GET", "/v1/enrol/{handle}", Customer, Now, Some(Act::Enrolment)),
    row("POST", "/v1/deposits", Customer, Now, Some(Act::Deposit)),
    row("GET", "/v1/deposits/{id}", Customer, Now, Some(Act::DepositRead)),
    row("GET", "/v1/balance", Customer, Now, Some(Act::Balance)),
    row("POST", "/v1/recovery/revoke", Customer, Now, Some(Act::Revoke)),
    row("POST", "/v1/deposits/{id}/actions/attribute", Operator, Now, None),
    row("POST", "/v1/operations/{id}/actions/resolve", Operator, Now, Some(Act::Resolve)),
    row("POST", "/v1/tenants/{tenant_id}/actions/suspend", Operator, Later, None),
    row("POST", "/v1/tenants/{tenant_id}/actions/resume", Operator, Now, None),
    row("POST", "/v1/machines/{id}/actions/extend-runway", Customer, Now, Some(Act::Extend)),
    row("GET", "/v1/abuse-cases", Customer, Now, None),
    row("GET", "/v1/abuse-cases/{id}", Customer, Now, None),
    row("POST", "/v1/abuse-cases/{id}/statements", Customer, Now, None),
    row("POST", "/v1/abuse-cases", Operator, Now, None),
    row("POST", "/v1/abuse-cases/{id}/actions/close", Operator, Now, None),
    row("POST", "/v1/abuse-cases/{id}/actions/record-transmission", Operator, Now, None),
    row("GET", "/v1/address-resolution", Operator, Now, None),
    row("POST", "/v1/machines/{id}/actions/record-network-restriction", Operator, Now, None),
    row("POST", "/v1/abuse-cases/{id}/actions/revise-deadline", Operator, Now, None),
    row("POST", "/v1/tenants/{tenant_id}/actions/assign-provider-account", Operator, Now, None),
    row("POST", "/v1/provider-accounts/{account}/actions/record-status", Operator, Now, Some(Act::RecordStatus)),
    row("POST", "/v1/provider-accounts/{account}/actions/record-billing", Operator, Now, Some(Act::RecordBilling)),
    row("GET", "/v1/provider-accounts/{account}/billing", Operator, Now, Some(Act::Billing)),
    // WIR-52: the release answers `200` on a row whose cleanup is manual (API-48 item 19).
    row("GET", "/v1/machines/{id}/attachments", Operator, Now, None),
    row("POST", "/v1/machines/{id}/attachments/{attachment_id}/actions/release", Operator, Later, None),
];

// D-174: private operator extension to the pinned API-48 surface.
const INVITATIONS: [Route; 3] = [
    row(
        "GET",
        "/v1/invitations",
        Operator,
        Now,
        Some(Act::InvitationList),
    ),
    row(
        "POST",
        "/v1/invitations",
        Operator,
        Now,
        Some(Act::InvitationCreate),
    ),
    row(
        "POST",
        "/v1/invitations/{id}/actions/withdraw",
        Operator,
        Now,
        Some(Act::InvitationWithdraw),
    ),
];

impl Route {
    /// The variable segment of `path`, or `""` for a row that has none; `None` when it is another
    /// route's path.
    fn matches<'a>(&self, path: &'a str) -> Option<&'a str> {
        let (mut own, mut given) = (self.path.split('/'), path.split('/'));
        let mut id = None;
        loop {
            match (own.next(), given.next()) {
                (None, None) => return Some(id.unwrap_or("")),
                (Some(own), Some(given)) if own.starts_with('{') => {
                    id.get_or_insert(given);
                }
                (Some(own), Some(given)) if own == given => {}
                _ => return None,
            }
        }
    }
    pub(super) fn status(&self) -> u16 {
        match self.answer {
            Now => 200,
            Later => 202,
        }
    }
}

/// The row of a request and the identity its path names.
pub(super) fn find<'a>(method: &str, path: &'a str) -> Option<(&'static Route, &'a str)> {
    ROUTES
        .iter()
        .chain(&INVITATIONS)
        .filter(|route| route.method == method)
        .find_map(|route| Some((route, route.matches(path)?)))
}

/// WIR-34: whether a customer must be told that this route does not exist. The two namespaces hold no
/// customer route at all. A preflight must not reveal a hidden route either.
pub(super) fn hidden(method: &str, path: &str) -> bool {
    if method == "OPTIONS" {
        return hidden("GET", path) || hidden("POST", path);
    }
    path == "/v1/provider-accounts"
        || path.starts_with("/v1/provider-accounts/")
        || path.starts_with("/v1/tenants/")
        || path == "/v1/invitations"
        || path.starts_with("/v1/invitations/")
        || find(method, path).is_some_and(|(route, _)| route.listener == Operator)
}

/// What `listener` serves for this request, and the identity its path names.
pub(super) fn act<'a>(
    method: &str,
    path: &'a str,
    listener: Listener,
) -> Option<(Act, &'a str, &'static Route)> {
    let (route, id) = find(method, path)?;
    let served = route.listener == listener || route.listener == Both;
    route.act.filter(|_| served).map(|act| (act, id, route))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{api, wire};
    use serde_json::{Value, json};
    use std::collections::BTreeSet;

    fn document(text: &str) -> Value {
        serde_json::from_str(text).expect("JSON")
    }
    /// The closed lists of the pinned text, as `tools/pinned_surface.py` extracts them.
    fn pinned() -> Value {
        document(include_str!("../../tools/pinned_surface.json"))
    }
    fn texts(value: &Value) -> Vec<&str> {
        let list = value.as_array().expect("list");
        list.iter().map(|v| v.as_str().expect("text")).collect()
    }
    fn pairs<'a>(rows: impl Iterator<Item = &'a Route>) -> BTreeSet<(&'a str, &'a str)> {
        rows.map(|route| (route.method, route.path)).collect()
    }
    const RELEASE: &str = "/v1/machines/{id}/attachments/{attachment_id}/actions/release";

    /// The extract is of the pinned files: a moved pin fails here until it is taken again.
    #[test]
    fn the_extract_is_of_the_pinned_specification() {
        let lock = document(include_str!("../../spec-lock.json"));
        for (name, digest) in pinned()["sources"].as_object().expect("sources") {
            let files = lock["files"].as_array().expect("files");
            let file = files.iter().find(|file| file["path"] == *name);
            assert_eq!(file.expect("locked file")["sha256"], *digest, "{name}");
        }
    }

    /// CNF-149, both directions: the rows are the pinned surface table's, with the listener and the
    /// answer it states.
    #[test]
    fn the_routes_are_the_pinned_surface() {
        let pinned = pinned();
        let mut own = pairs(ROUTES.iter());
        assert_eq!(own.len(), ROUTES.len(), "one row for each method and path");
        for row in pinned["surface"].as_array().expect("surface") {
            let (method, path) = (row[0].as_str().unwrap(), row[1].as_str().unwrap());
            let route = ROUTES.iter().find(|r| (r.method, r.path) == (method, path));
            let route = route.unwrap_or_else(|| panic!("no route {method} {path}"));
            assert_eq!(row[2], json!(route.answer == Now), "{method} {path}");
            assert_eq!(row[3], json!(route.listener == Operator), "{method} {path}");
            own.remove(&(method, path));
        }
        assert!(own.is_empty(), "not in the pinned table: {own:?}");
    }

    /// CNF-149, the same diff over the requirement bodies: each route has one that names it, and each
    /// route that one names is here.
    #[test]
    fn the_requirements_name_each_route() {
        let shape = |path: &str| {
            let part = |part| match str::starts_with(part, '{') {
                true => "{}",
                false => part,
            };
            path.split('/').map(part).collect::<Vec<_>>().join("/")
        };
        let own: BTreeSet<_> = ROUTES.iter().map(|r| (r.method, shape(r.path))).collect();
        let pinned = pinned();
        let named = pinned["mandated"].as_array().expect("mandated").iter();
        let (bare, routes): (Vec<_>, Vec<_>) = named
            .map(|route| (route[0].as_str().unwrap(), route[1].as_str().unwrap()))
            .partition(|(method, _)| method.is_empty());
        let routes: BTreeSet<_> = routes.into_iter().map(|(m, p)| (m, p.to_owned())).collect();
        assert_eq!(own, routes);
        let paths: BTreeSet<_> = own.iter().map(|(_, path)| path.as_str()).collect();
        let others = bare.iter().filter(|(_, path)| !paths.contains(path));
        // API-2 names it as the beginning of a path.
        assert_eq!(others.collect::<Vec<_>>(), [&("", "/v1/tenants/{}")]);
    }

    /// CNF-151, API-48: a changing route answers at once exactly where the pinned list says so.
    #[test]
    fn the_synchronous_routes_are_the_pinned_list() {
        let pinned = pinned();
        let mut listed: BTreeSet<_> = pinned["synchronous"]
            .as_array()
            .expect("list")
            .iter()
            .map(|item| (item[0].as_str().unwrap(), item[1].as_str().unwrap()))
            .collect();
        // Item 19 is synchronous on a row whose cleanup is manual, and an operation otherwise.
        assert!(listed.remove(&("POST", RELEASE)));
        let own = pairs(
            ROUTES
                .iter()
                .filter(|r| r.answer == Now && r.method != "GET"),
        );
        assert_eq!(own, listed);
        assert!(ROUTES.iter().all(|r| r.method != "GET" || r.answer == Now));
    }

    /// The routes this build does not serve, by name. A route leaves this list when it is built.
    #[test]
    fn the_routes_not_built_are_named() {
        let missing: Vec<_> = ROUTES
            .iter()
            .filter(|route| route.act.is_none())
            .map(|route| route.path.trim_start_matches("/v1/"))
            .collect();
        assert_eq!(
            missing,
            [
                "machines/{id}/actions/refresh",
                "machines/{id}/actions/power",
                "machines/{id}/actions/rescue-inventory",
                "machines/{id}/actions/install",
                "machines/{id}/actions/reverse-dns",
                "deposits/{id}/actions/attribute",
                "tenants/{tenant_id}/actions/suspend",
                "tenants/{tenant_id}/actions/resume",
                "abuse-cases",
                "abuse-cases/{id}",
                "abuse-cases/{id}/statements",
                "abuse-cases",
                "abuse-cases/{id}/actions/close",
                "abuse-cases/{id}/actions/record-transmission",
                "address-resolution",
                "machines/{id}/actions/record-network-restriction",
                "abuse-cases/{id}/actions/revise-deadline",
                "tenants/{tenant_id}/actions/assign-provider-account",
                "machines/{id}/attachments",
                "machines/{id}/attachments/{attachment_id}/actions/release",
            ]
        );
    }

    /// CNF-176, WIR-37: every example of the pinned wire contract goes through the parser of the
    /// requests, and each body of a write with a validator of its own through that too.
    #[test]
    fn the_pinned_examples_are_valid_input() {
        // The two fields that tell a write's body, and its validator.
        type Write = ([&'static str; 2], fn(&Value) -> Result<(), wire::Error>);
        let writes: [Write; 4] = [
            (["acknowledge_purchase", "offer"], |v| {
                wire::validate_create_fields(v, Some(3600))
            }),
            (
                ["additional_seconds", "max_commitment_sats"],
                api::extension::validate,
            ),
            (["voids_row_id", "operator_ref"], api::billing::validate),
            (["observed_at", "operator_ref"], api::accounts::validate),
        ];
        let pinned = pinned();
        let examples = texts(&pinned["examples"]);
        let mut validated = [0; 4];
        for example in &examples {
            let body =
                wire::parse(example.as_bytes()).unwrap_or_else(|e| panic!("{e:?} {example}"));
            assert_eq!(body, document(example));
            assert!(!example.contains("..."), "{example}");
            for ((fields, validate), count) in writes.iter().zip(&mut validated) {
                if fields.iter().all(|field| body.get(field).is_some()) {
                    validate(&body).unwrap_or_else(|e| panic!("{e:?} {example}"));
                    *count += 1;
                }
            }
        }
        assert_eq!((examples.len(), validated), (59, [1, 1, 2, 1]));
    }

    #[test]
    fn a_request_reaches_its_own_listeners_row_only() {
        let act = |method, path, listener| super::act(method, path, listener).map(|a| (a.0, a.1));
        let create = Some((Act::Create, ""));
        assert_eq!(act("POST", "/v1/machines", Customer), create);
        assert_eq!(act("POST", "/v1/machines", Operator), None);
        assert_eq!(act("PUT", "/v1/machines", Customer), None);
        assert_eq!(act("POST", "/v1/machines/", Customer), None);
        let read = Some((Act::Operation, "o"));
        assert_eq!(act("GET", "/v1/operations/o", Customer), read);
        assert_eq!(act("GET", "/v1/operations/o", Operator), read);
        let resolve = "/v1/operations/o/actions/resolve";
        assert_eq!(act("POST", resolve, Operator), Some((Act::Resolve, "o")));
        assert_eq!(act("POST", resolve, Customer), None);
        assert!(hidden("POST", resolve) && hidden("OPTIONS", resolve) && !hidden("GET", resolve));
        assert!(!hidden("GET", "/v1/abuse-cases") && hidden("POST", "/v1/abuse-cases"));
        assert!(hidden("GET", "/v1/tenants/t") && hidden("PUT", "/v1/provider-accounts"));
    }

    /// CNF-149's closed sets, and CNF-248's union: this build's values against the pinned ones.
    #[test]
    fn the_closed_sets_are_the_pinned_ones() {
        let pinned = pinned();
        let own: Vec<_> = wire::Reason::ALL.iter().map(|(_, word)| *word).collect();
        assert_eq!(own, texts(&pinned["conflict_reasons"]));
        assert!(wire::Reason::ALL.iter().all(|(r, word)| r.word() == *word));
        let enums = &pinned["enums"];
        assert_eq!(api::STATUSES[..], texts(&enums["status"]));
        assert_eq!(api::REQUESTERS[..], texts(&enums["requested_by"]));
        assert_eq!(api::SYSTEM_REASONS[..], texts(&enums["system_reason"]));
        // WIR-35: each kind that this build can leave unresolved takes its own set.
        for (stored, wire) in [("create", "create_machine"), ("delete", "delete_machine")] {
            assert!(texts(&enums["kind"]).contains(&wire));
            let sets = pinned["resolutions"].as_array().expect("sets");
            let set = sets.iter().find(|set| texts(&set[0]).contains(&wire));
            assert_eq!(
                api::operator::resolutions(stored),
                texts(&set.expect("set")[1])
            );
        }
        // WIR-35, OPS-11: the two sets reach every kind but the two that are never left unresolved.
        let sets = pinned["resolutions"].as_array().expect("sets");
        let resolved: Vec<_> = sets.iter().flat_map(|set| texts(&set[0])).collect();
        let mut kinds = texts(&enums["kind"]);
        assert!(resolved.iter().all(|kind| kinds.contains(kind)));
        kinds.retain(|kind| !resolved.contains(kind));
        assert_eq!(kinds, ["refresh", "suspend_tenant"]);
        for name in ["requested_by", "system_reason"] {
            let emitted = texts(&pinned["emitted"][name]);
            assert!(!emitted.is_empty());
            assert!(
                emitted
                    .iter()
                    .all(|word| texts(&enums[name]).contains(word))
            );
        }
        // DOM-13 against WIR-20. No install is built, so the two pinned lists are compared.
        assert_eq!(pinned["install_pairs"], pinned["install_variants"]);
    }
}
