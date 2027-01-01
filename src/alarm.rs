//! OVR-18/19: the alarm lines every component writes to stderr, and the ones that are open (D-193).
use chrono::{DateTime, Utc};
use std::{collections::BTreeMap, sync::Mutex};

/// D-193: the conditions this process alarmed that are not over, by kind and subject. Conditions that
/// the store records (`alarm_episodes`, account status, quarantines) are read there instead.
static OPEN: Mutex<BTreeMap<(&'static str, String), DateTime<Utc>>> = Mutex::new(BTreeMap::new());

pub fn open(kind: &'static str, subject: &str) -> bool {
    let mut open = OPEN.lock().expect("open alarms");
    if let std::collections::btree_map::Entry::Vacant(entry) =
        open.entry((kind, subject.to_owned()))
    {
        entry.insert(Utc::now());
        return true;
    }
    false
}

pub fn over(kind: &'static str, subject: &str) {
    let mut open = OPEN.lock().expect("open alarms");
    open.remove(&(kind, subject.to_owned()));
}

/// Each kind once, with how many are open and since when the oldest is. No subject leaves here.
pub fn open_kinds() -> serde_json::Value {
    let mut kinds: BTreeMap<&str, Vec<DateTime<Utc>>> = BTreeMap::new();
    for ((kind, _), since) in OPEN.lock().expect("open alarms").iter() {
        kinds.entry(kind).or_default().push(*since);
    }
    let kinds = kinds.into_iter().map(|(kind, since)| {
        serde_json::json!({"kind":kind,"count":since.len(),"oldest":since.iter().min()})
    });
    kinds.collect()
}

/// OVR-18/19, STO-55: stderr is retained by the supervisor journal. Runtime
/// checkout failure streaks alarm at 2000 ms; fatal component exits alarm at once.
pub fn alarm(component: &str, message: &str, threshold_ms: u64) {
    eprintln!(
        "{}",
        serde_json::json!({"event":"alarm","component":component,
        "message":message,"threshold_ms":threshold_ms,"operator_action_required":true})
    );
}

/// The same alarm line for a reconciliation condition, with one event name per condition, the
/// episode's stable id and the identifiers the runbook's first action needs. A line repeated
/// after a restart carries the same `episode_id`. `docs/runbook.md` lists the names.
pub fn named_alarm(
    component: &str,
    name: &str,
    episode: &str,
    message: &str,
    details: &serde_json::Value,
) {
    eprintln!(
        "{}",
        serde_json::json!({"event":"alarm","component":component,"name":name,
        "episode_id":episode,"message":message,"threshold_ms":0,
        "operator_action_required":true,"details":details})
    );
}

pub fn alarm_meter_quarantines(component: &str, quarantines: Vec<(String, String)>) {
    for (machine, reason) in quarantines {
        alarm(
            component,
            &format!("LDG-72 meter quarantine for machine {machine}: {reason}"),
            0,
        );
    }
}
