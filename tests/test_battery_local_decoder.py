"""Battery: frame decoder, exhaustive and fuzzed (format from docs/LOCAL_DATA.md)."""

from __future__ import annotations

import random

import pytest
from custom_components.ambientika_ventilation.local.decoder import (
    RejectReason,
    decode_frame,
)
from custom_components.ambientika_ventilation.local.models import (
    UDP_BASE_PORT,
    UDP_SOURCE_BASE_PORT,
    Coupling,
    Direction,
    LocalSpeed,
    UdpFrame,
)

from .battery_local_helpers import HOST, HOUSE, frame_bytes, iterations

COUPLINGS = {0: Coupling.IDLE, 2: Coupling.OPPOSITE, 3: Coupling.SAME}
DIRECTIONS = {
    0: Direction.STOPPED,
    1: Direction.EXHAUST,
    2: Direction.INTAKE,
    3: Direction.UNKNOWN,
}
SPEEDS = {
    0: LocalSpeed.NIGHT,
    1: LocalSpeed.LOW,
    2: LocalSpeed.MEDIUM,
    3: LocalSpeed.HIGH,
}


def decode(data: bytes, zone: int = 1, host: str = HOST) -> UdpFrame | RejectReason:
    return decode_frame(data, (host, UDP_SOURCE_BASE_PORT + zone), UDP_BASE_PORT + zone)


def test_every_state_byte_in_every_zone_decodes_per_the_documented_layout() -> None:
    """256 state bytes x 16 zones: M = coupling, bits 3-2 direction, bits 1-0 stage."""
    for zone in range(16):
        for state in range(256):
            result = decode(frame_bytes(zone, state), zone)
            assert isinstance(result, UdpFrame), (zone, state)
            assert result.zone_index == zone
            assert result.state_raw == state
            assert result.coupling_raw == state >> 4
            assert result.coupling is COUPLINGS.get(state >> 4, Coupling.UNKNOWN)
            assert result.direction is DIRECTIONS[(state >> 2) & 3]
            assert result.speed is SPEEDS[state & 3]
            assert result.house_id == HOUSE
            assert result.raw == frame_bytes(zone, state)
            assert result.source_host == HOST


@pytest.mark.parametrize(
    "house",
    [0, 1, 0xFF, 0x100, 0xFFFF, 0x1_0000, 0x7FFF_FFFF, 0x8000_0000, 0xFFFF_FFFF],
)
def test_house_id_is_four_bytes_big_endian_unsigned(house: int) -> None:
    result = decode(frame_bytes(1, 0x25, house))
    assert isinstance(result, UdpFrame)
    assert result.house_id == house


def test_length_boundaries_around_seven_bytes() -> None:
    valid = frame_bytes()
    for length in (0, 1, 2, 3, 6, 8, 9, 14, 1472, 65507):
        data = (valid * 10000)[:length]
        assert decode(data) is RejectReason.LENGTH, length
    assert isinstance(decode(valid), UdpFrame)


def test_a_valid_frame_with_trailing_or_leading_bytes_is_never_accepted() -> None:
    valid = frame_bytes()
    assert decode(valid + b"\x00") is RejectReason.LENGTH
    assert decode(b"\x00" + valid) is RejectReason.LENGTH
    assert decode(valid[:6]) is RejectReason.LENGTH


def test_every_single_bit_flip_of_header_and_zone_byte_is_rejected_or_remapped() -> (
    None
):
    """Bytes 0 and 1 carry the identity; a flip must never yield a frame silently."""
    valid = frame_bytes(zone=1, state=0x25)
    for byte in (0, 1):
        for bit in range(8):
            flipped = bytearray(valid)
            flipped[byte] ^= 1 << bit
            result = decode(bytes(flipped), zone=1)
            if byte == 0:
                assert result is RejectReason.HEADER
            elif bit >= 4:
                assert result is RejectReason.ZONE_NIBBLE
            else:
                # the zone nibble changed, so it no longer matches the port
                assert result is RejectReason.ZONE_PORT


def test_state_and_house_bit_flips_decode_to_the_flipped_values() -> None:
    """Flips in bytes 2..6 still pass the structural checks (no checksum exists).

    The tracker's house check is what protects against flipped house ids.
    """
    valid = frame_bytes(zone=1, state=0x25)
    for byte in range(2, 7):
        for bit in range(8):
            flipped = bytearray(valid)
            flipped[byte] ^= 1 << bit
            result = decode(bytes(flipped))
            assert isinstance(result, UdpFrame)
            assert result.raw == bytes(flipped)
            if byte >= 3:
                assert result.house_id != HOUSE


def test_wrong_ports_are_rejected_with_the_specific_reason() -> None:
    data = frame_bytes(zone=3)
    assert decode_frame(data, (HOST, 46003), 45002) is RejectReason.ZONE_PORT
    assert decode_frame(data, (HOST, 46003), 45004) is RejectReason.ZONE_PORT
    assert decode_frame(data, (HOST, 46002), 45003) is RejectReason.SOURCE_PORT
    assert decode_frame(data, (HOST, 0), 45003) is RejectReason.SOURCE_PORT
    assert decode_frame(data, (HOST, 65535), 45003) is RejectReason.SOURCE_PORT
    assert isinstance(decode_frame(data, (HOST, 46003), 45003), UdpFrame)


def test_decoder_does_not_alias_a_mutable_input_buffer() -> None:
    """The stored raw frame must not change when the receive buffer is reused."""
    buffer = bytearray(frame_bytes())
    result = decode_frame(
        buffer,
        (HOST, UDP_SOURCE_BASE_PORT + 1),
        UDP_BASE_PORT + 1,  # type: ignore[arg-type]
    )
    assert isinstance(result, UdpFrame)
    buffer[2] = 0xFF
    assert result.raw == frame_bytes()


def test_random_bytes_campaign_never_raises_and_only_valid_shapes_pass() -> None:
    """Random datagrams: accepted iff 7 bytes, header 0x65, nibble 3, matching ports."""
    rng = random.Random(20261221)
    accepted = 0
    count = iterations(20000)
    for _ in range(count):
        length = rng.choice([0, 1, 2, 5, 6, 7, 7, 7, 8, 16, rng.randrange(0, 2000)])
        data = bytes(rng.randrange(256) for _ in range(length))
        if length == 7 and rng.random() < 0.7:
            data = bytes([0x65, 0x30 | rng.randrange(16)]) + data[2:]
        zone = rng.randrange(16)
        dest = UDP_BASE_PORT + rng.choice([zone, zone, rng.randrange(16)])
        src_port = UDP_SOURCE_BASE_PORT + rng.choice([zone, zone, rng.randrange(16)])
        result = decode_frame(data, (HOST, src_port), dest)
        expect_ok = (
            length == 7
            and data[0] == 0x65
            and data[1] >> 4 == 3
            and dest == UDP_BASE_PORT + (data[1] & 15)
            and src_port == UDP_SOURCE_BASE_PORT + (data[1] & 15)
        )
        assert isinstance(result, UdpFrame) == expect_ok, (data.hex(), dest, src_port)
        if isinstance(result, UdpFrame):
            accepted += 1
            assert result.raw == data
    assert accepted > 0


def test_custom_ports_and_disabled_source_check() -> None:
    data = frame_bytes(zone=2)
    assert isinstance(
        decode_frame(data, (HOST, 1234), 20002, base_port=20000, source_base_port=None),
        UdpFrame,
    )
    assert (
        decode_frame(data, (HOST, 1234), 20002, base_port=20000, source_base_port=1000)
        is RejectReason.SOURCE_PORT
    )
