# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **Exit when the BlueZ scan is lost** (`bluez` backend, and `auto` while on
  bluez). If the adapter drops off USB (replug, reflash, firmware watchdog),
  the scan died silently and the forwarder kept running with MQTT up but
  forwarding nothing (seen for 21 h on a gateway). The backend now watches the
  configured adapter over BlueZ D-Bus (`InterfacesRemoved`, `Powered=false`,
  `Discovering=false` in active mode). If one of these happens without the
  forwarder stopping the scan itself, it logs `BLE scan lost (<reason>)`,
  flushes the buffer and exits with code 1, so systemd restarts it. A 10 s
  deadline force-exits if shutdown hangs. Stopping bleak on a dead adapter now
  ignores `org.bluez.Error.*` and is capped at 5 s.

### Added
- **Pluggable scan backends** via the `scan_backend` config key (`bluez` /
  `hci_coded` / `auto`, default `auto`):
  - `hci_coded` — a raw HCI-User-Channel scanner that scans **LE Coded PHY only**
    (`Scanning_PHYs=0x04`), for Nordic SoftDevice-Controller firmware that cannot
    scan 1M+Coded together (which the Linux kernel always requests). It brings the
    adapter down via the `HCIDEVDOWN` ioctl (no `btmgmt` dependency), binds
    `HCI_CHANNEL_USER`, runs the recv loop in a worker thread, and marshals
    adverts onto the asyncio loop. Validated against an nRF52840 dongle (Nordic
    SDC), receiving the Coded-PHY meter at ~9 reports/s. Configurable via an
    `hci_coded` block (`dev_id`, `scan_type`, `interval`, `window`,
    `random_address`, `power_on_at_shutdown`, `probe_seconds`).
  - `auto` tries `bluez` and falls back to `hci_coded` on the multi-PHY rejection
    pattern.
  - The advert source is the only thing that changes — filtering, buffering, and
    MQTT publishing are identical across backends.
- `duplicate_filtering` config option (default `true`) to suppress duplicate
  advertisement report data at BlueZ, reducing host-ward report volume in active
  scanning.

### Changed
- Refactored the scanner into a `ScanBackend` interface; `BLEMessage` moved to
  `ble_message.py` and the backends live in `scan_backends.py`. `PayloadFilter`
  now filters on the normalized `BLEMessage` (the name whitelist matches the
  advertised name, falling back to the cached name) so all backends are filtered
  identically.

### Removed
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
