#!/usr/bin/env python3
"""
BLE BMS Monitor — Prometheus Exporter
======================================
Connects to an ECO-WORTHY BMS via BLE, polls voltage, current, SoC,
capacity, cell voltages, and status flags, and exposes them as
Prometheus metrics on an HTTP endpoint.

Protocol reverse-engineered from HCI snoop log.

Requirements:
    pip install bleak prometheus_client

Usage:
    python3 bms_prometheus.py                              # auto-scan, serve on :9101
    python3 bms_prometheus.py --address XX:XX:XX:XX:XX:XX  # known MAC
    python3 bms_prometheus.py --port 9101                   # metrics port
    python3 bms_prometheus.py --interval 10                 # poll every 10s

Prometheus scrape config example:
    scrape_configs:
      - job_name: 'bms'
        scrape_interval: 15s
        static_configs:
          - targets: ['<ip>:9101']
"""

import argparse
import asyncio
import logging
import signal
import struct
import sys
import time
from datetime import datetime, timezone

from bleak import BleakClient, BleakScanner
from prometheus_client import Gauge, Info, start_http_server
from prometheus_client import REGISTRY as DEFAULT_REGISTRY


# ---------------------------------------------------------------------------
# Lazy Prometheus wrappers — metrics are not visible to scrapers until the
# first datapoint arrives.  This prevents stale zeros when the exporter
# restarts before the BMS connection is up.
# ---------------------------------------------------------------------------

class _LazyGauge:
    """Proxy that creates and registers a real Gauge on first .set() call."""

    def __init__(self, name: str, doc: str, labelnames=()):
        self._name = name
        self._doc = doc
        self._labelnames = list(labelnames)
        self._gauge: Gauge | None = None

    def _ensure(self):
        if self._gauge is None:
            self._gauge = Gauge(
                self._name, self._doc, self._labelnames,
            )

    def set(self, value):
        self._ensure()
        self._gauge.set(value)

    def labels(self, **kw):
        self._ensure()
        return self._gauge.labels(**kw)


class _LazyInfo:
    """Proxy that creates and registers a real Info on first .info() call."""

    def __init__(self, name: str, doc: str):
        self._name = name
        self._doc = doc
        self._info: Info | None = None

    def info(self, val: dict):
        if self._info is None:
            self._info = Info(self._name, self._doc)
        self._info.info(val)


# ---------------------------------------------------------------------------
# BMS BLE protocol constants
# ---------------------------------------------------------------------------

SERVICE_UUID = "00000001-0000-1000-8000-00805f9b34fb"
WRITE_UUID   = "00000002-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID  = "00000003-0000-1000-8000-00805f9b34fb"

CMD_STATUS       = bytes([0xAA, 0x20, 0x00, 0x20, 0x00])
CMD_BATTERY_INFO = bytes([0xAA, 0x21, 0x00, 0x21, 0x00])
CMD_CELL_VOLTAGE = bytes([0xAA, 0x22, 0x00, 0x22, 0x00])

RESPONSE_TIMEOUT = 3.0

log = logging.getLogger("bms")

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

PROM_VOLTAGE = _LazyGauge(
    "bms_voltage_volts", "Total pack voltage in volts"
)
PROM_CURRENT = _LazyGauge(
    "bms_current_amps", "Pack current in amps (negative = discharge)"
)
PROM_POWER = _LazyGauge(
    "bms_power_watts", "Pack power in watts"
)
PROM_SOC = _LazyGauge(
    "bms_soc_percent", "State of charge percentage"
)
PROM_REMAINING_AH = _LazyGauge(
    "bms_remaining_capacity_ah", "Remaining capacity in Ah"
)
PROM_TOTAL_AH = _LazyGauge(
    "bms_total_capacity_ah", "Total capacity in Ah"
)

PROM_CELL_VOLTAGE = _LazyGauge(
    "bms_cell_voltage_volts", "Individual cell voltage in volts",
    ["cell"]
)
PROM_CELL_MIN = _LazyGauge(
    "bms_cell_min_voltage_millivolts", "Minimum cell voltage in mV"
)
PROM_CELL_MAX = _LazyGauge(
    "bms_cell_max_voltage_millivolts", "Maximum cell voltage in mV"
)
PROM_CELL_DIFF = _LazyGauge(
    "bms_cell_diff_millivolts", "Max-min cell voltage difference in mV"
)
PROM_CELL_COUNT = _LazyGauge(
    "bms_cell_count", "Number of cells detected"
)

PROM_CHARGE_MOSFET = _LazyGauge(
    "bms_charge_mosfet_on", "Charge MOSFET state (1=on, 0=off)"
)
PROM_DISCHARGE_MOSFET = _LazyGauge(
    "bms_discharge_mosfet_on", "Discharge MOSFET state (1=on, 0=off)"
)
PROM_STATUS_BYTE = _LazyGauge(
    "bms_status_byte", "Raw status byte from BMS"
)

PROM_LAST_POLL = _LazyGauge(
    "bms_last_poll_timestamp_seconds", "Unix timestamp of last successful poll"
)
PROM_POLL_ERRORS = _LazyGauge(
    "bms_poll_errors_total", "Cumulative count of poll errors"
)

PROM_INFO = _LazyInfo(
    "bms", "BMS device information"
)

# ---------------------------------------------------------------------------
# Response parsers
# ---------------------------------------------------------------------------

def parse_status(data: bytes) -> dict:
    if len(data) < 5 or data[0] != 0xAA or data[1] != 0x20:
        return {"error": "unexpected frame"}

    result = {"command": "0x20_status"}
    d = data[3:]

    if len(d) > 6:
        result["charge_mosfet"]    = bool(d[4] & 0x80)
        result["discharge_mosfet"] = bool(d[6] & 0x80)

    if len(d) > 16:
        result["status_byte"]  = d[16]
        result["unknown_0x2F"] = d[15]

    return result


def parse_battery_info(data: bytes) -> dict:
    """Parse command 0x21 response — voltage, current, SoC, capacity.

    Verified byte layout from raw captures:
      aa 21 1a
      [3-4]   voltage_mv     uint16 LE   (e.g. 08 6b = 27400 mV)
      [5-6]   unknown/flags  2 bytes     (00 00 charging, 00 00 discharging)
      [7-10]  current_ma     int32  LE   (signed: + charge, - discharge)
              charging light:   ba 18 00 00 = +6330 mA
              discharging light: ec fa ff ff = -1300 mA
              discharging light: a6 fa ff ff = -1370 mA
              Bytes [9-10] are the sign-extension of the int32 (00 00 for
              positive, ff ff for small negative). Under heavy discharge
              (> ~32 A) those upper bytes carry real magnitude, so the
              field MUST be parsed as int32 — parsing as int16 causes the
              value to wrap from large negative into a small positive.
      [11]    soc_pct        uint8       (e.g. 4e = 78%)
      [12]    total_cap_Ah   uint8       (e.g. 64 = 100 Ah)
      [13-16] remaining_mAh  uint32 LE   (e.g. 74 30 01 00 = 77940 mAh)
      [17-20] total_cap_mAh  uint32 LE   (e.g. a0 86 01 00 = 100000 mAh)
      [21+]   tail data / checksum
    """
    if len(data) < 13 or data[0] != 0xAA or data[1] != 0x21:
        return {"error": "unexpected frame"}

    result = {"command": "0x21_battery_info"}

    # Voltage: bytes 3-4, uint16 LE, millivolts
    voltage_mv = struct.unpack_from("<H", data, 3)[0]
    result["voltage_V"] = round(voltage_mv / 1000.0, 3)

    # Current: bytes 7-10, int32 LE, milliamps (signed: + charge, - discharge)
    # Must be int32, not int16 — heavy discharge (> ~32 A) overflows int16
    # and wraps the sign, causing large negative currents to read as positive.
    if len(data) > 10:
        current_ma = struct.unpack_from("<i", data, 7)[0]
        result["current_A"] = round(current_ma / 1000.0, 3)

    # SoC: byte 11, uint8, percentage
    if len(data) > 11:
        result["soc_pct"] = data[11]

    # Total capacity: byte 12, uint8, Ah
    if len(data) > 12:
        result["total_capacity_Ah"] = data[12]

    # Remaining capacity: bytes 13-16, uint32 LE, mAh
    if len(data) > 16:
        remaining_mah = struct.unpack_from("<I", data, 13)[0]
        result["remaining_capacity_Ah"] = round(remaining_mah / 1000.0, 3)

    # Total capacity: bytes 17-20, uint32 LE, mAh
    if len(data) > 20:
        total_mah = struct.unpack_from("<I", data, 17)[0]
        result["total_capacity_mAh"] = total_mah

    # Derived: power
    if "voltage_V" in result and "current_A" in result:
        result["power_W"] = round(result["voltage_V"] * result["current_A"], 2)

    return result


def parse_cell_voltages(data: bytes) -> dict:
    if len(data) < 5 or data[0] != 0xAA or data[1] != 0x22:
        return {"error": "unexpected frame"}

    result = {"command": "0x22_cell_voltages"}
    result["byte2_unknown"] = data[2]

    cells = []
    for i in range(3, len(data) - 1, 2):
        mv = struct.unpack_from("<H", data, i)[0]
        if 1000 < mv < 5000:
            cells.append(mv)
        else:
            break

    result["cell_count"] = len(cells)
    result["cell_voltages_mV"] = cells
    result["cell_voltages_V"] = [round(mv / 1000.0, 3) for mv in cells]

    if cells:
        result["cell_min_mV"] = min(cells)
        result["cell_max_mV"] = max(cells)
        result["cell_diff_mV"] = max(cells) - min(cells)

    return result


# ---------------------------------------------------------------------------
# Update Prometheus gauges from parsed data
# ---------------------------------------------------------------------------

_poll_error_count = 0


def update_metrics(reading: dict):
    """Push the latest reading into Prometheus gauges."""
    global _poll_error_count

    bat = reading.get("battery", {})
    if bat and "error" not in bat:
        if "voltage_V" in bat:
            PROM_VOLTAGE.set(bat["voltage_V"])
        if "current_A" in bat:
            PROM_CURRENT.set(bat["current_A"])
        if "power_W" in bat:
            PROM_POWER.set(bat["power_W"])
        if "soc_pct" in bat:
            PROM_SOC.set(bat["soc_pct"])
        if "remaining_capacity_Ah" in bat:
            PROM_REMAINING_AH.set(bat["remaining_capacity_Ah"])
        if "total_capacity_Ah" in bat:
            PROM_TOTAL_AH.set(bat["total_capacity_Ah"])

    cells = reading.get("cells", {})
    if cells and "error" not in cells:
        PROM_CELL_COUNT.set(cells.get("cell_count", 0))
        for i, v in enumerate(cells.get("cell_voltages_V", []), 1):
            PROM_CELL_VOLTAGE.labels(cell=str(i)).set(v)
        if "cell_min_mV" in cells:
            PROM_CELL_MIN.set(cells["cell_min_mV"])
        if "cell_max_mV" in cells:
            PROM_CELL_MAX.set(cells["cell_max_mV"])
        if "cell_diff_mV" in cells:
            PROM_CELL_DIFF.set(cells["cell_diff_mV"])

    status = reading.get("status", {})
    if status and "error" not in status:
        if "charge_mosfet" in status:
            PROM_CHARGE_MOSFET.set(1 if status["charge_mosfet"] else 0)
        if "discharge_mosfet" in status:
            PROM_DISCHARGE_MOSFET.set(1 if status["discharge_mosfet"] else 0)
        if "status_byte" in status:
            PROM_STATUS_BYTE.set(status["status_byte"])

    PROM_LAST_POLL.set(time.time())

    # Track errors
    has_error = any(
        reading.get(k, {}).get("error") for k in ("status", "battery", "cells")
    )
    if has_error:
        _poll_error_count += 1
        PROM_POLL_ERRORS.set(_poll_error_count)


# ---------------------------------------------------------------------------
# BLE communication
# ---------------------------------------------------------------------------

class BMSConnection:
    def __init__(self, client: BleakClient):
        self.client = client
        self._response: asyncio.Future | None = None

    def _on_notify(self, _sender, data: bytearray):
        if self._response and not self._response.done():
            self._response.set_result(bytes(data))

    async def start(self):
        await self.client.start_notify(NOTIFY_UUID, self._on_notify)

    async def stop(self):
        try:
            await self.client.stop_notify(NOTIFY_UUID)
        except Exception:
            pass

    async def send_command(self, cmd: bytes) -> bytes | None:
        self._response = asyncio.get_event_loop().create_future()
        try:
            await self.client.write_gatt_char(WRITE_UUID, cmd, response=True)
            return await asyncio.wait_for(self._response, timeout=RESPONSE_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("Timeout waiting for response to %s", cmd.hex())
            return None
        finally:
            self._response = None

    async def poll_all(self) -> dict:
        reading = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "epoch": time.time(),
        }

        resp = await self.send_command(CMD_STATUS)
        if resp:
            reading["status"] = parse_status(resp)

        await asyncio.sleep(0.2)

        resp = await self.send_command(CMD_BATTERY_INFO)
        if resp:
            reading["battery"] = parse_battery_info(resp)

        await asyncio.sleep(0.2)

        resp = await self.send_command(CMD_CELL_VOLTAGE)
        if resp:
            reading["cells"] = parse_cell_voltages(resp)

        return reading


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

async def find_bms(name_filter: str = "ECO2FF4", timeout: float = 10.0) -> str | None:
    log.info("Scanning for BMS (looking for '%s')...", name_filter)
    devices = await BleakScanner.discover(timeout=timeout)
    for d in devices:
        dname = d.name or ""
        log.debug("  Found: %s  %s", d.address, dname)
        if name_filter.lower() in dname.lower() or name_filter.lower() in d.address.lower().replace(":", ""):
            log.info("Found BMS: %s (%s)", d.address, dname)
            return d.address
    return None


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

async def main():
    parser = argparse.ArgumentParser(description="BLE BMS Monitor — Prometheus Exporter")
    parser.add_argument("--address", "-a", type=str, default=None,
                        help="BMS MAC address (e.g. AA:BB:CC:DD:EE:FF). Omit to auto-scan.")
    parser.add_argument("--name", "-n", type=str, default=None,
                        help="BMS device name to scan for")
    parser.add_argument("--interval", "-i", type=float, default=5.0,
                        help="Poll interval in seconds (default: 5)")
    parser.add_argument("--port", "-p", type=int, default=9101,
                        help="Prometheus metrics HTTP port (default: 9101)")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    # Start Prometheus HTTP server
    start_http_server(args.port)
    log.info("Prometheus metrics available at http://0.0.0.0:%d/metrics", args.port)

    # Resolve address
    address = args.address
    if not address:
        address = await find_bms(name_filter=args.name)
        if not address:
            log.error("Could not find BMS device. Use --address to specify manually.")
            sys.exit(1)

    PROM_INFO.info({"address": address, "name": args.name})

    # Graceful shutdown
    stop_event = asyncio.Event()

    def _signal_handler():
        log.info("Shutting down...")
        stop_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    # Connect and poll — with automatic reconnection
    while not stop_event.is_set():
        try:
            log.info("Connecting to %s ...", address)
            async with BleakClient(address) as client:
                if not client.is_connected:
                    log.error("Failed to connect, retrying in 5s...")
                    await asyncio.sleep(5)
                    continue

                # Explicitly run service discovery — some bleak backends
                # don't do this automatically, causing the
                # "Service Discovery has not been performed yet" error.
                await client.get_services()
                log.info("Connected (services discovered).")

                bms = BMSConnection(client)
                await bms.start()

                try:
                    while not stop_event.is_set():
                        try:
                            reading = await bms.poll_all()
                            update_metrics(reading)
                            log.info(
                                "Poll OK — %.1fV  %.1fA  SoC=%s%%",
                                reading.get("battery", {}).get("voltage_V", 0),
                                reading.get("battery", {}).get("current_A", 0),
                                reading.get("battery", {}).get("soc_pct", "?"),
                            )
                        except Exception:
                            log.exception("Error during poll cycle")
                            global _poll_error_count
                            _poll_error_count += 1
                            PROM_POLL_ERRORS.set(_poll_error_count)

                            # If the connection is dead, break out so
                            # the outer loop can reconnect.
                            if not client.is_connected:
                                log.warning("Connection lost, will reconnect...")
                                break

                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=args.interval)
                        except asyncio.TimeoutError:
                            pass
                finally:
                    await bms.stop()

        except Exception:
            log.exception("Connection error, retrying in 5s...")
            _poll_error_count += 1
            PROM_POLL_ERRORS.set(_poll_error_count)
            await asyncio.sleep(5)

    log.info("Disconnected.")


if __name__ == "__main__":
    asyncio.run(main())
