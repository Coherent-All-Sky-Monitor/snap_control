# Outrigger (OR) mode control

Controls the outrigger SNAP at 10.71.0.107, whose software-loaded telescope
time drifts ~0.4-0.5 s/day relative to the 4-board main array. When the
offset exceeds ~1 s the downstream receiver wedges; these scripts keep it
managed. Deployed to `/home/user/software/snap_control/scripts/` on zapdos.

## Modes

- **array-only**: OR 10GbE TX disabled; the main array observes alone.
  `python3 scripts/or_mode.py array-only`
- **with-outrigger**: OR telescope time is slaved to the array's time base
  (measured read-only from 192.168.120.52), verified to within 50 ms, then
  TX is enabled. `python3 scripts/or_mode.py with-outrigger`
- `python3 scripts/or_mode.py status` — show mode, OR TX bit, measured dTT.
- `python3 scripts/or_mode.py check` — obs-start guard: exits 0 only when
  safe to observe; auto re-syncs (and auto-trips to array-only on failure)
  if |dTT| > 0.2 s.

State lives in `scripts/or_mode.state` (JSON). Drift history is appended to
`logs/or_ttdrift.csv`.

## Watchdog cron (every 10 min)

```
*/10 * * * * cd /home/user/software/snap_control && python3 scripts/or_watchdog.py >> logs/or_watchdog.log 2>&1
```

In with-outrigger mode it logs the drift; if |dTT| > 0.2 s it re-syncs, and
if that fails it disables OR TX, sets mode=array-only (`reason=auto-trip`),
prints ALERT lines, and exits 2. In other modes it is a no-op (it warns, but
does not touch TX, if the OR is transmitting outside managed mode).

## Reverting everything

```
cd /home/user/software/snap_control
git checkout baseline-2026-07-24          # restore pre-change tree
crontab -e                                # delete the or_watchdog.py line
# force the OR quiet regardless of state:
python3 -c "from casm_f import snap_fengine; snap_fengine.SnapFengine('10.71.0.107', use_microblaze=True).eth.disable_tx()"
rm -f scripts/or_mode.state               # optional: forget managed mode
```
