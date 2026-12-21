"""Coordinator: EyBond TCP server + UDP announcer + PI30 poll loop.

The collector dongle does not serve data; it dials out to whichever server
the UDP `set>server=` broadcast names. We announce ourselves, accept the
dongle's TCP connection, then drive it with heartbeats + Forward2Device
polls. Parsed values live in `self.data` and are pushed to entities via
dispatcher. The redirect is transient: if HA stops announcing, the dongle
falls back to its configured cloud server on its own.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .battery import BatteryConfig, BatteryTracker
from .const import (
    CONF_ABSORPTION_CHARGE_EFFICIENCY, CONF_LOW_SOC_CHARGE_EFFICIENCY,
    CONF_ABSORPTION_HOLD_MIN, CONF_BANK_CAPACITY_AH, CONF_BATTERY_TEMPERATURE_ENTITY,
    CONF_BATTERY_TRACKING, CONF_CHARGE_EFFICIENCY, CONF_INVERTER_EFFICIENCY,
    CONF_INVERTER_IDLE_W, CONF_PINNED_HOLD_MIN, CONF_PLATEAU_TOLERANCE_V, CONF_TAIL_CURRENT_FRACTION,
    DEFAULT_ABSORPTION_CHARGE_EFFICIENCY, DEFAULT_LOW_SOC_CHARGE_EFFICIENCY,
    DEFAULT_ABSORPTION_HOLD_MIN, DEFAULT_BANK_CAPACITY_AH,
    DEFAULT_BATTERY_TRACKING, DEFAULT_CHARGE_EFFICIENCY, DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_INVERTER_IDLE_W, DEFAULT_PINNED_HOLD_MIN,
    DEFAULT_PLATEAU_TOLERANCE_V, DEFAULT_TAIL_CURRENT_FRACTION,
    DEFAULT_TCP_PORT, DEFAULT_UDP_PORT, DEVICE_STATUS_BITS, DOMAIN,
    POLL_INTERVALS, QPIGS2_FIELDS, QPIGS_FIELDS, QPIRI_FIELDS,
    QPIWS_BITS, QPIWS_INFORMATIONAL, QPIWS_SUPPRESSED, STARTUP_COMMANDS,
)
from .protocol import (
    HEADER, build_forward, build_heartbeat, build_q_command,
    decode_header, parse_q_response,
)

_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATE = f"{DOMAIN}_update"
REQUEST_TIMEOUT = 6.0
HEARTBEAT_EVERY = 50  # seconds; keeps the dongle owned by us
BATTERY_STORAGE_VERSION = 1
# The charge counter is written through a debouncer rather than on every 5 s
# poll — one flash write a minute, and async_stop() flushes the rest.
BATTERY_SAVE_DELAY = 60
# Entities hold their last values this long after the last reply, then go
# unavailable. Measured from the reply rather than the connection: the
# collector sometimes stops answering while keeping its session open, for
# 40 s to 9 minutes on the reference unit, and frozen values must not pass for
# live ones. A brief silence or a quick re-dial rides through on last values.
AVAILABILITY_GRACE = 90  # seconds
# A collector that has stopped answering is probed rather than polled: only
# QPIGS goes out, at intervals doubling from the first to the max, until any
# reply comes back and the full round resumes. Nothing is coming back anyway,
# and a full round would keep a request in flight almost constantly, each one
# waiting out REQUEST_TIMEOUT, while the collector is trying to recover.
SILENT_PROBE_FIRST = 5.0   # seconds
SILENT_PROBE_MAX = 30.0
# A session with no reply for this long is closed here as a last resort, and
# the dongle re-dials on the next announce. Only as a last resort: on the
# reference unit a session the dongle dropped itself was back within 10-25 s,
# while one closed from this side after 30-90 s of silence took 3 to 29
# minutes to come back. Closing early turned short silences into long
# outages.
STALL_TIMEOUT = 900.0  # seconds without a forwarded reply
STALL_CHECK_EVERY = 5.0


def battery_config_from_options(options: Mapping[str, Any]) -> BatteryConfig:
    """Build a BatteryConfig from config-entry options, filling in defaults."""
    return BatteryConfig(
        capacity_ah=float(options.get(CONF_BANK_CAPACITY_AH, DEFAULT_BANK_CAPACITY_AH)),
        charge_efficiency=float(
            options.get(CONF_CHARGE_EFFICIENCY, DEFAULT_CHARGE_EFFICIENCY)
        ),
        absorption_charge_efficiency=float(
            options.get(
                CONF_ABSORPTION_CHARGE_EFFICIENCY, DEFAULT_ABSORPTION_CHARGE_EFFICIENCY
            )
        ),
        low_soc_charge_efficiency=float(
            options.get(CONF_LOW_SOC_CHARGE_EFFICIENCY, DEFAULT_LOW_SOC_CHARGE_EFFICIENCY)
        ),
        inverter_efficiency=float(
            options.get(CONF_INVERTER_EFFICIENCY, DEFAULT_INVERTER_EFFICIENCY)
        ),
        inverter_idle_w=float(
            options.get(CONF_INVERTER_IDLE_W, DEFAULT_INVERTER_IDLE_W)
        ),
        tail_current_fraction=float(
            options.get(CONF_TAIL_CURRENT_FRACTION, DEFAULT_TAIL_CURRENT_FRACTION)
        ),
        plateau_tolerance_v=float(
            options.get(CONF_PLATEAU_TOLERANCE_V, DEFAULT_PLATEAU_TOLERANCE_V)
        ),
        absorption_hold_s=float(
            options.get(CONF_ABSORPTION_HOLD_MIN, DEFAULT_ABSORPTION_HOLD_MIN)
        ) * 60.0,
        pinned_hold_s=float(
            options.get(CONF_PINNED_HOLD_MIN, DEFAULT_PINNED_HOLD_MIN)
        ) * 60.0,
    )


def battery_tracking_enabled(options: Mapping[str, Any]) -> bool:
    """Whether the charge tracker runs. Absent from installs that predate the
    switch, which therefore keep tracking."""
    return bool(options.get(CONF_BATTERY_TRACKING, DEFAULT_BATTERY_TRACKING))


def battery_temperature_entity(options: Mapping[str, Any]) -> str | None:
    """The bank temperature sensor, or None when the option is left blank."""
    return options.get(CONF_BATTERY_TEMPERATURE_ENTITY) or None


def usable_soc_enabled(options: Mapping[str, Any]) -> bool:
    """Whether the usable SOC sensor exists: it derates the counter, so it
    needs tracking on as well as a temperature sensor."""
    return battery_tracking_enabled(options) and battery_temperature_entity(options) is not None


def _parse_int_list(raw: str) -> list[int]:
    """Parse a PI30 capability list ('002 010 020 ...') into ints."""
    out: list[int] = []
    for token in raw.replace(",", " ").split():
        try:
            out.append(int(token))
        except ValueError:
            continue
    return out


def _parse_fields(raw: str, field_map: dict[str, int]) -> dict[str, float]:
    parts = raw.split()
    out: dict[str, float] = {}
    for key, idx in field_map.items():
        if idx < len(parts):
            try:
                out[key] = round(float(parts[idx]), 3)
            except ValueError:
                continue
    return out


class InverterCoordinator:
    """Owns the socket lifecycle and the current decoded state."""

    def __init__(self, hass: HomeAssistant, host: str, devaddr: int,
                 entry_id: str, options: Mapping[str, Any] | None = None) -> None:
        self.hass = hass
        self.host = host
        self.devaddr = devaddr
        options = options or {}
        # Fixed for the coordinator's lifetime: switching it changes which
        # entities exist, so the entry reloads instead (see __init__.py).
        # While off, the tracker is never fed and its stored state is left
        # exactly as it was.
        self.battery_tracking = battery_tracking_enabled(options)
        # Fixed for the same reason. Which sensor it reads is not: switching
        # from one temperature sensor to another applies live.
        self.usable_soc_enabled = usable_soc_enabled(options)
        self._temperature_entity = battery_temperature_entity(options)
        self.battery = BatteryTracker(battery_config_from_options(options))
        self._battery_store: Store = Store(
            hass, BATTERY_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.battery"
        )
        self.data: dict[str, Any] = {"connected": False, "pn": None}
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._tid = 0
        self._tasks: list[asyncio.Task] = []
        self._last_poll: dict[str, float] = {}
        self._startup_done = False
        self._last_reply: float | None = None
        self._replies = 0
        self._session_started = 0.0
        # Seconds between QPIGS probes while the collector is silent; None
        # while it answers and the full round runs (see SILENT_PROBE_FIRST).
        self._probe_every: float | None = None
        self._next_probe = 0.0

    def entities_available(self) -> bool:
        """True while the last reply is fresh (see AVAILABILITY_GRACE).

        A dropped session and a silent open one go stale the same way.
        """
        return (
            self._last_reply is not None
            and time.monotonic() - self._last_reply < AVAILABILITY_GRACE
        )

    def _note_reply(self) -> None:
        """Any forwarded reply proves the link, even one too late for its query."""
        self._last_reply = time.monotonic()
        self._replies += 1

    # -- lifecycle ----------------------------------------------------
    async def async_start(self) -> None:
        self.battery.restore(await self._battery_store.async_load())
        self._server = await asyncio.start_server(
            self._handle_conn, "0.0.0.0", DEFAULT_TCP_PORT
        )
        self._tasks.append(self.hass.loop.create_task(self._announcer()))
        _LOGGER.info(
            "Tommatech Local listening on :%d, announcing to %s",
            DEFAULT_TCP_PORT, self.host,
        )

    async def async_stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._writer:
            self._writer.close()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        # Flush whatever the debouncer hasn't written yet.
        await self._battery_store.async_save(self.battery.as_dict())

    def apply_options(self, options: Mapping[str, Any]) -> None:
        """Re-tune the battery tracker in place when options change.

        Applied live rather than by reloading the entry: a reload would drop
        the TCP session and the dongle takes an announce round to re-dial.
        """
        self.battery.configure(battery_config_from_options(options))
        self._temperature_entity = battery_temperature_entity(options)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def battery_temperature_c(self) -> float | None:
        """The configured bank temperature in deg C; None if unset or unreadable."""
        if not self._temperature_entity:
            return None
        state = self.hass.states.get(self._temperature_entity)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and unit != UnitOfTemperature.CELSIUS:
            try:
                value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
            except HomeAssistantError:
                return None
        return value

    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFFFF
        return self._tid

    # -- UDP announcer: keep telling the dongle to connect to us ------
    async def _announcer(self) -> None:
        import socket

        loop = asyncio.get_running_loop()
        while True:
            if not self.data["connected"]:
                # Updates are push-only, so nudge entities to re-check
                # availability each round; once AVAILABILITY_GRACE passes
                # they flip from "last value" to unavailable on their own.
                async_dispatcher_send(self.hass, SIGNAL_UPDATE)
                # Resolve our IP fresh each round: at HA boot after a power
                # outage the network may not be up yet, and the address can
                # legitimately change between outages.
                ip = _local_ip(self.host)
                if ip == "0.0.0.0":
                    await asyncio.sleep(15)
                    continue
                msg = f"set>server={ip}:{DEFAULT_TCP_PORT};".encode()
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.setblocking(False)
                    for dest in (self.host, _broadcast_of(self.host)):
                        try:
                            await loop.sock_sendto(sock, msg, (dest, DEFAULT_UDP_PORT))
                        except OSError:
                            pass
                    sock.close()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("announcer error: %s", err)
            await asyncio.sleep(15)

    # -- TCP connection handling --------------------------------------
    async def _handle_conn(self, reader, writer) -> None:
        peer = writer.get_extra_info("peername")
        _LOGGER.info("Collector connected from %s", peer)
        if self._writer:
            self._writer.close()
        self._writer = writer
        self.data["connected"] = True
        self._startup_done = False
        self._session_started = time.monotonic()
        self._probe_every = None
        writer.write(build_heartbeat(self._next_tid(), HEARTBEAT_EVERY))
        await writer.drain()
        poll_task = self.hass.loop.create_task(self._poll_loop())
        hb_task = self.hass.loop.create_task(self._heartbeat_loop(writer))
        stall_task = self.hass.loop.create_task(self._stall_watchdog(writer))
        try:
            await self._read_loop(reader)
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
            pass
        finally:
            poll_task.cancel()
            hb_task.cancel()
            stall_task.cancel()
            self.data["connected"] = False
            if self._writer is writer:
                self._writer = None
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("collector disconnected"))
            self._pending.clear()
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)
            _LOGGER.info("Collector disconnected")

    async def _heartbeat_loop(self, writer) -> None:
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_EVERY)
                writer.write(build_heartbeat(self._next_tid(), HEARTBEAT_EVERY))
                await writer.drain()
        except (asyncio.CancelledError, ConnectionResetError, OSError):
            pass

    async def _stall_watchdog(self, writer) -> None:
        """Close a session the collector has stopped answering on, as a last
        resort (see STALL_TIMEOUT).

        Closing it ends _read_loop, which tears the session down exactly as a
        drop from the dongle's side would, so the announcer takes over.
        """
        try:
            while True:
                await asyncio.sleep(STALL_CHECK_EVERY)
                since = max(self._last_reply or 0.0, self._session_started)
                silent = time.monotonic() - since
                if silent >= STALL_TIMEOUT:
                    _LOGGER.info(
                        "Collector silent for %.0f s; closing the session so it re-dials",
                        silent,
                    )
                    writer.close()
                    return
        except asyncio.CancelledError:
            pass

    async def _read_loop(self, reader) -> None:
        while True:
            head = await reader.readexactly(HEADER)
            tid, devcode, total_len, devaddr, fcode = decode_header(head)
            payload = (
                await reader.readexactly(total_len - HEADER)
                if total_len > HEADER else b""
            )
            if fcode == 1:  # heartbeat response carries the PN serial
                pn = payload[:14].decode("ascii", "replace").strip("\x00")
                if pn:
                    self.data["pn"] = pn
            elif fcode == 4:  # forwarded inverter response
                self._note_reply()
                fut = self._pending.pop(tid, None)
                if fut and not fut.done():
                    fut.set_result(payload)

    # -- polling ------------------------------------------------------
    async def _poll_loop(self) -> None:
        await asyncio.sleep(1)  # let the first heartbeat round-trip
        try:
            while True:
                if not self._startup_done:
                    for cmd in STARTUP_COMMANDS:
                        await self._poll_one(cmd)
                        await asyncio.sleep(0.3)
                    self._startup_done = True
                now = time.monotonic()
                if self._probe_every is not None:
                    # Silent collector: one QPIGS probe when it falls due.
                    # Dispatch either way so entities notice the data going
                    # stale (see AVAILABILITY_GRACE).
                    if now >= self._next_probe:
                        await self._probe()
                        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
                    await asyncio.sleep(0.5)
                    continue
                due = [
                    cmd for cmd, interval in POLL_INTERVALS.items()
                    if now - self._last_poll.get(cmd, 0) >= interval
                ]
                for cmd in due:
                    answered = await self._poll_one(cmd)
                    self._last_poll[cmd] = time.monotonic()
                    if not answered:
                        self._start_probing()
                        break
                    await asyncio.sleep(0.3)  # pace the RS485 bus
                if due:
                    async_dispatcher_send(self.hass, SIGNAL_UPDATE)
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("poll loop died")

    def _start_probing(self) -> None:
        self._probe_every = SILENT_PROBE_FIRST
        self._next_probe = time.monotonic() + self._probe_every
        _LOGGER.info("Collector stopped answering; probing instead of polling")

    async def _probe(self) -> None:
        """One QPIGS; resume the full round if it is answered, else wait longer."""
        answered = await self._poll_one("QPIGS")
        self._last_poll["QPIGS"] = time.monotonic()
        if answered:
            self._probe_every = None
            _LOGGER.info("Collector answering again; polling resumed")
            return
        self._probe_every = min(self._probe_every * 2, SILENT_PROBE_MAX)
        self._next_probe = time.monotonic() + self._probe_every

    async def _poll_one(self, cmd: str) -> bool:
        """Send one query and file its reply. True if the collector answered,
        even with a NAK or a reply to an earlier query."""
        wire_cmd = cmd
        year = datetime.now().year
        if cmd == "QEY":
            wire_cmd = f"QEY{year}"
        elif cmd == "QLY":
            wire_cmd = f"QLY{year}"
        replies_before = self._replies
        raw = await self._query(wire_cmd)
        answered = self._replies != replies_before
        if raw is None:
            return answered
        if cmd == "QPIGS":
            parsed = _parse_fields(raw, QPIGS_FIELDS)
            parts = raw.split()
            if len(parts) > 16:
                parsed["status_bits"] = _parse_status_bits(parts[16])
            self.data["GS"] = parsed
            if self.battery_tracking:
                self._update_battery(parsed)
        elif cmd == "QPIGS2":
            self.data["GS2"] = _parse_fields(raw, QPIGS2_FIELDS)
        elif cmd == "QPIRI":
            self.data["PIRI"] = _parse_fields(raw, QPIRI_FIELDS)
        elif cmd == "QMOD":
            self.data["MODE"] = raw.strip()
        elif cmd == "QPIWS":
            self.data["WARN_RAW"] = raw.strip()
            self.data["WARNINGS"] = _decode_warnings(raw.strip())
        elif cmd == "QET":
            self.data["ET_KWH"] = _wh_to_kwh(raw)
        elif cmd == "QLT":
            self.data["LT_KWH"] = _wh_to_kwh(raw)
        elif cmd == "QEY":
            self.data["EY_KWH"] = _wh_to_kwh(raw)
        elif cmd == "QLY":
            self.data["LY_KWH"] = _wh_to_kwh(raw)
        elif cmd == "QID":
            self.data["serial"] = raw.strip()
        elif cmd == "QVFW":
            self.data["firmware"] = raw.strip().replace("VERFW:", "")
        elif cmd == "QGMN":
            self.data["model_code"] = raw.strip()
        elif cmd == "QMUCHGCR":
            values = _parse_int_list(raw)
            if values:
                self.data["AC_CHARGE_CURRENTS"] = values
        return answered

    def _update_battery(self, gs: dict[str, float]) -> None:
        """Feed one QPIGS sample to the charge tracker (see battery.py)."""
        if self.battery.needs_seed and gs.get("battery_capacity") is not None:
            # Provisional only; the tracker reports calibrated=False until the
            # first absorption re-zeroes it against reality.
            self.battery.seed_percent(gs["battery_capacity"])
        piri = self.data.get("PIRI", {})
        # PV total feeds the discharge reconstruction, so it must include both
        # strings. GS2 polls at 10 s and may lag GS by one sample; that is well
        # inside the noise on a 5 s integration step.
        pv1 = gs.get("pv1_charging_power")
        pv2 = self.data.get("GS2", {}).get("pv2_charging_power")
        pv_power = None if pv1 is None else pv1 + (pv2 or 0.0)
        self.battery.update(
            voltage=gs.get("battery_voltage"),
            charge_current=gs.get("battery_charge_current"),
            discharge_current=gs.get("battery_discharge_current"),
            pv_power=pv_power,
            ac_output_power=gs.get("ac_output_active_power"),
            # QMOD rather than grid voltage: with SBU priority the input can be
            # present while the bank still carries the load (mode B). QMOD
            # polls at 15 s, so a transition can mis-file one or two samples.
            load_on_line=self.data.get("MODE") == "L",
            bulk_setpoint=piri.get("battery_bulk_voltage"),
            float_setpoint=piri.get("battery_float_voltage"),
            now_monotonic=time.monotonic(),
            now_local_date=dt_util.now().date(),
        )
        self._battery_store.async_delay_save(self.battery.as_dict, BATTERY_SAVE_DELAY)

    async def _query(self, cmd: str) -> str | None:
        if not self._writer:
            return None
        tid = self._next_tid()
        fut: asyncio.Future = self.hass.loop.create_future()
        self._pending[tid] = fut
        try:
            self._writer.write(
                build_forward(tid, build_q_command(cmd), devaddr=self.devaddr)
            )
            await self._writer.drain()
            payload = await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            self._pending.pop(tid, None)
            return None
        return parse_q_response(payload)

    # -- set commands (write) -----------------------------------------
    async def async_set_command(self, command: str) -> bool:
        """Send a raw Voltronic set command (e.g. 'PCVV57.6'). Returns ACK."""
        if not self._writer:
            raise ConnectionError("collector not connected")
        tid = self._next_tid()
        fut: asyncio.Future = self.hass.loop.create_future()
        self._pending[tid] = fut
        self._writer.write(
            build_forward(tid, build_q_command(command), devaddr=self.devaddr)
        )
        await self._writer.drain()
        try:
            payload = await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            self._pending.pop(tid, None)
            return False
        resp = (payload or b"").decode("ascii", "replace")
        acked = "ACK" in resp
        _LOGGER.info("SET %s -> %s", command, "ACK" if acked else resp.strip())
        # refresh ratings promptly so entities reflect the new value
        self._last_poll["QPIRI"] = 0
        return acked


def _parse_status_bits(bit_str: str) -> dict[str, bool]:
    # bit_str is b7..b0 left to right
    out: dict[str, bool] = {}
    if len(bit_str) == 8 and set(bit_str) <= {"0", "1"}:
        for name, bit in DEVICE_STATUS_BITS.items():
            out[name] = bit_str[7 - bit] == "1"
    return out


def _decode_warnings(bits: str) -> list[str]:
    active = []
    for idx, name in QPIWS_BITS.items():
        if idx in QPIWS_SUPPRESSED:
            continue  # known false positive on the reference unit; see const.py
        if idx < len(bits) and bits[idx] == "1":
            active.append(name)
    return active


def warnings_excluding_informational(warnings: list[str]) -> list[str]:
    informational = {QPIWS_BITS[i] for i in QPIWS_INFORMATIONAL}
    return [w for w in warnings if w not in informational]


def _wh_to_kwh(raw: str) -> float | None:
    tok = raw.strip().split()[0] if raw.strip() else ""
    try:
        return round(int(tok) / 1000.0, 2)
    except ValueError:
        return None


def _local_ip(target: str) -> str:
    """Best-effort local source IP that can reach `target`."""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 1))
        return s.getsockname()[0]
    except OSError:
        return "0.0.0.0"
    finally:
        s.close()


def _broadcast_of(ip: str) -> str:
    parts = ip.split(".")
    return ".".join(parts[:3] + ["255"]) if len(parts) == 4 else "255.255.255.255"
