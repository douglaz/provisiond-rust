"""pvr-8y4k, pvr-lr4r, pvr-jp4o: each scenario again, with the condition its wait used to miss
forced by test setup alone; the engine and the simulators are unchanged. Each fails at its
site on the earlier fixed wait or pass count and passes once the wait follows the engine."""
from w6_continuation import dedicated_account,restore_accounts


def skipped_passes(w):
    """pvr-lr4r: after op's first, incomplete search, a recorded sample widens its account's
    window, so PRV-36 skips op in passes whose account pass still completes. The sample is
    append-only (STO-53), so the case runs on its own account."""
    from w6 import channels
    saved=dedicated_account(w,'sim-skipped-passes')
    try:channels(w,force='skipped')
    finally:restore_accounts(w,saved)


def aged_wait_end(w):
    """pvr-jp4o: the setup since lost() set op's wait end outlasts OPS-33's negative window."""
    from w6 import channels
    channels(w,force='aged')


def wide_window(w):
    """pvr-8y4k: the account's effective window exceeds the earlier fixed 20 s wait for the
    suspended tenant's delete to become failed; on its own account, as the sample stays."""
    from w6_edges import episode_order
    saved=dedicated_account(w,'sim-wide-window')
    try:episode_order(w,widen=True,suffix='-wide-window')
    finally:restore_accounts(w,saved)


CHANNELS_FORCED={'w6_channels_skipped_passes':skipped_passes,'w6_channels_aged_wait_end':aged_wait_end}
EPISODE_FORCED={'w6_episode_order_wide_window':wide_window}
