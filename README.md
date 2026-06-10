# ECO-WORTHY BMS Prometheus Exporter

A small Python service that connects to an **ECO-WORTHY** battery's built-in
Bluetooth Low Energy (BLE) Battery Management System (BMS), polls it for live
telemetry, and exposes everything as [Prometheus](https://prometheus.io/)
metrics over HTTP. Point Grafana at it and you get voltage, current, power,
state-of-charge, per-cell voltages, and MOSFET status for your battery.

The BLE protocol was **reverse-engineered from an HCI snoop log** — it is not
official or documented by the manufacturer.

## ⚠️ Tested hardware

> This has only been tested against a single battery:
>
> **ECO-WORTHY 24V 100Ah Metal Case LiFePO4 Lithium Battery**
>
> The BLE service/characteristic UUIDs, command frames, and byte offsets were
> derived from that one device. Other ECO-WORTHY models (different capacities,
> voltages, firmware revisions, or BMS vendors) may use a different layout and
> are **not guaranteed to work**. If you try it on another model, please open
> an issue or PR with your findings — captures and corrections are very welcome.

## Features

- Auto-scans for the BMS over BLE, or connects directly by MAC address.
- Polls on a configurable interval with automatic reconnection if the link drops.
- Exposes Prometheus metrics on an HTTP endpoint.
- Parses voltage, current (signed; charge vs. discharge), power, SoC, remaining
  and total capacity, individual cell voltages, cell min/max/delta, and charge/
  discharge MOSFET state.
- "Lazy" metrics: gauges only appear after the first successful read, so a
  restart while the BMS is unreachable won't publish misleading zeros.

## Requirements

- Python 3.10+ (uses `X | None` type syntax)
- A Bluetooth adapter supported by [`bleak`](https://github.com/hbldh/bleak)
- Python packages:

```bash
pip install -r requirements.txt
```

(or install them directly: `pip install bleak prometheus_client`)

## Usage

```bash
# Auto-scan for the BMS and serve metrics on :9101
python3 bms_prometheus.py

# Connect to a known MAC address
python3 bms_prometheus.py --address XX:XX:XX:XX:XX:XX

# Custom metrics port and poll interval
python3 bms_prometheus.py --port 9101 --interval 10

# Verbose / debug logging (useful for discovering your device during a scan)
python3 bms_prometheus.py --verbose
```

### Command-line options

| Flag | Default | Description |
|------|---------|-------------|
| `--address`, `-a` | _(auto-scan)_ | BMS MAC address, e.g. `AA:BB:CC:DD:EE:FF`. Omit to auto-scan. |
| `--name`, `-n` | _(none)_ | BMS device name fragment to scan for. |
| `--interval`, `-i` | `5.0` | Poll interval in seconds. |
| `--port`, `-p` | `9101` | Prometheus metrics HTTP port. |
| `--verbose`, `-v` | off | Enable debug logging. |

Once running, metrics are available at:

```
http://<host>:9101/metrics
```

### Prometheus scrape config

```yaml
scrape_configs:
  - job_name: 'bms'
    scrape_interval: 15s
    static_configs:
      - targets: ['<exporter-ip>:9101']
```

## Exported metrics

| Metric | Description |
|--------|-------------|
| `bms_voltage_volts` | Total pack voltage (V) |
| `bms_current_amps` | Pack current (A); negative = discharge |
| `bms_power_watts` | Pack power (W) |
| `bms_soc_percent` | State of charge (%) |
| `bms_remaining_capacity_ah` | Remaining capacity (Ah) |
| `bms_total_capacity_ah` | Total capacity (Ah) |
| `bms_cell_voltage_volts{cell="N"}` | Individual cell voltage (V) |
| `bms_cell_min_voltage_millivolts` | Minimum cell voltage (mV) |
| `bms_cell_max_voltage_millivolts` | Maximum cell voltage (mV) |
| `bms_cell_diff_millivolts` | Max − min cell voltage difference (mV) |
| `bms_cell_count` | Number of cells detected |
| `bms_charge_mosfet_on` | Charge MOSFET state (1 = on, 0 = off) |
| `bms_discharge_mosfet_on` | Discharge MOSFET state (1 = on, 0 = off) |
| `bms_status_byte` | Raw status byte from the BMS |
| `bms_last_poll_timestamp_seconds` | Unix timestamp of the last successful poll |
| `bms_poll_errors_total` | Cumulative count of poll errors |
| `bms_info` | Device info labels (`address`, `name`) |

## Protocol notes

The BMS exposes a simple request/response GATT service. The exporter writes a
5-byte command to the write characteristic and reads the reply on the notify
characteristic.

**Characteristics**

| Role | UUID |
|------|------|
| Service | `00000001-0000-1000-8000-00805f9b34fb` |
| Write | `00000002-0000-1000-8000-00805f9b34fb` |
| Notify | `00000003-0000-1000-8000-00805f9b34fb` |

**Commands** (each is `AA <cmd> 00 <cmd> 00`)

| Command | Bytes | Response |
|---------|-------|----------|
| Status / MOSFETs | `AA 20 00 20 00` | `0x20` frame — MOSFET + status flags |
| Battery info | `AA 21 00 21 00` | `0x21` frame — voltage, current, SoC, capacity |
| Cell voltages | `AA 22 00 22 00` | `0x22` frame — per-cell voltages |

**Battery info (`0x21`) byte layout**

Frame begins `AA 21 1A ...`, then:

| Offset | Type | Field |
|--------|------|-------|
| 3–4 | uint16 LE | voltage (mV) |
| 5–6 | — | unknown / flags |
| 7–10 | **int32 LE** | current (mA), signed (+ charge, − discharge) |
| 11 | uint8 | SoC (%) |
| 12 | uint8 | total capacity (Ah) |
| 13–16 | uint32 LE | remaining capacity (mAh) |
| 17–20 | uint32 LE | total capacity (mAh) |
| 21+ | — | tail / checksum |

> **Note on current:** it must be parsed as a signed **int32**, not int16.
> Under heavy discharge (above roughly 32 A) the upper bytes carry real
> magnitude, and reading it as int16 wraps a large negative value into a small
> positive one.

Cell voltages (`0x22`) are read as consecutive `uint16 LE` millivolt values
starting at offset 3, accepting any value between 1000 mV and 5000 mV as a
valid cell until the sequence ends.

## Running as a service

To keep the exporter running in the background, you can use a `systemd` unit
(Linux). Example:

```ini
# /etc/systemd/system/bms-exporter.service
[Unit]
Description=ECO-WORTHY BMS Prometheus Exporter
After=bluetooth.target

[Service]
ExecStart=/usr/bin/python3 /opt/bms/bms_prometheus.py --interval 10
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now bms-exporter
```

## Contributing

This is a community reverse-engineering effort. If you have a different
ECO-WORTHY model, BLE captures, additional command frames, or fixes, please
open an issue or pull request.

## Disclaimer

This project is **not affiliated with or endorsed by ECO-WORTHY**. Use it at
your own risk. Interacting with a BMS over an undocumented protocol could, in
principle, affect its behavior; the author takes no responsibility for any
damage to your battery, equipment, or property.

## License

Released under the [MIT License](LICENSE). © 2026 Eric Barch.
