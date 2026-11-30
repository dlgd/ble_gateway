"""Tests for BlueZScanner scanner-kwarg construction.

These fake out bleak's BleakScanner so start() can be driven without hardware
and we can assert exactly which kwargs the backend passes.
"""

import asyncio
import logging

import pytest

from bluez_scanner import BlueZScanner


def _logger():
    return logging.getLogger("test")


@pytest.fixture
def capture_scanner(monkeypatch):
    """Patch bleak.BleakScanner with a recorder and return the captured kwargs."""
    bleak = pytest.importorskip("bleak")
    captured = {}

    class FakeScanner:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(bleak, "BleakScanner", FakeScanner)
    return captured


def test_adapter_passed_as_top_level_kwarg(capture_scanner):
    cfg = {"bluetooth_adapter": "hci1"}
    backend = BlueZScanner(cfg, lambda _m: None, _logger())
    asyncio.run(backend.start())

    # The adapter must reach BleakScanner directly, not the BlueZ TypedDict.
    assert capture_scanner.get("adapter") == "hci1"
    bluez = capture_scanner.get("bluez")
    if bluez is not None:
        assert "adapter" not in bluez


def test_no_adapter_kwarg_when_unset(capture_scanner):
    cfg = {}
    backend = BlueZScanner(cfg, lambda _m: None, _logger())
    asyncio.run(backend.start())

    assert "adapter" not in capture_scanner


def test_hw_service_uuid_filter_when_sole_whitelist(capture_scanner):
    cfg = {"service_uuid_whitelist": ["0000fd6f-0000-1000-8000-00805f9b34fb"]}
    backend = BlueZScanner(cfg, lambda _m: None, _logger())
    asyncio.run(backend.start())

    assert capture_scanner.get("service_uuids") == ["0000fd6f-0000-1000-8000-00805f9b34fb"]


def test_hw_filter_disabled_when_combined_with_other_whitelist(capture_scanner):
    # A MAC whitelist alongside the UUID whitelist must NOT push a hardware
    # filter, or the OR semantics break (MAC-only devices vanish).
    cfg = {
        "service_uuid_whitelist": ["0000fd6f-0000-1000-8000-00805f9b34fb"],
        "mac_whitelist": ["AA:BB:CC:DD:EE:FF"],
    }
    backend = BlueZScanner(cfg, lambda _m: None, _logger())
    asyncio.run(backend.start())

    assert capture_scanner.get("service_uuids") is None
