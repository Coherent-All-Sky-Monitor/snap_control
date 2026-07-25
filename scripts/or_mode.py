#!/usr/bin/env python3
"""
or_mode.py -- operator control of the CASM outrigger SNAP ("OR", 10.71.0.107).

Switches between "array-only" (OR 10GbE TX disabled) and "with-outrigger"
(OR telescope time slaved to the main array's time base, TX enabled) modes,
and provides an observation-start guard ("check"). Shared helpers here are
imported by or_watchdog.py, the cron drift monitor.

Usage: python3 or_mode.py {status|array-only|with-outrigger|check}
"""

import json
import logging
import os
import sys
import time
from datetime import datetime

# ----------------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------------
REF_IP = "192.168.120.52"   # main-array reference board (read-only access!)
OR_IP = "10.71.0.107"       # outrigger SNAP
FS_HZ = 250e6               # ADC sample rate (TT ticks per second)
SYNC_TOL_S = 0.050          # required |dTT| after a slave-sync
TRIP_S = 0.033          # audit: ratchet can fire at dTT in (67,134] ms; one ring block = 67 ms; trip at half that

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPTS_DIR)
STATE_FILE = os.path.join(SCRIPTS_DIR, "or_mode.state")
LOG_DIR = os.path.join(REPO_ROOT, "logs")
WATCHDOG_LOG = os.path.join(LOG_DIR, "or_watchdog.log")
DRIFT_CSV = os.path.join(LOG_DIR, "or_ttdrift.csv")

# Sync output pulse every 2^29 ADC clocks (~2.15 s) -- same mask the existing
# multi_snap_config sync path uses (and Sync.initialize()).
SYNC_OUT_MASK = 0xe0000000

# Silence casm_f / casperfpga chatty logging; this script talks via print().
logging.disable(logging.CRITICAL)


# ----------------------------------------------------------------------------
# Small utilities
# ----------------------------------------------------------------------------
def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(ip):
    """Connect to an already-programmed, already-configured SNAP board."""
    # Imported lazily so state-file helpers work on machines without casm_f.
    from casm_f import snap_fengine
    print("Connecting to SNAP %s ..." % ip)
    return snap_fengine.SnapFengine(ip, use_microblaze=True)


def read_state():
    """Return the mode state dict; defaults to array-only if missing/corrupt."""
    if not os.path.exists(STATE_FILE):
        return {"mode": "array-only"}
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception as e:
        print("WARNING: could not parse %s (%s); assuming array-only" %
              (STATE_FILE, e))
        return {"mode": "array-only"}


def write_state(mode, reason=None, **extra):
    state = {"mode": mode, "changed_at": now_iso()}
    if reason is not None:
        state["reason"] = reason
    state.update(extra)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_FILE)
    print("state -> %s" % json.dumps(state))


def tx_enabled(snap):
    """Read the OR 10GbE TX enable bit (bit 1 of the eth 'ctrl' register)."""
    return bool((snap.eth.read_uint('ctrl') >> 1) & 1)


def set_tx(snap, enable):
    """Set TX on/off and verify the ctrl bit read back; retry once.

    Returns True if the readback matches the requested state.
    """
    for attempt in (1, 2):
        if enable:
            print("Enabling OR 10GbE TX (attempt %d) ..." % attempt)
            snap.eth.enable_tx()
        else:
            print("Disabling OR 10GbE TX (attempt %d) ..." % attempt)
            snap.eth.disable_tx()
        time.sleep(0.1)
        if tx_enabled(snap) == bool(enable):
            print("  verified: TX %s" % ("ON" if enable else "OFF"))
            return True
        print("  readback mismatch, retrying ...")
    print("ERROR: could not verify OR TX %s" % ("ON" if enable else "OFF"))
    return False


# ----------------------------------------------------------------------------
# TT measurement and slave-sync
# ----------------------------------------------------------------------------
def measure_offset(ref, orr):
    """Measure dTT = (OR - array) in seconds. Positive = OR ahead.

    Reads get_tt_of_pps() (blocks up to ~1 s waiting for a PPS edge) on the
    reference board, then on the OR, taking time.time() right after each so
    the readout latencies roughly cancel; the integer number of wall seconds
    between the two reads is removed with round().
    """
    print("Measuring TT offset OR-vs-array (each read waits <~1 s for PPS) ...")
    tt_ref, _ = ref.sync.get_tt_of_pps(wait_for_sync=True)
    wall_ref = time.time()
    tt_or, _ = orr.sync.get_tt_of_pps(wait_for_sync=True)
    wall_or = time.time()
    offset_s = (tt_or - tt_ref) / FS_HZ - round(wall_or - wall_ref)
    print("  tt_REF=%d  tt_OR=%d  dTT=%+.6f s" % (tt_ref, tt_or, offset_s))
    return offset_s


def slave_sync(ref, orr):
    """Load the OR telescope time onto the ARRAY's time base.

    This mimics Sync.update_telescope_time() (arm a TT load for the next PPS
    edge, verify via count_pps that no edge passed while arming), with two
    differences: the load target is wall + array_offset instead of wall, and
    we do not assume the OR's synthetic PPS is aligned to wall-clock second
    boundaries (it is free-running in sync-loopback mode), so we time the
    next edge from the observed previous edge instead of round(wall)+1.
    Afterwards the internal TT (which drives packet timestamps) is re-aligned
    using the same discipline as multi_snap_config._run_sync().

    Raises RuntimeError if the load could not be armed before the next PPS.
    """
    # (1) The array's tt-vs-wall offset, measured on the reference board.
    #     Read-only: this never writes anything to a main-array board.
    tt_ref, _ = ref.sync.get_tt_of_pps(wait_for_sync=True)
    array_off = tt_ref / FS_HZ - time.time()
    print("  array tt-vs-wall offset: %+.6f s" % array_off)

    # (2) Make sure the OR sync-loopback config is as expected (idempotent).
    print("  configuring OR sync loopback / output rate ...")
    orr.sync.set_output_sync_rate(SYNC_OUT_MASK)
    orr.sync.enable_loopback()

    # (3) Wait for an OR synthetic-PPS edge, then arm a load for the next
    #     edge, exactly one OR-second later.
    tt_or, count_start = orr.sync.get_tt_of_pps(wait_for_sync=True)
    edge_wall = time.time()
    target_tt = int(round((edge_wall + 1.0 + array_off) * FS_HZ))
    print("  arming OR TT load: %d (next PPS ~%s)" %
          (target_tt, time.ctime(edge_wall + 1.0)))
    orr.sync.load_telescope_time(target_tt, software_load=False)
    spare = edge_wall + 1.0 - time.time()
    if spare < 0.2:
        print("  WARNING: TT load armed with only %.2f s to spare" % spare)
    count_stop = orr.sync.count_pps()
    if spare < 0 or count_stop != count_start:
        raise RuntimeError(
            "OR TT load armed too late (PPS count %d -> %d, spare %.2f s)"
            % (count_start, count_stop, spare))

    # (4) Wait for the PPS edge that performs the load.
    orr.sync.get_tt_of_pps(wait_for_sync=True)

    # (5) Re-align the internal TT (packet timestamps). Wait two sync periods
    #     so the firmware re-measures the sync period first, then re-arm the
    #     DSP sync -- same sequence as multi_snap_config._run_sync().
    print("  re-aligning OR internal TT and re-arming DSP sync ...")
    orr.sync.wait_for_sync()
    orr.sync.wait_for_sync()
    orr.sync.update_internal_time()
    orr.sync.arm_sync(wait_for_sync=True)
    orr.sync.wait_for_sync()
    print("  slave-sync load sequence complete")


def slave_sync_verified(ref, orr, tol_s=SYNC_TOL_S):
    """Slave-sync the OR and verify |dTT| <= tol_s, retrying once.

    Returns (ok, last_measured_offset_s); offset is None if every attempt
    failed before a post-sync measurement was possible.
    """
    offset_s = None
    for attempt in (1, 2):
        print("Slave-sync attempt %d ..." % attempt)
        try:
            slave_sync(ref, orr)
        except Exception as e:
            print("  slave-sync attempt %d failed: %s" % (attempt, e))
            continue
        offset_s = measure_offset(ref, orr)
        if abs(offset_s) <= tol_s:
            print("  sync verified: |dTT| = %.6f s <= %.3f s" %
                  (abs(offset_s), tol_s))
            return True, offset_s
        print("  post-sync |dTT| = %.6f s still > %.3f s" %
              (abs(offset_s), tol_s))
    return False, offset_s


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------
def cmd_status():
    state = read_state()
    print("mode: %s" % state.get("mode", "array-only"))
    for key in sorted(state):
        if key != "mode":
            print("  %s: %s" % (key, state[key]))
    try:
        orr = connect(OR_IP)
        print("OR tx_en: %d" % (1 if tx_enabled(orr) else 0))
    except Exception as e:
        print("OR tx_en: unreadable (%s)" % e)
        orr = None
    if orr is not None:
        try:
            ref = connect(REF_IP)
            measure_offset(ref, orr)
        except Exception as e:
            print("dTT: unmeasurable (%s)" % e)
    return 0


def cmd_array_only():
    orr = connect(OR_IP)
    if set_tx(orr, False):
        write_state("array-only", reason="operator")
        print("OK: OR TX verified OFF; mode=array-only")
        return 0
    print("ERROR: OR TX could not be verified OFF; state file NOT changed. "
          "Check the board and retry.")
    return 2


def cmd_with_outrigger():
    ref = connect(REF_IP)
    orr = connect(OR_IP)
    offset0 = measure_offset(ref, orr)
    print("Initial dTT = %+.6f s" % offset0)

    # Keep TX off while we move the OR time base around.
    if not set_tx(orr, False):
        print("ERROR: could not verify OR TX off before syncing; aborting.")
        return 2

    ok, offset_s = slave_sync_verified(ref, orr, SYNC_TOL_S)
    if not ok:
        print("ERROR: slave-sync failed (last dTT: %s). Leaving OR TX "
              "DISABLED." % ("%+.6f s" % offset_s if offset_s is not None
                             else "unmeasured"))
        set_tx(orr, False)
        write_state("array-only", reason="sync-failed")
        return 2

    if not set_tx(orr, True):
        print("ERROR: sync succeeded but TX enable could not be verified; "
              "disabling TX and reverting to array-only.")
        set_tx(orr, False)
        write_state("array-only", reason="tx-enable-failed")
        return 2

    write_state("with-outrigger", sync_offset_s=offset_s)
    print("OK: OR slaved to array time base (dTT=%+.6f s), TX enabled; "
          "mode=with-outrigger" % offset_s)
    return 0


def cmd_check():
    """Observation-start guard. Exit 0 iff it is safe to observe."""
    state = read_state()
    mode = state.get("mode", "array-only")

    if mode == "array-only":
        orr = connect(OR_IP)
        if tx_enabled(orr):
            print("NOTE: OR TX was ON while mode=array-only; disabling it.")
            if not set_tx(orr, False):
                print("CHECK FAIL: mode=array-only but OR TX could not be "
                      "verified OFF")
                return 2
        print("CHECK OK: mode=array-only, OR TX off")
        return 0

    # mode == with-outrigger
    ref = connect(REF_IP)
    orr = connect(OR_IP)
    offset_s = measure_offset(ref, orr)
    if abs(offset_s) <= TRIP_S:
        print("CHECK OK: mode=with-outrigger, |dTT|=%.4f s <= %.3f s"
              % (abs(offset_s), TRIP_S))
        return 0

    print("dTT %+.4f s exceeds trip threshold %.3f s; re-syncing OR ..."
          % (offset_s, TRIP_S))
    tx_off_ok = set_tx(orr, False)
    ok = False
    offset2 = None
    if tx_off_ok:
        ok, offset2 = slave_sync_verified(ref, orr, SYNC_TOL_S)
    resynced = (offset2 is not None) and (abs(offset2) <= TRIP_S)
    if (ok or resynced) and set_tx(orr, True):
        write_state("with-outrigger", reason="check-resync",
                    sync_offset_s=offset2)
        print("CHECK OK: OR re-synced (dTT=%+.4f s), TX enabled" % offset2)
        return 0

    set_tx(orr, False)
    write_state("array-only", reason="auto-trip")
    print("CHECK FAIL: OR re-sync failed; TRIPPED to array-only, OR TX "
          "disabled")
    return 2


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------
COMMANDS = {
    "status": cmd_status,
    "array-only": cmd_array_only,
    "with-outrigger": cmd_with_outrigger,
    "check": cmd_check,
}


def main(argv):
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print("usage: python3 or_mode.py {status|array-only|with-outrigger"
              "|check}")
        return 2
    try:
        return COMMANDS[argv[1]]()
    except Exception as e:
        print("ERROR: unexpected failure in '%s': %s: %s"
              % (argv[1], type(e).__name__, e))
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
