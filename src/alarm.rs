//! OVR-18/19: the alarm lines every component writes to stderr.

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
