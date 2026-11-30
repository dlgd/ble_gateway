"""Builders for on-air AD structures used in tests."""

import struct
import uuid as uuidlib


def ad_struct(ad_type: int, payload: bytes) -> bytes:
    """Build one length-prefixed AD structure."""
    return bytes([1 + len(payload), ad_type]) + payload


def ad_name(name: str) -> bytes:
    return ad_struct(0x09, name.encode("utf-8"))


def ad_uuid128(uuid_str: str) -> bytes:
    """Complete-list-of-128-bit-UUIDs AD structure (little-endian on wire)."""
    raw = uuidlib.UUID(uuid_str).bytes  # big-endian
    return ad_struct(0x06, raw[::-1])


def ad_manufacturer(company_id: int, data: bytes) -> bytes:
    return ad_struct(0xFF, struct.pack("<H", company_id) + data)


def ad_service_data16(uuid16: int, data: bytes) -> bytes:
    return ad_struct(0x16, struct.pack("<H", uuid16) + data)


def ad_tx_power(dbm: int) -> bytes:
    return ad_struct(0x0A, struct.pack("<b", dbm))

