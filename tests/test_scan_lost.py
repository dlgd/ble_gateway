"""Exit-on-scan-loss: BlueZ D-Bus signals for the adapter make the process exit
non-zero (so systemd restarts it), unless we are stopping the scan ourselves.

Drives ble_gateway.main() end to end with a fake BleakScanner, a fake MQTT
client and real dbus_fast signal messages fed into the adapter watch. Only the
system-bus connection itself is stubbed out.
"""

import asyncio
import json
import logging
import signal
import sys

import pytest

pytest.importorskip("bleak")
dbus_fast = pytest.importorskip("dbus_fast")
from dbus_fast import Message, MessageType, Variant  # noqa: E402

import ble_gateway  # noqa: E402
import scan_backends  # noqa: E402
from scan_backends import BlueZAdapterWatch  # noqa: E402

ADAPTER = "hci1"


def interfaces_removed(adapter):
    return Message(
        message_type=MessageType.SIGNAL,
        path="/",
        interface="org.freedesktop.DBus.ObjectManager",
        member="InterfacesRemoved",
        signature="oas",
        body=[f"/org/bluez/{adapter}", ["org.bluez.Adapter1", "org.freedesktop.DBus.Properties"]],
    )


def adapter_props(adapter, **props):
    return Message(
        message_type=MessageType.SIGNAL,
        path=f"/org/bluez/{adapter}",
        interface="org.freedesktop.DBus.Properties",
        member="PropertiesChanged",
        signature="sa{sv}as",
        body=["org.bluez.Adapter1", {k: Variant("b", v) for k, v in props.items()}, []],
    )


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Run main() with fakes; ``h.on_scan_start`` / ``h.on_scan_stop`` hooks
    receive the live adapter watch so a test can inject D-Bus signals."""
    import bleak

    class H:
        watch = None
        on_scan_start = None  # fn(watch) called after the scan starts
        on_scan_stop = None  # fn(watch) called inside scanner.stop()
        scanner_stopped = False

    h = H()

    class FakeScanner:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            if h.on_scan_start:
                asyncio.get_running_loop().call_later(0.05, h.on_scan_start, h.watch)

        async def stop(self):
            h.scanner_stopped = True
            if h.on_scan_stop:
                h.on_scan_stop(h.watch)
            # What bleak raises on an adapter that went away.
            raise Exception("[org.bluez.Error.Failed] No discovery started")

    async def fake_watch_start(self):
        h.watch = self  # no system bus in tests

    monkeypatch.setattr(bleak, "BleakScanner", FakeScanner)
    monkeypatch.setattr(BlueZAdapterWatch, "start", fake_watch_start)

    class FakeMqtt:
        def __init__(self):
            self.published = []

        def publish(self, topic, payload, qos, retain):
            self.published.append(payload)

            class R:
                rc = 0

            return R()

        def disconnect(self):
            pass

        def loop_stop(self):
            pass

    async def fake_connect(self):
        self.client = FakeMqtt()
        return True

    monkeypatch.setattr(ble_gateway.MQTTPublisher, "connect", fake_connect)

    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "gateway_mac": "AABBCCDDEEFF",
                "scan_backend": "bluez",
                "bluetooth_adapter": ADAPTER,
                "mqtt": {"broker": "localhost", "port": 1883, "auth_type": "none"},
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["ble_gateway.py", "-c", str(cfg)])

    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    yield h
    for s, handler in saved.items():
        signal.signal(s, handler)
    logging.getLogger().handlers.clear()


def _stop_gateway():
    # What systemd's stop does: SIGTERM -> graceful shutdown.
    signal.raise_signal(signal.SIGTERM)


def _run_main_expect_exit():
    with pytest.raises(SystemExit) as exc:
        ble_gateway.main()
    return exc.value.code


@pytest.mark.parametrize(
    "msg",
    [
        interfaces_removed(ADAPTER),
        adapter_props(ADAPTER, Discovering=False),
        adapter_props(ADAPTER, Powered=False),
    ],
    ids=["adapter-removed", "discovering-false", "powered-false"],
)
def test_scan_loss_exits_nonzero(harness, msg):
    harness.on_scan_start = lambda w: w.handle_message(msg)
    code = _run_main_expect_exit()
    assert code not in (0, None)
    # Stopping bleak on the dead adapter raised org.bluez.Error.Failed and
    # shutdown still completed.
    assert harness.scanner_stopped


@pytest.mark.parametrize(
    "msg",
    [
        interfaces_removed("hci0"),
        adapter_props("hci0", Discovering=False),
        adapter_props("hci0", Powered=False),
        adapter_props(ADAPTER, Discovering=True),
    ],
    ids=["other-removed", "other-discovering", "other-powered", "discovering-true"],
)
def test_unrelated_signals_ignored(harness, msg):
    def inject(w):
        w.handle_message(msg)
        _stop_gateway()

    harness.on_scan_start = inject
    ble_gateway.main()  # returns normally: no SystemExit


def test_discovering_false_during_intentional_shutdown_ignored(harness):
    # Our own StopDiscovery makes BlueZ emit Discovering=false.
    harness.on_scan_start = lambda w: _stop_gateway()
    harness.on_scan_stop = lambda w: w.handle_message(adapter_props(ADAPTER, Discovering=False))
    ble_gateway.main()  # returns normally: no SystemExit
    assert harness.scanner_stopped


# --- BlueZAdapterWatch decision logic ------------------------------------------------


def _watch(**kw):
    lost = []
    w = BlueZAdapterWatch(ADAPTER, lost.append, logging.getLogger("test"), **kw)
    return w, lost


def test_watch_reports_only_once():
    w, lost = _watch()
    w.handle_message(adapter_props(ADAPTER, Discovering=False))
    w.handle_message(interfaces_removed(ADAPTER))
    assert lost == [f"{ADAPTER} Discovering=false"]


def test_watch_ignores_discovering_in_passive_mode():
    w, lost = _watch(watch_discovering=False)
    w.handle_message(adapter_props(ADAPTER, Discovering=False))
    assert lost == []
    w.handle_message(adapter_props(ADAPTER, Powered=False))
    assert lost == [f"{ADAPTER} Powered=false"]


def test_watch_ignores_other_interfaces_on_adapter_path():
    w, lost = _watch()
    msg = adapter_props(ADAPTER, Powered=False)
    msg.body[0] = "org.bluez.LEAdvertisingManager1"
    w.handle_message(msg)
    assert lost == []


def test_is_bluez_error():
    assert scan_backends._is_bluez_error(Exception("[org.bluez.Error.Failed] No discovery started"))
    assert not scan_backends._is_bluez_error(Exception("boom"))


def test_backend_ignores_own_stop(harness):
    """BlueZScanBackend alone (no gateway guard): Discovering=false emitted by
    our own stop() must not be reported, but a real loss before it must be."""
    lost = []
    backend = scan_backends.BlueZScanBackend(
        {"bluetooth_adapter": ADAPTER}, lambda _m: None, logging.getLogger("test"),
        on_scan_lost=lost.append,
    )
    harness.on_scan_stop = lambda w: w.handle_message(adapter_props(ADAPTER, Discovering=False))

    async def go():
        await backend.start()
        watch = harness.watch
        await backend.stop()
        assert lost == []
        # A fresh start re-arms the watch for real losses.
        await backend.start()
        harness.watch.handle_message(adapter_props(ADAPTER, Powered=False))
        assert lost == [f"{ADAPTER} Powered=false"]
        assert watch is not harness.watch

    asyncio.run(go())
