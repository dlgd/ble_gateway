#!/usr/bin/env python3
"""
Cloud-Agnostic Bluetooth Gateway
Captures Bluetooth Low Energy (BLE) advertisement packets and publishes them via MQTT.
Supports AWS IoT Core, Azure IoT Hub, HiveMQ, Mosquitto, and any MQTT broker.
"""

__version__ = "1.0.0"

import argparse
import asyncio
import json
import logging
import os
import platform
import signal
import ssl
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Union

from ble_message import BLEMessage
from scan_backends import create_scan_backend

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("Error: paho-mqtt library not installed. Run: pip install paho-mqtt")
    sys.exit(1)


# ANSI color codes for cross-platform colored output
class Colors:
    """ANSI color codes for terminal output."""

    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    RESET = "\033[0m"
    BOLD = "\033[1m"


# Icons with colors for different log levels
ICON_SUCCESS = f"{Colors.GREEN}✓{Colors.RESET}"
ICON_ERROR = f"{Colors.RED}✗{Colors.RESET}"
ICON_WARNING = f"{Colors.YELLOW}⚠{Colors.RESET}"
ICON_INFO = f"{Colors.BLUE}ℹ{Colors.RESET}"
ICON_PUBLISH = (
    f"{Colors.CYAN}{Colors.BOLD}⬆{Colors.RESET}"  # Larger upward arrow for publish
)
ICON_RECEIVE = f"{Colors.CYAN}⬇{Colors.RESET}"  # Downward arrow for receive


# Constants for configuration defaults
DEFAULT_PUBLISH_INTERVAL = 0.0
DEFAULT_MAX_BUFFER_SIZE = 100
DEFAULT_THROTTLE_CONTROL = True
DEFAULT_QOS = 1
DEFAULT_KEEPALIVE = 1200  # MQTT keepalive: 1200 seconds (20 minutes)
DEFAULT_PORT = 8883
DEFAULT_TOPIC = "ble/gateway/data"
DEFAULT_CLIENT_ID_PREFIX = "ble-gateway"
DEFAULT_LOG_LEVEL = "WARNING"

# BLE scanning defaults. Active is the only supported scanning mode.
DEFAULT_SCANNING_MODE = "active"
DEFAULT_DUPLICATE_FILTERING = True

# Connection timeouts
CONNECTION_TIMEOUT_SEC = 10
DISCONNECT_TIMEOUT_SEC = 5
STATS_LOG_INTERVAL_SEC = 10.0
FLUSH_CHECK_INTERVAL_IMMEDIATE = 0.1
FLUSH_CHECK_INTERVAL_BUFFERED = 1.0

# Exit code when the BLE scan is lost (adapter reset/unplugged), so systemd's
# Restart= brings the service back with a fresh scan. If the shutdown that
# follows (final flush, scanner stop, MQTT disconnect) takes longer than the
# deadline, the process is killed outright rather than left alive and blind.
EXIT_SCAN_LOST = 1
SCAN_LOST_EXIT_DEADLINE_SEC = 10.0

# BLE scan backend defaults
DEFAULT_SCAN_BACKEND = "auto"
DEFAULT_HCI_SCAN_TYPE = "passive"
DEFAULT_HCI_INTERVAL = 0x0060
DEFAULT_HCI_WINDOW = 0x0060
DEFAULT_HCI_RANDOM_ADDR = "DE:DE:DE:DE:DE:C0"
DEFAULT_HCI_PROBE_SECONDS = 0.0
VALID_SCAN_BACKENDS = ("bluez", "hci_coded", "auto")

# Validation limits
MAX_CLIENT_ID_LENGTH = 128
MAX_HOSTNAME_LENGTH = 20


class MessageBuffer:
    """
    Buffers BLE messages and flushes based on publish interval or buffer size.

    When publish_interval_sec is 0, messages are sent immediately.
    When non-zero, messages are buffered and sent when:
    - The buffer is full (max_buffer_size), OR
    - The time interval is reached

    With throttle_control enabled, only the last record per device is kept.

    Uses __slots__ for memory efficiency on Raspberry Pi.
    """

    __slots__ = (
        "publish_interval_sec",
        "max_buffer_size",
        "throttle_control",
        "buffer",
        "last_flush_time",
    )

    def __init__(
        self,
        publish_interval_sec: float = DEFAULT_PUBLISH_INTERVAL,
        max_buffer_size: int = DEFAULT_MAX_BUFFER_SIZE,
        throttle_control: bool = DEFAULT_THROTTLE_CONTROL,
    ):
        self.publish_interval_sec = publish_interval_sec
        self.max_buffer_size = max_buffer_size
        self.throttle_control = throttle_control

        # Buffer stores messages by device address if throttle enabled, else list
        self.buffer: Union[Dict[str, BLEMessage], List[BLEMessage]]
        if throttle_control and publish_interval_sec > 0:
            # Keep last record per device (dict keyed by device address)
            self.buffer = {}
        else:
            # Keep all messages (list)
            self.buffer = []

        self.last_flush_time = time.time()

    def add_message(self, message: BLEMessage) -> None:
        """Add a message to the buffer."""
        if self.throttle_control and self.publish_interval_sec > 0:
            # Throttle mode: keep only last record per device
            self.buffer[message.device_address] = message
        else:
            # Non-throttle mode: keep all messages
            self.buffer.append(message)

    def should_flush(self) -> bool:
        """Check if buffer should be flushed."""
        # Immediate mode (interval = 0): always flush
        if self.publish_interval_sec == 0:
            return len(self.buffer) > 0

        # Check if buffer is full
        buffer_size = len(self.buffer)
        if buffer_size >= self.max_buffer_size:
            return True

        # Check if time interval reached
        current_time = time.time()
        if current_time - self.last_flush_time >= self.publish_interval_sec:
            return buffer_size > 0

        return False

    def get_messages(self) -> List[BLEMessage]:
        """Get all buffered messages and clear the buffer."""
        if self.throttle_control and self.publish_interval_sec > 0:
            # Return dict values as list
            messages = list(self.buffer.values())
            self.buffer = {}
        else:
            # Return list
            messages = self.buffer.copy()
            self.buffer = []

        self.last_flush_time = time.time()
        return messages

    def size(self) -> int:
        """Get current buffer size."""
        return len(self.buffer)


class PayloadFilter:
    """Filters BLE devices based on whitelist criteria.

    Uses __slots__ for memory efficiency on Raspberry Pi.
    """

    __slots__ = (
        "mac_whitelist",
        "name_whitelist",
        "manufacturer_id_whitelist",
        "service_uuid_whitelist",
    )

    def __init__(
        self,
        mac_whitelist: Optional[Set[str]] = None,
        name_whitelist: Optional[Set[str]] = None,
        manufacturer_id_whitelist: Optional[Set[int]] = None,
        service_uuid_whitelist: Optional[Set[str]] = None,
    ):
        self.mac_whitelist = mac_whitelist
        self.name_whitelist = name_whitelist
        self.manufacturer_id_whitelist = manufacturer_id_whitelist
        self.service_uuid_whitelist = service_uuid_whitelist

    def should_accept(self, msg: BLEMessage) -> bool:
        """Check if a normalized advert matches any whitelist criteria.

        Operates on a backend-agnostic ``BLEMessage`` so both the BlueZ and the
        raw-HCI scan backends are filtered identically. Note the name check uses
        ``msg.device_name`` (the name parsed from this advertisement, falling
        back to the cached name) — the same name used for GPRP reconstruction
        and V3 decryption.
        """
        # If no whitelists configured, accept all
        if not any(
            [
                self.mac_whitelist,
                self.name_whitelist,
                self.manufacturer_id_whitelist,
                self.service_uuid_whitelist,
            ]
        ):
            return True

        # Check MAC address
        if self.mac_whitelist and msg.device_address.upper() in self.mac_whitelist:
            return True

        # Check device name
        if (
            self.name_whitelist
            and msg.device_name
            and msg.device_name in self.name_whitelist
        ):
            return True

        # Check manufacturer IDs
        if self.manufacturer_id_whitelist and msg.manufacturer_data:
            if any(
                mid in self.manufacturer_id_whitelist
                for mid in msg.manufacturer_data.keys()
            ):
                return True

        # Check service UUIDs
        if self.service_uuid_whitelist and msg.service_uuids:
            if any(
                uuid in self.service_uuid_whitelist for uuid in msg.service_uuids
            ):
                return True

        return False


class MQTTPublisher:
    """Handles MQTT connection and publishing using paho-mqtt (cloud-agnostic)."""

    @staticmethod
    def _validate_cert_file(file_path: str, file_type: str) -> None:
        """Validate that a certificate file exists and is not empty."""
        # Support environment variable expansion
        expanded_path = os.path.expandvars(file_path)
        cert_file = Path(expanded_path)
        if not cert_file.exists():
            raise FileNotFoundError(f"{file_type} file not found: {expanded_path}")
        if cert_file.stat().st_size == 0:
            raise ValueError(f"{file_type} file is empty: {expanded_path}")

    def __init__(
        self,
        broker: str,
        port: int,
        client_id: str,
        topic: str,
        logger: logging.Logger,
        auth_type: str = "mtls",
        tls_config: Optional[Dict] = None,
        credentials: Optional[Dict] = None,
        qos: int = DEFAULT_QOS,
        keepalive: int = DEFAULT_KEEPALIVE,
    ):
        self.broker = broker
        self.port = port
        self.client_id = client_id
        self.topic = topic
        self.logger = logger
        self.qos = qos
        self.keepalive = keepalive
        self.auth_type = auth_type

        self.connected = False
        self.client = None
        self.connection_event = asyncio.Event()

        # Delivery accounting. paho's synchronous publish() return code only says
        # the message was *queued*, so confirmed deliveries are counted in
        # _on_publish (broker PUBACK) instead, and messages queued while offline
        # are tracked separately rather than logged as publish errors.
        self.messages_delivered = 0
        self.messages_queued_offline = 0
        # True while the "broker offline" warning is already logged for the
        # current outage, so one outage logs one warning, not one per message.
        self._offline_warned = False

        # Configure authentication
        if auth_type == "mtls":
            self._configure_mtls(tls_config or {})
        elif auth_type == "userpass":
            self._configure_userpass(credentials or {})
        elif auth_type == "none":
            self.logger.info("No authentication configured (insecure)")
        else:
            raise ValueError(f"Unsupported auth_type: {auth_type}")

    def _configure_mtls(self, tls_config: Dict) -> None:
        """Configure mutual TLS authentication."""
        ca_certs = tls_config.get("ca_certs")
        certfile = tls_config.get("certfile")
        keyfile = tls_config.get("keyfile")

        if not all([ca_certs, certfile, keyfile]):
            raise ValueError("mtls auth requires ca_certs, certfile, and keyfile")

        # Validate certificate files
        self._validate_cert_file(ca_certs, "CA certificate")
        self._validate_cert_file(certfile, "Client certificate")
        self._validate_cert_file(keyfile, "Private key")

        # Expand environment variables and store paths
        self.ca_filepath = os.path.expandvars(ca_certs)
        self.cert_filepath = os.path.expandvars(certfile)
        self.key_filepath = os.path.expandvars(keyfile)

        self.logger.info("Configured mTLS authentication")

    def _configure_userpass(self, credentials: Dict) -> None:
        """Configure username/password authentication."""
        self.username = credentials.get("username")
        self.password = credentials.get("password")

        if not self.username:
            raise ValueError("userpass auth requires username")

        self.logger.info(
            f"Configured username/password authentication for user: {self.username}"
        )

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        """Callback when connection is established."""
        if rc == 0:
            self.connected = True
            self.connection_event.set()
            self.logger.info(
                f"{ICON_SUCCESS} Successfully connected to MQTT broker: {self.broker}:{self.port}"
            )
        else:
            self.connected = False
            # Under CallbackAPIVersion.VERSION2 rc is a ReasonCode with MQTT5-style
            # values (e.g. 135 = Not authorized) even for v3.1.1 brokers, so the
            # old 1..5 CONNACK table mislabelled real failures. ReasonCode.__str__
            # already yields a human-readable name.
            self.logger.error(f"{ICON_ERROR} Connection failed: {rc}")

    def _on_disconnect(self, client, userdata, flags, rc, properties=None):
        """Callback when connection is lost."""
        self.connected = False
        self.connection_event.clear()

        # In paho-mqtt v2.0+, rc is a ReasonCode object; in v1.x it's an int
        # Convert to int for comparison
        try:
            rc_value = int(rc) if hasattr(rc, "__int__") else rc
        except (ValueError, TypeError):
            rc_value = -1

        if rc_value != 0:
            # Get human-readable error message
            rc_str = str(rc) if hasattr(rc, "__str__") else f"code {rc_value}"
            self.logger.warning(
                f"{ICON_WARNING} Unexpected disconnection (rc={rc_str}), will auto-reconnect"
            )
        else:
            self.logger.info("Disconnected from MQTT broker")

    def _on_publish(self, client, userdata, mid, rc=None, properties=None):
        """Callback when the broker confirms delivery (PUBACK for QoS 1)."""
        self.messages_delivered += 1
        self.logger.debug(f"Message delivery confirmed (mid={mid})")

    async def connect(self) -> bool:
        """Establish connection to MQTT broker."""
        try:
            self.logger.info(f"Connecting to MQTT broker: {self.broker}:{self.port}")

            # Create MQTT client. This project requires paho-mqtt >= 2.1 (see
            # pyproject.toml / requirements.txt), so use the VERSION2 callback API
            # directly — the previous v1 fallback could never work: paho 1.x has
            # no CallbackAPIVersion attribute (raising AttributeError, which the
            # fallback didn't catch) and the v2 callback signatures used here are
            # incompatible with v1 anyway.
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=self.client_id,
                clean_session=True,
            )

            # Set callbacks
            self.client.on_connect = self._on_connect
            self.client.on_disconnect = self._on_disconnect
            self.client.on_publish = self._on_publish

            # Configure authentication
            if self.auth_type == "mtls":
                self.client.tls_set(
                    ca_certs=self.ca_filepath,
                    certfile=self.cert_filepath,
                    keyfile=self.key_filepath,
                    tls_version=ssl.PROTOCOL_TLSv1_2,
                )
            elif self.auth_type == "userpass":
                self.client.username_pw_set(self.username, self.password)
                if self.port == 8883:
                    # Use TLS for secure connection
                    self.client.tls_set(tls_version=ssl.PROTOCOL_TLSv1_2)

            # Set keep-alive
            self.client._keepalive = self.keepalive

            # Connect (non-blocking)
            self.client.connect_async(self.broker, self.port, keepalive=self.keepalive)
            self.client.loop_start()

            # Wait for connection with timeout
            try:
                await asyncio.wait_for(
                    self.connection_event.wait(), timeout=CONNECTION_TIMEOUT_SEC
                )
                return True
            except asyncio.TimeoutError:
                self.logger.error(
                    f"{ICON_ERROR} Connection timeout after {CONNECTION_TIMEOUT_SEC}s"
                )
                return False

        except Exception as e:
            self.logger.error(f"{ICON_ERROR} Failed to connect to MQTT broker: {e}")
            return False

    def publish(self, message: str) -> bool:
        """Publish message to MQTT topic."""
        try:
            if not self.client:
                self.logger.warning(f"{ICON_WARNING} No MQTT client, cannot publish")
                return False

            # Publish message (will queue if disconnected)
            result = self.client.publish(
                topic=self.topic, payload=message, qos=self.qos, retain=False
            )

            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                self._offline_warned = False
                self.logger.debug(
                    f"MQTT publish queued - Topic: {self.topic}, "
                    f"QoS: {self.qos}, "
                    f"Payload length: {len(message)} bytes"
                )
                return True
            elif result.rc == mqtt.MQTT_ERR_NO_CONN:
                # Not an error: paho queues the message and redelivers it on
                # reconnect. Counting this as a failure falsely suggests data
                # loss during a transient broker outage.
                self.messages_queued_offline += 1
                if not self._offline_warned:
                    self._offline_warned = True
                    self.logger.warning(
                        f"{ICON_WARNING} Broker offline; messages queued for "
                        "redelivery on reconnect"
                    )
                return True
            else:
                self.logger.error(f"{ICON_ERROR} Failed to publish: {result.rc}")
                return False

        except Exception as e:
            self.logger.error(f"{ICON_ERROR} Failed to publish message: {e}")
            return False

    def disconnect(self) -> None:
        """Disconnect from MQTT broker."""
        if self.client:
            try:
                self.logger.info("Disconnecting from MQTT broker")
                self.client.disconnect()
                self.client.loop_stop()
                self.connected = False
            except Exception as e:
                self.logger.error(f"{ICON_ERROR} Error during disconnect: {e}")


def get_gateway_mac_address() -> str:
    """Get the MAC address of the gateway device.

    Returns:
        MAC address as uppercase hex string without separators (12 characters)
    """
    try:
        # Get MAC address from the node's UUID
        mac = uuid.getnode()
        # Convert to hex string with leading zeros (48 bits = 12 hex chars)
        mac_hex = f"{mac:012x}".upper()
        return mac_hex
    except Exception:
        # Fallback to all zeros if unable to get MAC
        return "000000000000"


def generate_default_client_id() -> str:
    """Generate a default MQTT client ID from hostname and MAC address.

    Format: ble-gateway-{hostname}-{last_6_of_mac}
    The hostname is sanitized to lowercase alphanumeric and hyphens, truncated
    to MAX_HOSTNAME_LENGTH characters.
    """
    hostname = platform.node() or "unknown"
    sanitized = "".join(c if c.isalnum() else "-" for c in hostname.lower())
    sanitized = sanitized.strip("-")[:MAX_HOSTNAME_LENGTH] or "unknown"
    mac_suffix = get_gateway_mac_address()[-6:]
    return f"{DEFAULT_CLIENT_ID_PREFIX}-{sanitized}-{mac_suffix}"


class BluetoothGateway:
    """Main Bluetooth Gateway application."""

    @staticmethod
    def _parse_manufacturer_ids(manufacturer_ids: list) -> Optional[Set[int]]:
        """
        Parse manufacturer IDs from config, supporting both decimal and hexadecimal formats.

        Args:
            manufacturer_ids: List of manufacturer IDs (can be int or hex string like "0x004C")

        Returns:
            Set of integer manufacturer IDs, or None if empty
        """
        if not manufacturer_ids:
            return None

        parsed_ids = set()
        for mid in manufacturer_ids:
            if isinstance(mid, str):
                # Parse hex string (e.g., "0x004C" or "004C")
                try:
                    parsed_ids.add(int(mid, 16))
                except ValueError:
                    raise ValueError(
                        f"Invalid manufacturer ID format: {mid}. Use decimal (76) or hex ('0x004C')"
                    )
            elif isinstance(mid, int):
                # Already an integer
                parsed_ids.add(mid)
            else:
                raise ValueError(
                    f"Invalid manufacturer ID type: {type(mid)}. Expected int or hex string"
                )

        return parsed_ids

    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.logger = logger

        # Gateway MAC address for GPRP format
        # If not configured, use the actual MAC address of this device
        configured_mac = config.get("gateway_mac")
        if configured_mac:
            self.gateway_mac = configured_mac.replace(":", "").upper()
            self.logger.debug(f"Using configured gateway MAC: {self.gateway_mac}")
        else:
            self.gateway_mac = get_gateway_mac_address()
            self.logger.info(
                f"{ICON_INFO} Using device MAC address as gateway MAC: {self.gateway_mac}"
            )

        # Initialize message buffer with publish interval and throttle control
        self.message_buffer = MessageBuffer(
            publish_interval_sec=config.get(
                "publish_interval_sec", DEFAULT_PUBLISH_INTERVAL
            ),
            max_buffer_size=config.get("max_buffer_size", DEFAULT_MAX_BUFFER_SIZE),
            throttle_control=config.get("throttle_control", DEFAULT_THROTTLE_CONTROL),
        )

        # Build payload filter
        self.payload_filter = PayloadFilter(
            mac_whitelist=set(map(str.upper, config.get("mac_whitelist", []))) or None,
            name_whitelist=set(config.get("name_whitelist", [])) or None,
            manufacturer_id_whitelist=self._parse_manufacturer_ids(
                config.get("manufacturer_id_whitelist", [])
            ),
            service_uuid_whitelist=set(config.get("service_uuid_whitelist", []))
            or None,
        )

        # Initialize MQTT publisher
        mqtt_config = config.get("mqtt", {})

        # Extract MQTT settings
        broker = mqtt_config.get("broker")
        port = mqtt_config.get("port", DEFAULT_PORT)

        # Client ID: use configured value or generate from hostname + MAC suffix
        client_id = mqtt_config.get("client_id") or generate_default_client_id()
        logger.info(f"Using client_id: {client_id}")

        self.topic = mqtt_config.get("topic", DEFAULT_TOPIC)
        auth_type = mqtt_config.get("auth_type", "mtls")
        qos = mqtt_config.get("qos", DEFAULT_QOS)
        keepalive = mqtt_config.get("keepalive", DEFAULT_KEEPALIVE)

        # Build TLS config for mTLS
        tls_config = None
        if auth_type == "mtls":
            tls_config = {
                "ca_certs": mqtt_config.get("root_ca_path"),
                "certfile": mqtt_config.get("cert_path"),
                "keyfile": mqtt_config.get("key_path"),
            }

        # Build credentials for userpass/token
        credentials = mqtt_config.get("credentials")

        self.publisher = MQTTPublisher(
            broker=broker,
            port=port,
            client_id=client_id,
            topic=self.topic,
            logger=logger,
            auth_type=auth_type,
            tls_config=tls_config,
            credentials=credentials,
            qos=qos,
            keepalive=keepalive,
        )

        self.running = False
        # Set when the scan dies under us; run() then returns and main() exits
        # non-zero so systemd restarts the service.
        self.scan_lost_reason: Optional[str] = None
        self._exit_deadline: Optional[threading.Timer] = None
        self.stats = {
            "devices_seen": 0,
            "messages_filtered": 0,
            "messages_buffered": 0,
            "messages_published": 0,
            "publish_errors": 0,
            "buffer_flushes": 0,
        }

        # Signal handlers for graceful shutdown
        self._setup_signal_handlers()

    def _setup_signal_handlers(self):
        """Setup signal handlers for graceful shutdown."""

        def signal_handler(signum, frame):
            self.logger.info(f"Received signal {signum}, shutting down gracefully...")
            self.running = False

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

    def _on_scan_lost(self, reason: str) -> None:
        """Scan backend callback: the BLE scan died without us stopping it."""
        if not self.running or self.scan_lost_reason is not None:
            return  # intentional shutdown already under way
        self.scan_lost_reason = reason
        self.logger.error(
            f"{ICON_ERROR} BLE scan lost ({reason}): exiting so systemd restarts the service"
        )
        self.running = False

        def _force_exit():
            self.logger.error(
                f"{ICON_ERROR} Shutdown took over {SCAN_LOST_EXIT_DEADLINE_SEC:.0f}s "
                "after scan loss; forcing exit"
            )
            os._exit(EXIT_SCAN_LOST)

        self._exit_deadline = threading.Timer(SCAN_LOST_EXIT_DEADLINE_SEC, _force_exit)
        self._exit_deadline.daemon = True
        self._exit_deadline.start()

    def _handle_advert(self, msg: BLEMessage) -> None:
        """Shared sink for normalized adverts from any scan backend.

        Applies whitelist filtering, then buffers the message. This method must
        only ever run on the asyncio event-loop thread: the BlueZ backend calls
        it directly from bleak's callback (already on the loop), and the raw-HCI
        backend marshals into it via ``loop.call_soon_threadsafe`` so the
        ``MessageBuffer`` and stats stay single-threaded.
        """
        # Apply payload filter first
        if not self.payload_filter.should_accept(msg):
            self.stats["messages_filtered"] += 1
            self.logger.debug(
                f"Filtered device: {msg.device_address} ({msg.device_name}) - not in whitelist"
            )
            return

        self.stats["devices_seen"] += 1

        try:
            self.message_buffer.add_message(msg)
            self.stats["messages_buffered"] += 1

            # Debug log with full message details. Guard on the effective level
            # so the hex formatting is skipped entirely in the common (non-DEBUG)
            # case — this is the per-advert hot path on a 1GB Pi.
            if self.logger.isEnabledFor(logging.DEBUG):
                mfg_data_str = {
                    k: v.hex() for k, v in msg.manufacturer_data.items()
                }
                svc_data_str = {k: v.hex() for k, v in msg.service_data.items()}
                self.logger.debug(
                    f"{ICON_RECEIVE} BLE message received - Device: {msg.device_address} ({msg.device_name}), "
                    f"RSSI: {msg.rssi} dBm, "
                    f"Manufacturer Data: {mfg_data_str}, "
                    f"Service UUIDs: {msg.service_uuids}, "
                    f"Service Data: {svc_data_str}, "
                    f"TX Power: {msg.tx_power}, "
                    f"Buffer size: {self.message_buffer.size()}"
                )

        except Exception as e:
            self.logger.error(
                f"{ICON_ERROR} Error processing device {msg.device_address}: {e}"
            )

    def _flush_buffer(self) -> None:
        """Flush buffered messages to MQTT broker."""
        if not self.message_buffer.should_flush():
            return

        messages = self.message_buffer.get_messages()
        if not messages:
            return

        self.stats["buffer_flushes"] += 1

        # Log flush event
        self.logger.info(
            f"{ICON_INFO} Flushing buffer: {len(messages)} message(s) "
            f"[Publish interval: {self.message_buffer.publish_interval_sec}s, "
            f"Throttle: {self.message_buffer.throttle_control}]"
        )

        # Publish each message in GPRP format
        for ble_message in messages:
            try:
                json_payload = ble_message.to_gprp_format(
                    gateway_mac=self.gateway_mac, topic=self.topic
                )

                # Debug log: show message being published
                self.logger.debug(
                    f"{ICON_PUBLISH} Publishing to MQTT - Device: {ble_message.device_address}, "
                    f"Topic: {self.topic}, "
                    f"Payload: {json_payload}"
                )

                if self.publisher.publish(json_payload):
                    self.stats["messages_published"] += 1
                    self.logger.debug(
                        f"{ICON_SUCCESS} Successfully published message for device {ble_message.device_address}"
                    )
                else:
                    self.stats["publish_errors"] += 1
                    self.logger.debug(
                        f"{ICON_ERROR} Failed to publish message for device {ble_message.device_address}"
                    )
            except Exception as e:
                self.logger.error(f"{ICON_ERROR} Error publishing message: {e}")
                self.stats["publish_errors"] += 1

    async def run(self):
        """Run the gateway scanning loop."""
        self.logger.info("Starting Bluetooth Gateway")
        self.logger.info(
            f"Publish interval: {self.message_buffer.publish_interval_sec}s "
            f"(0=immediate, >0=buffered)"
        )
        self.logger.info(f"Throttle control: {self.message_buffer.throttle_control}")
        self.logger.info(f"Max buffer size: {self.message_buffer.max_buffer_size}")

        # Connect to MQTT broker
        if not await self.publisher.connect():
            self.logger.error(
                f"{ICON_ERROR} Failed to connect to MQTT broker. Exiting."
            )
            return

        self.running = True
        self._loop = asyncio.get_running_loop()
        backend = None

        try:
            # Build the configured scan source. Backends normalize every advert
            # into a BLEMessage and feed it to self._handle_advert, so the
            # filter/buffer/publish pipeline below is identical regardless of
            # which backend (bluez / hci_coded / auto) is in use.
            backend = create_scan_backend(
                self.config,
                self._handle_advert,
                self.logger,
                loop=self._loop,
                on_scan_lost=self._on_scan_lost,
            )
            self.scan_backend = backend

            self.logger.info("Starting continuous BLE scanning...")
            await backend.start()

            # Use a reasonable sleep interval for stats logging
            last_stats_time = time.time()

            # Determine flush check interval
            # If immediate mode (interval=0), check frequently for low latency
            # Otherwise, check every second (reasonable for buffered mode)
            flush_check_interval = (
                FLUSH_CHECK_INTERVAL_IMMEDIATE
                if self.message_buffer.publish_interval_sec == 0
                else FLUSH_CHECK_INTERVAL_BUFFERED
            )

            while self.running:
                # Flush buffer if needed
                self._flush_buffer()

                # Sleep for flush check interval
                await asyncio.sleep(flush_check_interval)

                # Only log stats periodically to reduce overhead
                current_time = time.time()
                if current_time - last_stats_time >= STATS_LOG_INTERVAL_SEC:
                    self.logger.debug(
                        f"Stats - Seen: {self.stats['devices_seen']}, "
                        f"Filtered: {self.stats['messages_filtered']}, "
                        f"Buffered: {self.stats['messages_buffered']}, "
                        f"Published: {self.stats['messages_published']}, "
                        f"Flushes: {self.stats['buffer_flushes']}, "
                        f"Errors: {self.stats['publish_errors']}, "
                        f"Current buffer: {self.message_buffer.size()}"
                    )
                    last_stats_time = current_time

        except KeyboardInterrupt:
            self.logger.info(f"{ICON_INFO} Received shutdown signal")
        except Exception as e:
            self.logger.error(
                f"{ICON_ERROR} Error in scanning loop: {e}", exc_info=True
            )
        finally:
            # Flush any remaining messages before shutdown
            self.logger.info("Flushing remaining messages before shutdown...")
            messages = self.message_buffer.get_messages()
            for ble_message in messages:
                try:
                    # Use the SAME GPRP envelope as the normal publish path — the
                    # raw to_json() schema is not understood by the GPRP consumer,
                    # so shutdown-buffered records were silently lost/misprocessed.
                    json_payload = ble_message.to_gprp_format(
                        gateway_mac=self.gateway_mac, topic=self.topic
                    )
                    self.publisher.publish(json_payload)
                except Exception as e:
                    self.logger.error(f"{ICON_ERROR} Error flushing message: {e}")

            if backend:
                await backend.stop()
            self.publisher.disconnect()
            self.logger.info("Gateway stopped")
            self.logger.info(f"Final stats: {self.stats}")
            self.logger.info(
                f"MQTT delivery: confirmed={self.publisher.messages_delivered}, "
                f"queued_while_offline={self.publisher.messages_queued_offline}"
            )
            if self._exit_deadline is not None:
                self._exit_deadline.cancel()


def _normalize_mac(entry) -> str:
    """Canonicalize a MAC whitelist entry to colon-separated uppercase.

    Accepts ``AA:BB:CC:DD:EE:FF``, ``aabbccddeeff`` or ``AA-BB-...`` forms so a
    user's formatting/case doesn't silently drop the device (msg.device_address
    is compared uppercased with colons).
    """
    raw = str(entry).replace(":", "").replace("-", "").strip()
    if len(raw) != 12 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        raise ValueError(f"Invalid MAC address in mac_whitelist: {entry!r}")
    raw = raw.upper()
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2))


def _normalize_service_uuid(entry) -> str:
    """Canonicalize a service-UUID whitelist entry to bleak's lowercase form.

    Both scan backends emit lowercase canonical 128-bit UUID strings, so entries
    must be lowercased (and 16-/32-bit short forms expanded to Base-UUID form)
    or they never match.
    """
    raw = str(entry).replace("-", "").strip().lower()
    if len(raw) in (4, 8):  # 16-/32-bit short form -> Base UUID
        raw = raw.zfill(8) + "00001000800000805f9b34fb"
    if len(raw) != 32 or any(c not in "0123456789abcdef" for c in raw):
        raise ValueError(f"Invalid service UUID in service_uuid_whitelist: {entry!r}")
    return f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


def load_config(config_path: str) -> dict:
    """Load and validate configuration from JSON file."""
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError as e:
        raise FileNotFoundError(f"Configuration file not found: {config_path}") from e
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in configuration file: {e}") from e

    # Validate configuration values
    if "publish_interval_sec" in config:
        interval = config["publish_interval_sec"]
        if not isinstance(interval, (int, float)) or interval < 0:
            raise ValueError(
                f"publish_interval_sec must be a non-negative number, got: {interval}"
            )

    if "max_buffer_size" in config:
        size = config["max_buffer_size"]
        if not isinstance(size, int) or size < 1:
            raise ValueError(f"max_buffer_size must be a positive integer, got: {size}")

    if "throttle_control" in config:
        if not isinstance(config["throttle_control"], bool):
            raise ValueError(
                f"throttle_control must be a boolean, got: {config['throttle_control']}"
            )

    # Validate scanning mode. Only active is supported; coerce passive for back-compat.
    if "scanning_mode" in config:
        mode = config["scanning_mode"]
        if mode == "passive":
            logging.getLogger("BLEGateway").warning(
                "scanning_mode 'passive' is no longer supported; using active — "
                "the target advertises via extended advertising which passive cannot receive"
            )
            config["scanning_mode"] = "active"
        elif mode != "active":
            raise ValueError(f"scanning_mode must be 'active', got: {mode}")

    if "duplicate_filtering" in config:
        if not isinstance(config["duplicate_filtering"], bool):
            raise ValueError(
                f"duplicate_filtering must be a boolean, got: {config['duplicate_filtering']}"
            )

    # Validate scan backend selection.
    if "scan_backend" in config:
        backend = config["scan_backend"]
        if backend not in VALID_SCAN_BACKENDS:
            raise ValueError(
                f"scan_backend must be one of {VALID_SCAN_BACKENDS}, got: {backend}"
            )

    # Validate raw-HCI Coded-PHY backend settings (all optional).
    if "hci_coded" in config:
        hci = config["hci_coded"]
        if not isinstance(hci, dict):
            raise ValueError(f"hci_coded must be an object, got: {type(hci).__name__}")
        if "dev_id" in hci and (not isinstance(hci["dev_id"], int) or hci["dev_id"] < 0):
            raise ValueError(
                f"hci_coded.dev_id must be a non-negative integer, got: {hci['dev_id']}"
            )
        if "scan_type" in hci and hci["scan_type"] not in ("active", "passive"):
            raise ValueError(
                f"hci_coded.scan_type must be 'active' or 'passive', got: {hci['scan_type']}"
            )
        if "phy" in hci and str(hci["phy"]).lower() not in ("1m", "coded"):
            raise ValueError(
                f"hci_coded.phy must be '1m' or 'coded', got: {hci['phy']}"
            )
        for key in ("interval", "window"):
            if key in hci and (not isinstance(hci[key], int) or not 0 < hci[key] <= 0xFFFF):
                raise ValueError(
                    f"hci_coded.{key} must be an integer in 1..65535, got: {hci.get(key)}"
                )
        if "interval" in hci and "window" in hci and hci["window"] > hci["interval"]:
            raise ValueError(
                f"hci_coded.window ({hci['window']}) must be <= interval ({hci['interval']})"
            )
        if "random_address" in hci:
            addr = hci["random_address"]
            parts = addr.split(":") if isinstance(addr, str) else []
            if len(parts) != 6 or any(len(p) != 2 for p in parts):
                raise ValueError(
                    f"hci_coded.random_address must be 'XX:XX:XX:XX:XX:XX', got: {addr}"
                )
            try:
                # Validate every octet is hex, not just the first — otherwise a
                # bad octet like 'ZZ' only blows up later in _random_addr_le()
                # during scan startup.
                octets = [int(p, 16) for p in parts]
                msb = octets[0]
            except ValueError as e:
                raise ValueError(
                    f"hci_coded.random_address has invalid hex: {addr}"
                ) from e
            # Static random address: the two most-significant bits must be 0b11,
            # else the controller rejects LE Set Random Address / scan enable.
            if (msb & 0xC0) != 0xC0:
                raise ValueError(
                    "hci_coded.random_address must be a static random address "
                    f"(top two bits of the first octet set to 1), got: {addr}"
                )
        if "power_on_at_shutdown" in hci and not isinstance(
            hci["power_on_at_shutdown"], bool
        ):
            raise ValueError(
                "hci_coded.power_on_at_shutdown must be a boolean, got: "
                f"{hci['power_on_at_shutdown']}"
            )
        probe = hci.get("probe_seconds")
        if "probe_seconds" in hci and (
            not isinstance(probe, (int, float)) or probe < 0
        ):
            raise ValueError(
                f"hci_coded.probe_seconds must be a non-negative number, got: {probe}"
            )

    # Normalize whitelist entries so formatting/case differences don't silently
    # drop wanted devices (and so the same normalized values reach both the
    # software PayloadFilter and bleak's hardware filter).
    if "mac_whitelist" in config:
        config["mac_whitelist"] = [_normalize_mac(m) for m in config["mac_whitelist"]]
    if "service_uuid_whitelist" in config:
        config["service_uuid_whitelist"] = [
            _normalize_service_uuid(u) for u in config["service_uuid_whitelist"]
        ]

    # or_patterns was used by the removed passive scanning mode. Warn and ignore.
    if "or_patterns" in config:
        logging.getLogger("BLEGateway").warning(
            "Config key 'or_patterns' is no longer used (passive scanning has been "
            "removed); the key is ignored"
        )

    # Validate MQTT configuration
    mqtt_config = config.get("mqtt")
    if not mqtt_config:
        raise ValueError("Configuration must include 'mqtt' section")

    # Validate required MQTT fields
    if "broker" not in mqtt_config:
        raise ValueError("MQTT configuration must include 'broker'")

    # Validate topic format
    topic = mqtt_config.get("topic", DEFAULT_TOPIC)
    if not topic or not isinstance(topic, str):
        raise ValueError(f"MQTT topic must be a non-empty string, got: {topic}")

    # Validate client_id format (only when explicitly provided; default is generated at runtime)
    if "client_id" in mqtt_config:
        client_id = mqtt_config["client_id"]
        if not client_id or not isinstance(client_id, str):
            raise ValueError(
                f"MQTT client_id must be a non-empty string, got: {client_id}"
            )
        if len(client_id) > MAX_CLIENT_ID_LENGTH:
            raise ValueError(
                f"MQTT client_id too long (max {MAX_CLIENT_ID_LENGTH} chars): {len(client_id)} chars"
            )

    return config


def setup_logging(log_level: str = "WARNING") -> logging.Logger:
    """Configure logging with appropriate level.

    Args:
        log_level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)

    Returns:
        Configured logger instance
    """
    logger = logging.getLogger("BLEGateway")

    # Convert string to logging level
    numeric_level = getattr(logging, log_level.upper(), logging.WARNING)
    logger.setLevel(numeric_level)

    # Console handler with formatting
    handler = logging.StreamHandler()
    handler.setLevel(numeric_level)

    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)

    logger.addHandler(handler)

    return logger


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Bluetooth Gateway for MQTT",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run with default config file (WARNING level)
  %(prog)s -c config.json

  # Run with INFO level logging
  %(prog)s -c config.json --log-level INFO

  # Run with DEBUG level logging
  %(prog)s -c config.json --log-level DEBUG

Configuration file format: See config.example.json
        """,
    )

    parser.add_argument(
        "-c", "--config", required=True, help="Path to configuration JSON file"
    )

    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=DEFAULT_LOG_LEVEL,
        help=f"Set logging level (default: {DEFAULT_LOG_LEVEL})",
    )

    parser.add_argument(
        "--publish-interval",
        type=float,
        help="Override publish interval in seconds (0=immediate, >0=buffered)",
    )

    parser.add_argument(
        "--no-throttle",
        action="store_true",
        help="Disable throttle control (keep all records instead of last per device)",
    )

    parser.add_argument("--buffer-size", type=int, help="Override maximum buffer size")

    args = parser.parse_args()

    # Setup logging
    logger = setup_logging(log_level=args.log_level)

    try:
        # Load configuration
        logger.info(f"Loading configuration from: {args.config}")
        config = load_config(args.config)

        # Apply command-line overrides
        if args.publish_interval is not None:
            config["publish_interval_sec"] = args.publish_interval
        if args.no_throttle:
            config["throttle_control"] = False
        if args.buffer_size:
            config["max_buffer_size"] = args.buffer_size

        # Create and run gateway
        gateway = BluetoothGateway(config, logger)

        # Run async event loop
        import asyncio

        asyncio.run(gateway.run())

    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=(args.log_level == "DEBUG"))
        sys.exit(1)

    if gateway.scan_lost_reason is not None:
        sys.exit(EXIT_SCAN_LOST)


if __name__ == "__main__":
    main()
