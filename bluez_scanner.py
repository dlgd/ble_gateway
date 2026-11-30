#!/usr/bin/env python3
"""BlueZ BLE scanner.

Wraps bleak's ``BleakScanner`` on BlueZ: normalizes each advertisement into a
``BLEMessage`` and hands it to a single ``on_advert`` callback, and watches the
adapter over D-Bus so a lost scan (dongle unplugged/reset) is reported through
``on_scan_lost``. ``bleak`` and ``dbus_fast`` are imported lazily so this module
stays importable without them.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from ble_message import BLEMessage

# BlueZ D-Bus names watched to detect a lost scan (adapter unplugged/reset).
_BLUEZ_ADAPTER_IFACE = "org.bluez.Adapter1"
_DBUS_OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
_DBUS_PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
# Bound on bleak's StopDiscovery so a dead adapter can't stall shutdown.
_SCANNER_STOP_TIMEOUT_SEC = 5.0


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def build_ble_message_from_bleak(device, advertisement) -> BLEMessage:
    """Build a normalized BLEMessage from bleak's device + advertisement."""
    return BLEMessage(
        timestamp_ms=_now_ms(),
        device_address=device.address,
        # Prefer the name parsed from this advertisement; fall back to the
        # BlueZ-cached device name. The name (serial) is mandatory for V3
        # decryption, so don't rely solely on the cached value.
        device_name=advertisement.local_name or device.name,
        rssi=advertisement.rssi,
        manufacturer_data=dict(advertisement.manufacturer_data),
        service_data=dict(advertisement.service_data),
        service_uuids=list(advertisement.service_uuids),
        tx_power=advertisement.tx_power,
    )


class BlueZAdapterWatch:
    """Watch BlueZ D-Bus signals for the loss of an adapter's scan.

    Reports (once) through ``on_lost(reason)`` when, for ``/org/bluez/<adapter>``:

    * ObjectManager.InterfacesRemoved drops the adapter (dongle unplugged/reset);
    * Adapter1.Powered becomes false;
    * Adapter1.Discovering becomes false (only if ``watch_discovering``).

    BlueZ only emits Discovering=false when the last discovery client stops or
    the adapter goes down — kernel-side discovery restarts are silent — so it
    is a reliable "our scan is gone" signal while we hold a discovery session.
    Uses its own system-bus connection: no bleak internals, no privileges.
    """

    def __init__(
        self,
        adapter: str,
        on_lost: Callable[[str], None],
        logger: logging.Logger,
        watch_discovering: bool = True,
    ):
        self.adapter = adapter
        self.adapter_path = f"/org/bluez/{adapter}"
        self.on_lost = on_lost
        self.logger = logger
        self.watch_discovering = watch_discovering
        self._bus = None
        self._fired = False

    def lost_reason(self, msg) -> Optional[str]:
        """Return why the scan is lost if ``msg`` says so, else None."""
        if msg.member == "InterfacesRemoved":
            if msg.interface != _DBUS_OBJECT_MANAGER_IFACE:
                return None
            path, interfaces = msg.body[0], msg.body[1]
            if path == self.adapter_path and _BLUEZ_ADAPTER_IFACE in interfaces:
                return f"adapter {self.adapter} removed"
            return None

        if msg.member == "PropertiesChanged":
            if msg.interface != _DBUS_PROPERTIES_IFACE or msg.path != self.adapter_path:
                return None
            iface, changed = msg.body[0], msg.body[1]
            if iface != _BLUEZ_ADAPTER_IFACE:
                return None
            powered = changed.get("Powered")
            if powered is not None and powered.value is False:
                return f"{self.adapter} Powered=false"
            discovering = changed.get("Discovering")
            if (
                self.watch_discovering
                and discovering is not None
                and discovering.value is False
            ):
                return f"{self.adapter} Discovering=false"
        return None

    def handle_message(self, msg) -> None:
        """dbus_fast message handler. Must return None (don't claim the message)."""
        if self._fired:
            return
        try:
            reason = self.lost_reason(msg)
        except Exception as e:  # pragma: no cover - malformed signal body
            self.logger.debug(f"Ignoring unexpected BlueZ signal {msg.member}: {e}")
            return
        if reason:
            self._fired = True
            self.on_lost(reason)

    async def start(self) -> None:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus

        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        try:
            bus.add_message_handler(self.handle_message)
            rules = (
                "type='signal',sender='org.bluez',"
                f"interface='{_DBUS_OBJECT_MANAGER_IFACE}',member='InterfacesRemoved'",
                "type='signal',sender='org.bluez',"
                f"interface='{_DBUS_PROPERTIES_IFACE}',member='PropertiesChanged',"
                f"path='{self.adapter_path}'",
            )
            for rule in rules:
                reply = await bus.call(
                    Message(
                        destination="org.freedesktop.DBus",
                        path="/org/freedesktop/DBus",
                        interface="org.freedesktop.DBus",
                        member="AddMatch",
                        signature="s",
                        body=[rule],
                    )
                )
                if reply.message_type == MessageType.ERROR:
                    raise RuntimeError(f"AddMatch failed: {reply.error_name} {reply.body}")
        except BaseException:
            bus.disconnect()
            raise
        self._bus = bus

    def stop(self) -> None:
        if self._bus is not None:
            try:
                self._bus.disconnect()
            except Exception:  # pragma: no cover - defensive
                pass
            self._bus = None


def _is_bluez_error(exc: Exception) -> bool:
    """True for org.bluez.Error.* failures (e.g. BleakDBusError on a dead adapter)."""
    name = getattr(exc, "dbus_error", None) or str(exc)
    return "org.bluez.Error." in name


class BlueZScanner:
    """bleak/BlueZ advert source. Emits BLEMessage objects via ``on_advert``."""

    def __init__(
        self,
        config: dict,
        on_advert: Callable[[BLEMessage], None],
        logger: logging.Logger,
        on_scan_lost: Optional[Callable[[str], None]] = None,
    ):
        self.config = config
        self.on_advert = on_advert
        self.logger = logger
        # Called (on the loop thread) with a reason if the scan dies under us.
        self.on_scan_lost = on_scan_lost
        self._scanner = None
        self._watch: Optional[BlueZAdapterWatch] = None
        self._stopping = False

    def _on_watch_lost(self, reason: str) -> None:
        # Our own stop() makes BlueZ emit Discovering=false: not a loss.
        if self._stopping or self.on_scan_lost is None:
            return
        self.on_scan_lost(reason)

    async def _start_watch(self, scanning_mode: str) -> None:
        # bleak scans the first adapter when none is configured; that is hci0
        # on a normal Pi. Passive mode uses an advertisement monitor, not a
        # discovery session, so Discovering says nothing about our scan there.
        adapter = self.config.get("bluetooth_adapter") or "hci0"
        watch = BlueZAdapterWatch(
            adapter,
            self._on_watch_lost,
            self.logger,
            watch_discovering=(scanning_mode == "active"),
        )
        try:
            await watch.start()
        except Exception as e:
            # Don't refuse to scan over a monitoring feature; the external
            # watchdog still covers us.
            self.logger.warning(f"Cannot watch BlueZ adapter {adapter} for scan loss: {e}")
            return
        self._watch = watch

    def _detection_callback(self, device, advertisement) -> None:
        # bleak invokes this on the event-loop thread, so calling on_advert
        # directly keeps the buffer single-threaded.
        try:
            self.on_advert(build_ble_message_from_bleak(device, advertisement))
        except Exception as e:  # pragma: no cover - defensive
            self.logger.error(f"Error handling bleak advert: {e}")

    async def start(self) -> None:
        from bleak import BleakScanner  # lazy: keep this module importable w/o bleak

        try:
            from bleak.args.bluez import BlueZScannerArgs

            bluez_available = True
        except ImportError:  # pragma: no cover - depends on bleak/platform
            BlueZScannerArgs = None
            bluez_available = False

        scanning_mode = self.config.get("scanning_mode", "active")
        duplicate_filtering = self.config.get("duplicate_filtering", True)

        scanner_kwargs = {}
        bluez_args = {}

        adapter = self.config.get("bluetooth_adapter")
        if adapter:
            self.logger.info(f"Using Bluetooth adapter: {adapter}")
            # The adapter is a top-level BleakScanner kwarg, NOT a BlueZScannerArgs
            # field (that TypedDict only carries `filters`/`or_patterns`). Putting
            # it in bluez_args silently no-ops, so bleak scans the default adapter.
            scanner_kwargs["adapter"] = adapter

        # Hardware-level service UUID filtering via SetDiscoveryFilter. This
        # drops every advert lacking a whitelisted UUID *before* the software
        # PayloadFilter runs, which would break the OR semantics of the other
        # whitelists (a MAC-whitelisted device that doesn't advertise a
        # whitelisted UUID would never be seen). Only enable the hardware filter
        # when the service-UUID whitelist is the *only* whitelist configured;
        # otherwise scan unfiltered and let PayloadFilter apply the OR logic.
        service_uuids = None
        wl = self.config.get("service_uuid_whitelist")
        other_whitelists = any(
            self.config.get(k)
            for k in ("mac_whitelist", "name_whitelist", "manufacturer_id_whitelist")
        )
        if wl and not other_whitelists:
            service_uuids = list(wl)
            self.logger.info(
                f"Hardware-level filtering enabled for {len(service_uuids)} "
                f"service UUID(s): {service_uuids}"
            )
        elif wl and other_whitelists:
            self.logger.info(
                "service_uuid_whitelist combined with another whitelist; "
                "scanning unfiltered and applying whitelists in software to "
                "preserve OR semantics"
            )

        if bluez_available:
            bluez_args["filters"] = {"DuplicateData": not duplicate_filtering}
        self.logger.info(f"Duplicate filtering: {duplicate_filtering}")

        if bluez_args and bluez_available:
            scanner_kwargs["bluez"] = BlueZScannerArgs(**bluez_args)

        self._scanner = BleakScanner(
            detection_callback=self._detection_callback,
            service_uuids=service_uuids,
            scanning_mode=scanning_mode,
            **scanner_kwargs,
        )
        self.logger.info(f"BlueZ scanner (mode={scanning_mode})")
        self._stopping = False
        # Subscribe before starting so there is no window where a loss is missed.
        await self._start_watch(scanning_mode)
        try:
            await self._scanner.start()
        except BaseException:
            self._stop_watch()
            raise

    def _stop_watch(self) -> None:
        if self._watch is not None:
            self._watch.stop()
            self._watch = None

    async def stop(self) -> None:
        self._stopping = True
        self._stop_watch()
        if self._scanner is not None:
            try:
                await asyncio.wait_for(self._scanner.stop(), _SCANNER_STOP_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                self.logger.warning(
                    f"bleak scanner did not stop within {_SCANNER_STOP_TIMEOUT_SEC:.0f}s; "
                    "continuing shutdown"
                )
            except Exception as e:
                if _is_bluez_error(e):
                    # Expected when the adapter vanished: nothing left to stop.
                    self.logger.info(f"Ignoring BlueZ error stopping scanner: {e}")
                else:
                    self.logger.warning(f"Error stopping bleak scanner: {e}")
            self._scanner = None
