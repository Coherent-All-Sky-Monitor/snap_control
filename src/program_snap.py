"""Robust SNAP programming: program ONCE, gate on tapcp readiness, then ADC-init.

Background
----------
The long-standing "flaky SNAPs" were TWO distinct problems that the old workflow
(``multi_snap_config._configure_board``, the blind ``time.sleep(10)`` +
double/triple ``program()`` dance) fused into one confusing failure:

1. **Post-program boot race** (the intermittent
   ``RuntimeError: Failed to write/read register adc16_use_synth`` during ADC
   init). casperfpga's ``transport_tapcp.progdev()`` does a blind
   ``time.sleep(10)`` after issuing ``/progdev`` and never checks the microblaze
   actually came back (``upload_to_ram_and_program``'s ``wait_complete`` arg is
   accepted and ignored). When the board's re-DHCP / MMCM-relock tail runs past
   10 s, the first transaction afterwards (the ADC init's wishbone write to
   ``adc16_use_synth``) hits a half-booted tapcp server, exhausts its 3 retries,
   and raises. Programming each board twice just doubled the race windows.

2. **Real clock fault** (``ADC initialization failed with code 2`` =
   ``ERROR_MMCM``). The fabric never received a valid 250 MHz. This is NOT a race
   and reprogramming does not help -- worse, a failed ``adc.initialize()`` can
   leave the external HMC922/HMCAD clock chips in a bad register state that
   SURVIVES FPGA reconfig (separate I2C/SPI ICs, not reset by progdev), so a
   retry loop compounds the wedge and a CHASSIS POWER CYCLE becomes the only way
   out. Never reprogram a board that throws ERROR_MMCM.

This module fixes (1) with a real readiness gate (``wait_ready``) and contains
(2) by classifying the ADC-init failure and refusing to reprogram on ERROR_MMCM.

Two-axis health
---------------
A board's health is ``{250 MHz MMCM lock} x {PPS tick}`` -- independent signals:

* **250 MHz / MMCM lock** = the ADC link-training result, full stop. There is NO
  cheap free-running FPGA counter that proxies it. ``sys_clkcounter`` is a FIXED
  ~100 MHz oscillator (so management/tapcp survives even when the data path
  dies), and ``sync tt_lsb`` is the PPS-LOCKED telescope-time counter -- frozen
  without a PPS even when the 250 MHz is fine. The only true clock check is to
  run the ADC training and read the code.
* **PPS** is DAISY-CHAINED A->K across the SNAPs in a chassis, so a board can
  lock its 250 MHz cleanly yet show no PPS purely because an upstream board is
  down. ``pps_present`` (tt_lsb advancing) is a PPS-presence probe, NOT a clock
  probe.

Usage
-----
    from program_snap import program_board, program_many, health_sweep

    f  = program_board(51, fpgfile=FN)        # program once, gate, ADC-init
    fs = program_many([51, 73, 62], fpgfile=FN)
    health_sweep([51, 73, 62], fpgfile=FN)    # per-board {reach, 250MHz, PPS} table
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Union

from casperfpga import CasperFpga
from casperfpga.transport_tapcp import TapcpTransport
from casm_f import snap_fengine

# Default firmware -- override per call with fpgfile=.
DEFAULT_FPG = (
    "/home/user/software/casm_snap_f/firmware/snap_f_12i_4kc/outputs/"
    "snap_f_12i_4kc_2025-05-08_1446.fpg"
)

# Subnet for bare-int board ids (e.g. 51 -> 192.168.120.51).
SNAP_SUBNET = "192.168.120"


class ClockFault(RuntimeError):
    """No valid 250 MHz at the MMCM (snapadc ERROR_MMCM, code 2).

    Raised instead of retrying: a failed ADC init can wedge the external clock
    chips in a state that survives FPGA reconfig, so reprogramming only makes it
    worse. Suspect the Valon/cable/splitter port feeding this board, or a chip
    already wedged by a prior retry loop. Power-cycle then init ONCE to tell
    them apart (locks => was a wedge; still ERROR_MMCM => genuine delivery fault).
    """


def _ip(n: Union[int, str]) -> str:
    """Map a board id to an IP: an int -> 192.168.120.<n>, a str passes through."""
    return n if isinstance(n, str) else "%s.%d" % (SNAP_SUBNET, n)


def wait_ready(ip: str, timeout: float = 45, settle: int = 3,
               poll: float = 1.0) -> CasperFpga:
    """Poll tapcp until ``sys_clkcounter`` reads cleanly ``settle`` times in a row.

    This is the readiness gate ``progdev()`` is missing. ``is_connected()`` reads
    ``sys_clkcounter``; requiring N consecutive good reads avoids latching onto a
    brief "answers once then drops" window during the board's boot. Returns a
    connected CasperFpga; raises on timeout.
    """
    cf = CasperFpga(ip, transport=TapcpTransport)
    t0 = time.time()
    good = 0
    while time.time() - t0 < timeout:
        if cf.is_connected():
            good += 1
            if good >= settle:
                return cf
        else:
            good = 0
        time.sleep(poll)
    raise RuntimeError("%s: tapcp not ready after %ds" % (ip, timeout))


def pps_present(f, gap: float = 0.3) -> bool:
    """True if a PPS is reaching this board (the PPS-locked TT counter advances).

    NOT a 250 MHz check -- the ADC training result is that. Absent PPS on an
    otherwise-healthy board just means it is downstream of a broken link in the
    A->K daisy chain.
    """
    a = f.sync.read_uint("tt_lsb")
    time.sleep(gap)
    b = f.sync.read_uint("tt_lsb")
    return ((b - a) % (1 << 32)) != 0


def program_board(n: Union[int, str], fpgfile: str = DEFAULT_FPG,
                  program: bool = True, retries: int = 3,
                  use_microblaze: bool = True):
    """Bring one board up cleanly and return a ready, ADC-initialised SnapFengine.

    Replaces the old double/triple-program + blind-sleep dance. When
    ``program`` is True the board is programmed ONCE, gated on readiness, then
    ADC-initialised; transport (boot-race) errors are reprogram-retried, marginal
    link errors (LINE/FRAME/RAMP) are re-aligned in place, and ERROR_MMCM raises
    :class:`ClockFault` WITHOUT reprogramming. When ``program`` is False the board
    is assumed already running snap_f: we only gate readiness and construct the
    SnapFengine (the constructor reads live registers, so it cannot introspect a
    golden-image board -- program first).
    """
    ip = _ip(n)
    last: Optional[Exception] = None

    if not program:
        wait_ready(ip)
        return snap_fengine.SnapFengine(ip, fpgfile=fpgfile,
                                        use_microblaze=use_microblaze)

    for attempt in range(1, retries + 1):
        wait_ready(ip)                                   # MB up before we touch it
        cf = CasperFpga(ip, transport=TapcpTransport)
        cf.upload_to_ram_and_program(fpgfile)            # reboots board
        wait_ready(ip)                                   # <-- the missing gate
        # fpgfile= => register map comes from the .fpg, not stale flash metadata.
        f = snap_fengine.SnapFengine(ip, fpgfile=fpgfile,
                                     use_microblaze=use_microblaze)
        try:
            f.adc.initialize()                           # success == 250 MHz locked
            pps = pps_present(f)
            print("%s: OK (attempt %d) -- 250MHz locked; PPS %s"
                  % (ip, attempt,
                     "present" if pps else "ABSENT (PPS daisy-chain)"))
            return f
        except RuntimeError as e:
            last = e
            msg = str(e)
            if "code 2" in msg:
                # ERROR_MMCM: no valid 250 MHz. Do NOT reprogram -- compounds the
                # clock-chip wedge. Report and stop.
                print("%s: CLOCK FAULT -- MMCM not locked (no valid 250 MHz). "
                      "Not reprogramming; suspect Valon/cable/splitter to this "
                      "board OR a wedged clock chip. Power-cycle then init ONCE "
                      "to tell them apart." % ip)
                raise ClockFault("%s: clock fault (ERROR_MMCM)" % ip) from e
            if "code" in msg:
                # ERROR_LINE/FRAME/RAMP: clock present but marginal. Re-align in
                # place (alignment is stochastic); do not reprogram.
                print("%s: marginal ADC link (%s) attempt %d/%d -- re-aligning"
                      % (ip, msg, attempt, retries))
                time.sleep(1)
                continue
            # Transport error -> post-program boot race. Reprogram + retry.
            print("%s: transport error (attempt %d/%d): %s -- reprogramming"
                  % (ip, attempt, retries, e))
            time.sleep(2)
    raise RuntimeError("%s: ADC init failed after %d attempts: %s"
                       % (ip, retries, last))


def program_many(ns: List[Union[int, str]], fpgfile: str = DEFAULT_FPG,
                 retries: int = 3) -> Dict[str, object]:
    """Program a list of boards; never let one board's failure abort the rest.

    Returns ``{ip: SnapFengine or None}``. A None entry means that board failed
    (transport exhaustion or ClockFault) -- the message is printed inline.
    """
    out: Dict[str, object] = {}
    for n in ns:
        try:
            out[_ip(n)] = program_board(n, fpgfile=fpgfile, retries=retries)
        except Exception as e:
            print("!! %s: %s" % (_ip(n), e))
            out[_ip(n)] = None
    return out


def health_sweep(ns: List[Union[int, str]], fpgfile: str = DEFAULT_FPG,
                 retries: int = 3) -> Dict[str, dict]:
    """Program every board and print a two-axis health inventory.

    Per board: reachable (tapcp), 250 MHz MMCM lock (ADC trained), PPS present
    (tt_lsb advancing). Distinguishes a genuine clock fault from a downstream PPS
    symptom, and a clock fault from a transient tapcp race. Returns a dict keyed
    by IP with those three booleans.
    """
    fs = program_many(ns, fpgfile=fpgfile, retries=retries)
    rows: Dict[str, dict] = {}
    for n in ns:
        ip = _ip(n)
        f = fs.get(ip)
        if f is None:
            rows[ip] = {"reachable": False, "mhz250": False, "pps": False}
        else:
            rows[ip] = {"reachable": True, "mhz250": True,
                        "pps": pps_present(f)}
    print("\n%-18s %-9s %-7s %-4s" % ("board", "reachable", "250MHz", "PPS"))
    print("-" * 42)
    for ip, r in rows.items():
        print("%-18s %-9s %-7s %-4s"
              % (ip,
                 "yes" if r["reachable"] else "NO",
                 "lock" if r["mhz250"] else "FAULT",
                 "yes" if r["pps"] else "no"))
    return rows
