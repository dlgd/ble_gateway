"""Tests for load_config validation and whitelist normalization."""

import json
import logging

import pytest

from ble_gateway import load_config


def _write_cfg(tmp_path, extra):
    cfg = {"mqtt": {"broker": "localhost"}}
    cfg.update(extra)
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg))
    return str(p)


@pytest.mark.parametrize("key,value", [("scan_backend", "hci_coded"), ("hci_coded", {"phy": "coded"})])
def test_load_config_warns_on_removed_backend_keys(tmp_path, caplog, key, value):
    with caplog.at_level(logging.WARNING, logger="BLEGateway"):
        load_config(_write_cfg(tmp_path, {key: value}))
    assert f"'{key}' is no longer supported" in caplog.text


def test_load_config_normalizes_mac_whitelist(tmp_path):
    cfg = load_config(
        _write_cfg(tmp_path, {"mac_whitelist": ["aabbccddeeff", "11:22:33:44:55:66"]})
    )
    assert cfg["mac_whitelist"] == ["AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"]


def test_load_config_normalizes_service_uuid_whitelist(tmp_path):
    cfg = load_config(
        _write_cfg(
            tmp_path,
            {"service_uuid_whitelist": ["0000EFF0-EFF0-1212-1515-EEFFD1024132", "FD6F"]},
        )
    )
    assert cfg["service_uuid_whitelist"] == [
        "0000eff0-eff0-1212-1515-eeffd1024132",
        "0000fd6f-0000-1000-8000-00805f9b34fb",
    ]


def test_load_config_rejects_bad_mac(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write_cfg(tmp_path, {"mac_whitelist": ["not-a-mac"]}))


def test_load_config_rejects_bad_service_uuid(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write_cfg(tmp_path, {"service_uuid_whitelist": ["xyz"]}))
