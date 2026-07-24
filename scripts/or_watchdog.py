#!/usr/bin/env python3
"""
or_watchdog.py -- cron drift monitor for the CASM outrigger SNAP.

Run every ~10 minutes with no arguments. In with-outrigger mode it measures
the OR-vs-array TT offset, logs it to logs/or_ttdrift.csv, re-syncs the OR
if the offset exceeds the trip threshold, and falls back to array-only mode
(TX disabled) if the re-sync fails. All logic lives in or_mode.py.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import or_mode


def log(msg):
    print("%s %s" % (or_mode.now_iso(), msg))


def alert(msg):
    line = "%s ALERT: %s" % (or_mode.now_iso(), msg)
    print(line)
    print(line, file=sys.stderr)


def append_csv(offset_s, action):
    os.makedirs(or_mode.LOG_DIR, exist_ok=True)
    write_header = not os.path.exists(or_mode.DRIFT_CSV)
    with open(or_mode.DRIFT_CSV, "a") as f:
        if write_header:
            f.write("time,offset_s,action\n")
        f.write("%s,%.6f,%s\n" % (or_mode.now_iso(), offset_s, action))


def main():
    state = or_mode.read_state()
    mode = state.get("mode", "array-only")

    if mode != "with-outrigger":
        if mode == "array-only":
            # Sanity-check TX, but never auto-disable outside managed mode:
            # someone may be running the OR by hand.
            try:
                orr = or_mode.connect(or_mode.OR_IP)
                if or_mode.tx_enabled(orr):
                    log("WARNING: OR TX is ENABLED while mode=array-only "
                        "(unmanaged); NOT auto-disabling")
            except Exception as e:
                log("note: could not read OR TX state: %s" % e)
        log("mode=%s nothing to do" % mode)
        return 0

    # ---- with-outrigger: measure drift ------------------------------------
    try:
        ref = or_mode.connect(or_mode.REF_IP)
        orr = or_mode.connect(or_mode.OR_IP)
        offset_s = or_mode.measure_offset(ref, orr)
    except Exception as e:
        log("ERROR: could not measure OR/array TT offset (board "
            "unreachable?): %s" % e)
        log("No state changed; OR TX left as-is.")
        return 1

    if abs(offset_s) <= or_mode.TRIP_S:
        append_csv(offset_s, "ok")
        log("dTT=%+.6f s within trip threshold (%.3f s); ok"
            % (offset_s, or_mode.TRIP_S))
        return 0

    # ---- over threshold: attempt re-sync -----------------------------------
    log("dTT=%+.6f s exceeds trip threshold %.3f s; attempting slave "
        "re-sync (TX disabled during sync)" % (offset_s, or_mode.TRIP_S))
    offset2 = None
    try:
        if not or_mode.set_tx(orr, False):
            raise RuntimeError("could not verify OR TX off before re-sync")
        ok, offset2 = or_mode.slave_sync_verified(ref, orr,
                                                  or_mode.SYNC_TOL_S)
        resynced = (offset2 is not None) and \
                   (abs(offset2) <= or_mode.TRIP_S)
        if (ok or resynced) and or_mode.set_tx(orr, True):
            append_csv(offset_s, "resynced")
            log("re-sync OK: post dTT=%+.6f s; TX re-enabled" % offset2)
            return 0
        log("re-sync failed (post dTT: %s)"
            % ("%+.6f s" % offset2 if offset2 is not None else "unmeasured"))
    except Exception as e:
        log("ERROR during re-sync: %s" % e)

    # ---- trip: fall back to array-only --------------------------------------
    try:
        tx_off = or_mode.set_tx(orr, False)
    except Exception as e:
        log("ERROR disabling OR TX during trip: %s" % e)
        tx_off = False
    or_mode.write_state("array-only", reason="auto-trip")
    append_csv(offset_s, "TRIPPED-to-array-only")
    alert("outrigger TT drift %+.3f s exceeded %.3f s and re-sync failed; "
          "TRIPPED to array-only (OR TX %s)"
          % (offset_s, or_mode.TRIP_S,
             "verified OFF" if tx_off else "state UNVERIFIED - check board"))
    alert("run 'python3 scripts/or_mode.py with-outrigger' to re-enable "
          "the outrigger once investigated")
    return 2


if __name__ == "__main__":
    sys.exit(main())
