# snap_control

Utility configs for configuring multiple CASM SNAP boards and starting the 
stream to destinations defined in configs/casm_feng_layout.yaml

## Quick‑start

### Installation

```bash
# Clone the repository
git clone https://github.com/Coherent-All-Sky-Monitor/snap_control.git
cd snap_control

# Install dependencies using Poetry
poetry install

# Or install with pip
pip install -e .
```

### Basic Usage

Configure all SNAP boards defined in the YAML configuration file:

```bash
python src/multi_snap_config.py configs/casm_feng_layout.yaml
```

Configure specific SNAP boards by IP address:

```bash
python src/multi_snap_config.py configs/casm_feng_layout.yaml --ip 192.168.0.56 192.168.0.127 192.168.0.101
```

Configure with custom channel packet size:

```bash
python src/multi_snap_config.py configs/casm_feng_layout.yaml --nchan-packet 256
```

If the SNAPs are already programmed and you don't wanna go through all that:

```bash
python src/multi_snap_config.py configs/casm_feng_layout.yaml --programmed
```

### Configuration File Structure

The YAML configuration file (`configs/casm_feng_layout.yaml`) contains:

**Common Settings** (applied to all boards):
- `fpgfile`: Path to FPGA bitstream file
- `source_port`: UDP source port (default: 10000)
- `dest_port`: UDP destination port (default: 13000)
- `nchan`: Channels per destination (default: 512)
- `nchan_packet`: Channels per UDP packet (default: 512)
- `destinations`: List of downstream targets with IP, MAC, and channel ranges

**Board-Specific Settings**:
- `host`: Hostname or management IP
- `source_ip`: 10-GbE source IP address
- `source_mac`: Source MAC address
- `feng_id`: F-engine ID for this board

### Example Configuration

```yaml
common:
  fpgfile: /path/to/firmware.snap_f_12i_4kc.fpg
  source_port: 10000
  dest_port: 13000
  nchan: 512
  nchan_packet: 512
  destinations:
    - ip: 192.168.100.3
      mac: c4:70:bd:74:2e:3c
      start_chan: 0
    - ip: 192.168.100.4
      mac: c4:70:bd:74:2e:3d
      start_chan: 512

boards:
  - name: snap01
    host: snap01
    source_ip: 192.168.0.56
    source_mac: 00:25:90:c2:b1:a0
    feng_id: 0
  - name: snap02
    host: snap02
    source_ip: 10.10.0.2
    source_mac: 00:25:90:c2:b1:a1
    feng_id: 1
```

### Command-Line Options

- `layout_yaml`: Path to YAML configuration file (required)
- `--ip`: IP address(es) of specific SNAP boards to configure
- `--nchan-packet`: Override the number of channels per packet
- `--programmed`: Program the FPGA before configuration
- `--log-level`: Set logging level (DEBUG, INFO, WARNING, ERROR)

### Requirements

- Python ≥ 3.8
- `casm_f` library installed (CASM SNAP F-Engine interface)
- Network connectivity to all SNAP boards
- PyYAML for configuration parsing

### What It Does

1. Reads board-specific networking and firmware parameters from YAML
2. Establishes control connections to each SNAP board
3. Programs the FPGA with the specified bitstream (if needed)
4. Configures each board to stream its part of the 4096-channel band
5. Provides status summary with throughput and packet rate information

## Programming SNAPs (`src/program_snap.py`)

`multi_snap_config.py` programs each board through `program_snap.program_board()`,
which fixed two long-standing "flaky SNAP" failures. The module is usable on its
own for bring-up and diagnostics:

```python
from program_snap import program_board, program_many, health_sweep

f  = program_board(51, fpgfile=FN)        # program once, gate, ADC-init
fs = program_many([51, 73, 62], fpgfile=FN)
health_sweep([51, 73, 62], fpgfile=FN)    # per-board {reachable, 250MHz, PPS} table
```

(Bare ints are expanded to `192.168.120.<n>`; pass full IP strings otherwise.)

### Gotchas this encodes

- **Post-program boot race.** casperfpga's `progdev()` does a blind
  `time.sleep(10)` and never checks the microblaze came back (`wait_complete` is
  ignored). When a board's re-DHCP / MMCM-relock runs past 10 s, the next
  transaction (the ADC init's write to `adc16_use_synth`) hits a half-booted
  tapcp server and raises. `program_board` programs **once** and then gates on a
  real readiness check (`wait_ready`) — replacing the old blind sleeps and the
  double/triple-program fallback.
- **Never reprogram on a clock fault.** `ADC initialization failed with code 2`
  (`ERROR_MMCM`) means no valid 250 MHz reached the fabric. Reprogramming does
  not help and a failed ADC init can wedge the external HMC922/HMCAD clock chips
  in a state that survives FPGA reconfig, turning a retry loop into a required
  chassis power cycle. `program_board` raises `ClockFault` and stops instead.
  Discriminate a genuine fault from a wedge by power-cycling, then init **once**:
  locks ⇒ was a wedge; still ERROR_MMCM ⇒ genuine Valon/cable/splitter fault.
- **100 MHz vs 250 MHz.** Management/tapcp rides a fixed ~100 MHz oscillator
  (`sys_clkcounter`), so a board stays reachable even when its 250 MHz data path
  is dead. There is no cheap FPGA counter that proxies the 250 MHz — the ADC
  training result is the only true check.
- **PPS is daisy-chained A→K** across the SNAPs in a chassis. A board can lock
  its 250 MHz cleanly yet report no PPS purely because an upstream board is down.
  `pps_present` (tt_lsb advancing) is a PPS-presence probe, not a clock probe.
- **Power-cycling reverts every board to its golden image**, so a chassis cycle
  for one bad board means re-flashing snap_f to the whole array and re-syncing.
