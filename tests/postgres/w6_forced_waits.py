"""pvr-8y4k, pvr-lr4r, pvr-jp4o: each scenario again, with the condition its wait used to miss
forced by test setup alone; the engine and the simulators are unchanged. Each fails at its
site on the earlier fixed wait or pass count and passes once the wait follows the engine."""
from w6_continuation import dedicated_account,restore_accounts


def retire(w,account,saved):
    """Leave the dedicated account unreachable for every later case. Its widened sample is
    append-only (STO-53), and a later case may set every account's `assignable` flag or
    status (for example w6_r5). Tenant assignment, pending reads, OPS-33 and account passes
    all join the account's provider_account_status row (src/api/funding.rs:90,
    src/engine/reconciliation.rs:265,288,298), and only its own INSERT trigger creates one
    (migrations/0002-local-service.sql:11-13), so removing that row ends its use for the phase."""
    restore_accounts(w,saved)
    w.h.sql(f"DELETE FROM provisiond.provider_account_status WHERE provider_account='{account}'")
    w.h.event('w6_forced_account_retired',account=account,basis='status row removed; no later flag or status update reaches it')


def skipped_passes(w):
    """pvr-lr4r: after op's first, incomplete search, a recorded sample widens its account's
    window, so PRV-36 skips op in passes whose account pass still completes. The sample is
    append-only (STO-53), so the case runs on its own account, retired afterwards."""
    from w6 import channels
    saved=dedicated_account(w,'sim-skipped-passes')
    try:channels(w,force='skipped')
    finally:retire(w,'sim-skipped-passes',saved)


def aged_wait_end(w):
    """pvr-jp4o: the setup since lost() set op's wait end outlasts OPS-33's negative window.
    The forcing changes only op's own wait end, but op's resolution records an ordinary
    dispatch-to-observation sample spanning this longer run (16.1 s on a shared account in a
    full W6 run), so the case also runs on its own account, retired afterwards."""
    from w6 import channels
    saved=dedicated_account(w,'sim-aged-wait-end')
    try:channels(w,force='aged')
    finally:retire(w,'sim-aged-wait-end',saved)


def wide_window(w):
    """pvr-8y4k: the account's effective window exceeds the earlier fixed 20 s wait for the
    suspended tenant's delete to become failed; on its own account, retired afterwards, as
    the sample stays."""
    from w6_edges import episode_order
    saved=dedicated_account(w,'sim-wide-window')
    try:episode_order(w,widen=True,suffix='-wide-window')
    finally:retire(w,'sim-wide-window',saved)


CHANNELS_FORCED={'w6_channels_skipped_passes':skipped_passes,'w6_channels_aged_wait_end':aged_wait_end}
EPISODE_FORCED={'w6_episode_order_wide_window':wide_window}
