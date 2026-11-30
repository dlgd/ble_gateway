# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **Exit when the BlueZ scan is lost**. If the adapter drops off USB (replug, reflash, firmware watchdog),
  the scan died silently and the forwarder kept running with MQTT up but
  forwarding nothing (seen for 21 h on a gateway). The scanner now watches the
  configured adapter over BlueZ D-Bus (`InterfacesRemoved`, `Powered=false`,
  `Discovering=false` in active mode). If one of these happens without the
  forwarder stopping the scan itself, it logs `BLE scan lost (<reason>)`,
  flushes the buffer and exits with code 1, so systemd restarts it. A 10 s
  deadline force-exits if shutdown hangs. Stopping bleak on a dead adapter now
  ignores `org.bluez.Error.*` and is capped at 5 s.

### Added
- `duplicate_filtering` config option (default `true`) to suppress duplicate
  advertisement report data at BlueZ, reducing host-ward report volume in active
  scanning.

### Changed
- The scanner lives in `bluez_scanner.py` (`BlueZScanner`) and `BLEMessage`
  moved to `ble_message.py`. `PayloadFilter` now filters on the normalized
  `BLEMessage` (the name whitelist matches the advertised name, falling back to
  the cached name).
- The systemd unit no longer grants `CAP_NET_RAW`/`CAP_NET_ADMIN`, and
  `install-service.sh` adds the service user to the `bluetooth` group instead of
  running `setcap`: BlueZ is reached over D-Bus and needs no capabilities.

### Removed
- **The raw-HCI `hci_coded` and `auto` scan backends** (briefly on `main`, never
  released). The gateway always scans through BlueZ; the `scan_backend` and
  `hci_coded` config keys are ignored with a warning. `tools/rssi_range_test.py`
  now runs on BlueZ (1M and Coded together) and lost `--phy`;
  `tools/hci_live_test.py` is gone.
- **Passive scanning mode** (`scanning_mode: "passive"`) and all `or_patterns`
  / `AdvertisementMonitor` handling.

  **Rationale**: The target devices (Molleau water meters) advertise exclusively
  via BLE extended advertising — the payload is in the AUX (secondary) PDU. Passive
  scanning relies on BlueZ's `AdvertisementMonitor` `or_patterns`, which do **not**
  match extended advertisements. Verified on real hardware (BlueZ 5.82, kernel 6.18,
  nRF52840): passive → 0 messages, active → 443. Active mode uses BlueZ
  `SetDiscoveryFilter` on the fully reassembled advertisement and works correctly.

  **Back-compat**: configs that still contain `scanning_mode: "passive"` or an
  `or_patterns` key are not rejected — a warning is logged and the gateway runs
  in active mode.

### Fixed
- Bluetooth adapter selection is now passed to the BlueZ backend as the
  `adapter` kwarg (it was previously placed inside the unused `bluez` args dict).

## [1.0.0] - 2026-06-06

Initial public release.

### Added
- BLE advertisement scanning via `bleak`.
- Publishing to any standard MQTT broker via `paho-mqtt` (Mosquitto, HiveMQ,
  Azure IoT Hub, AWS IoT Core, etc.).
- TLS / certificate-based authentication and username/password authentication.
- Configurable upload interval (immediate or buffered) and device whitelists.
- Throttle control and payload filtering.
- Verbose and debug logging modes.
- Auto-generated MQTT client ID derived from hostname and MAC address.
- Systemd service unit (`ble-gateway.service`) and `install-service.sh`
  installation script.
- Example configuration and documentation.

[Unreleased]: https://github.com/dlgd/ble_gateway/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/dlgd/ble_gateway/releases/tag/v1.0.0
