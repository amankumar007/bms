"""
BMS CAN protocol (PC utility) per v1.2 spec: serial link uses a 20-byte wrapper
around each CAN frame (header, LE CAN ID, 8 data bytes, checksum). Legacy
10-byte (BE CAN ID + 8 data) and SLCAN text lines remain supported for RX only.
"""

from __future__ import annotations

import struct
from typing import List, Optional, Tuple

# --- CAN IDs: broadcast (BMS → PC) ---
CID_BATTERY_STATUS = 0x190
CID_CELL_VOLT_BASE = 0x191  # 0x191..0x194 = cells 1-16
CID_MOS_STATUS = 0x195
CID_CELL_BALANCE_BITMAP = 0x196
CID_FAULT_STATUS = 0x197
CID_CAPACITY = 0x198
CID_BATTERY_TEMP = 0x199
CID_DIE_TEMP = 0x19A

# --- CAN IDs: configuration (PC → BMS) + same ID for ACK ---
CID_CHARGE_MOS = 0x19B
CID_DISCHARGE_MOS = 0x19C
CID_RESET_FAULTS = 0x19D
CID_CELL_PROT = 0x19E
CID_PACK_PROT = 0x19F
CID_CURRENT_PROT = 0x1A0
CID_TEMP_PROT = 0x1A1
CID_BALANCE_PARAMS = 0x1A2
CID_SYSTEM_CONFIG = 0x1A3
CID_UTILITY_CTRL = 0x1A4
CID_SAVE_CONFIG = 0x1A5

ACK_BYTE = 0xAA
WIRE_FRAME_SIZE = 20
LEGACY_FRAME_SIZE = 10

# Fixed header bytes (v1.2 §3)
_WIRE_HDR_TYPE = bytes([0x01, 0x01, 0x01])


def wire_checksum_bytes_2_to_18(frame: bytes) -> int:
    return sum(frame[2:19]) & 0xFF


def pack_wire_frame(can_id: int, data: bytes) -> bytes:
    """Build the 20-byte serial frame (PC → BMS or wrapped CAN)."""
    if len(data) > 8:
        raise ValueError("CAN data must be at most 8 bytes")
    padded = (data + bytes(8 - len(data)))[:8]
    frame = bytearray(WIRE_FRAME_SIZE)
    frame[0] = 0xAA
    frame[1] = 0x55
    frame[2:5] = _WIRE_HDR_TYPE
    cid = can_id & 0xFFFF
    frame[5] = cid & 0xFF
    frame[6] = (cid >> 8) & 0xFF
    frame[7] = 0x00
    frame[8] = 0x00
    frame[9] = 8
    frame[10:18] = padded
    frame[18] = 0x00
    frame[19] = wire_checksum_bytes_2_to_18(frame)
    return bytes(frame)


def unpack_wire_frame(frame: bytes) -> Optional[Tuple[int, bytes]]:
    """Validate and parse a 20-byte wire frame; returns (can_id, 8 data bytes)."""
    if len(frame) != WIRE_FRAME_SIZE:
        return None
    if frame[0] != 0xAA or frame[1] != 0x55:
        return None
    if bytes(frame[2:5]) != _WIRE_HDR_TYPE:
        return None
    if wire_checksum_bytes_2_to_18(frame) != frame[19]:
        return None
    can_id = frame[5] | (frame[6] << 8)
    dlc = frame[9]
    if dlc > 8:
        return None
    # Always use the 8-byte CAN field at 10–17 once checksum/header are valid.
    return can_id, bytes(frame[10:18])


def pack_frame(can_id: int, data: bytes) -> bytes:
    """TX: always v1.2 20-byte wire frame."""
    return pack_wire_frame(can_id, data)


def unpack_legacy_frame(frame: bytes) -> Optional[Tuple[int, bytes]]:
    """Parse legacy 10-byte: CAN ID (BE) + 8 data bytes."""
    if len(frame) != LEGACY_FRAME_SIZE:
        return None
    can_id = struct.unpack(">H", frame[0:2])[0]
    return can_id, frame[2:10]


def parse_slcan_line(line: bytes) -> Optional[Tuple[int, bytes]]:
    """
    Lawicel SLCAN standard 11-bit: tIIILDD...\\r
    I = 3 hex digits ID, L = DLC (1 hex), DD = 2*DLC hex chars.
    """
    line = line.strip()
    if len(line) < 5 or (line[0] != ord("t") and line[0] != ord("T")):
        return None
    if line[0] == ord("T"):
        return None  # extended — not implemented
    try:
        s = line.decode("ascii")
        id_hex = s[1:4]
        dlc = int(s[4], 16)
        if dlc > 8 or len(s) < 5 + 2 * dlc:
            return None
        can_id = int(id_hex, 16) & 0x7FF
        data_hex = s[5 : 5 + 2 * dlc]
        data = bytes.fromhex(data_hex) if data_hex else b""
        return can_id, (data + bytes(8 - len(data)))[:8]
    except (ValueError, UnicodeDecodeError):
        return None


def pack_current_i16_to_float(raw: int) -> float:
    """Pack current per PDF §3.1.1 (16-bit 2's complement, ×0.01 A)."""
    raw &= 0xFFFF
    if raw & 0x8000:
        mag = (~raw + 1) & 0x7FFF
        return -mag * 0.01
    return raw * 0.01


def parse_battery_status(data: bytes) -> dict:
    """CID 0x190."""
    if len(data) < 8:
        return {}
    v_raw = struct.unpack(">H", data[0:2])[0]
    i_raw = struct.unpack(">h", data[2:4])[0]
    soc = data[4]
    soh = data[5]
    cycles = struct.unpack(">H", data[6:8])[0]
    return {
        "pack_voltage": v_raw * 0.01,
        "pack_current": pack_current_i16_to_float(i_raw & 0xFFFF),
        "soc": soc,
        "soh": soh,
        "cycle_count": cycles,
    }


def parse_cell_voltage_block(data: bytes) -> List[float]:
    """Four cell voltages, each uint16 BE, ×0.01 V."""
    out: List[float] = []
    for i in range(4):
        off = i * 2
        if off + 2 > len(data):
            break
        raw = struct.unpack(">H", data[off : off + 2])[0]
        out.append(raw * 0.01)
    return out


def parse_mos_status(data: bytes) -> dict:
    """CID 0x195 — consecutive fields: charge, discharge, BMS mode, balance (v1.2 + ref. firmware)."""
    if len(data) < 4:
        return {}
    return {
        "charge_mos_on": bool(data[0] & 0x01),
        "discharge_mos_on": bool(data[1] & 0x01),
        "bms_charge_mode": bool(data[2] & 0x01),
        "balance_active": bool(data[3] & 0x01),
    }


def parse_balance_bitmaps(data: bytes) -> Tuple[int, int]:
    """CID 0x196 — two uint16 bitmaps (cells 1–16, 17–32)."""
    if len(data) < 4:
        return 0, 0
    lo = struct.unpack(">H", data[0:2])[0]
    hi = struct.unpack(">H", data[2:4])[0]
    return lo, hi


def parse_fault_status(data: bytes) -> dict:
    """CID 0x197."""
    if len(data) < 6:
        return {}
    return {
        "fault_status_1": struct.unpack(">H", data[0:2])[0],
        "fault_status_2": struct.unpack(">H", data[2:4])[0],
        "fault_status_3": data[4],
        "fault_status_4": data[5],
    }


def parse_capacity(data: bytes) -> dict:
    """CID 0x198 — remaining / full charge capacity (Ah ×0.01)."""
    if len(data) < 4:
        return {}
    rem = struct.unpack(">H", data[0:2])[0] * 0.01
    full = struct.unpack(">H", data[2:4])[0] * 0.01
    return {"remaining_ah": rem, "full_charge_ah": full}


def parse_ntc_temps(data: bytes) -> List[float]:
    """CID 0x199 — four NTC values (int16 BE), ×0.1 °C."""
    out: List[float] = []
    for i in range(4):
        off = i * 2
        if off + 2 > len(data):
            break
        raw = struct.unpack(">h", data[off : off + 2])[0]
        out.append(raw * 0.1)
    return out


def parse_die_temps(data: bytes) -> List[float]:
    """CID 0x19A — die temp 1 & 2 (int16 BE), ×0.1 °C."""
    if len(data) < 4:
        return [0.0, 0.0]
    t1 = struct.unpack(">h", data[0:2])[0] * 0.1
    t2 = struct.unpack(">h", data[2:4])[0] * 0.1
    return [t1, t2]


def build_utility_control(connect: bool) -> bytes:
    """CID 0x1A4 — 0x01 connect, 0x00 disconnect."""
    payload = bytearray(8)
    payload[0] = 0x01 if connect else 0x00
    return bytes(payload)


def build_save_config(save: bool) -> bytes:
    """CID 0x1A5 — 0x01 save parameters to BMS, 0x00 no save."""
    payload = bytearray(8)
    payload[0] = 0x01 if save else 0x00
    return bytes(payload)


def build_system_config(
    cell_count: int,
    ntc_count: int,
    nominal_capacity_ah: int,
    bms_address: int = 1,
) -> bytes:
    """CID 0x1A3 — layout: u16 cells, u8 NTC, u16 nominal Ah, u8 BMS addr + pad."""
    payload = bytearray(8)
    struct.pack_into(">H", payload, 0, max(1, min(24, cell_count)))
    payload[2] = max(1, min(8, ntc_count)) & 0xFF
    struct.pack_into(">H", payload, 3, max(1, min(500, nominal_capacity_ah)))
    payload[5] = bms_address & 0xFF
    return bytes(payload)


def build_balance_params(
    start_voltage_x100: int,
    threshold_mv: int,
    balance_enable: int,
) -> bytes:
    """CID 0x1A2 — start V ×100, threshold mV, enable 0/1."""
    payload = bytearray(8)
    struct.pack_into(">H", payload, 0, start_voltage_x100 & 0xFFFF)
    struct.pack_into(">H", payload, 2, threshold_mv & 0xFFFF)
    payload[4] = balance_enable & 0xFF
    return bytes(payload)

