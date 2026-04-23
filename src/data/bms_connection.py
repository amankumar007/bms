"""
BMS connection: v1.2 CAN over serial — 20-byte wire frames (0xAA 0x55 … checksum).

RX also accepts Lawicel SLCAN lines and legacy 10-byte BE CAN+data for adapters
that do not wrap traffic.
"""

from __future__ import annotations

import struct
import time
from typing import Dict, List, Optional

import serial
import serial.tools.list_ports
from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from src.protocol import can_bms
from src.utils.logger import get_logger


class BMSConnection(QObject):
    """Handles connection to BMS using CAN frames on a serial link."""

    data_received = pyqtSignal(dict)
    connection_status_changed = pyqtSignal(bool)
    connection_error = pyqtSignal(str)

    # Slave device IDs for UI compatibility (Modbus-era): Master=1, Slave1=2, ...
    DEVICE_MASTER = 1
    MAX_SLAVES = 35
    CONFIG_ACK_WAIT_S = 1.65  # Allow Arduino loop delay(1000) before ACK is processed

    @staticmethod
    def get_slave_device_id(slave_number: int) -> int:
        if 1 <= slave_number <= 35:
            return slave_number + 1
        raise ValueError(f"Invalid slave number: {slave_number}. Must be 1-35.")

    def __init__(self):
        super().__init__()
        self.serial_connection: Optional[serial.Serial] = None
        self.is_connected = False
        self.baud_rate = 115200
        self.timeout = 0.05
        self.logger = get_logger()

        self.consecutive_failures = 0
        self.max_consecutive_failures = 5

        self.num_slaves = 0
        self.num_cells_top_bms = 16

        self.pack_voltage = 0.0
        self.pack_current = 0.0
        self.master_cell_voltages: List[float] = [0.0] * 16
        self.master_temperatures: List[float] = []
        self.master_die_temps: List[float] = [0.0, 0.0]
        self.slave_data: Dict[int, Dict] = {}

        self._rx_buffer = bytearray()

        self._soc = 0
        self._soh = 0
        self._balance_lo = 0
        self._balance_hi = 0
        self._mos_balance_active = False

        self._balance_start_x100 = 401
        self._balance_threshold_mv = 10
        self._nominal_capacity_ah = 100
        self._ntc_count = 4

        self._last_any_frame_time = 0.0
        self._ack_wait_id: Optional[int] = None
        self._pending_ack: Optional[int] = None

        # Opening /dev/ttyACM0 (etc.) resets many Arduino boards; the first utility-connect
        # must be sent after setup() runs or the BMS never enables streaming.
        self.post_open_boot_delay_s = 2.2
        self.utility_connect_retries = 5
        self.utility_connect_wait_per_try_s = 1.0

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.update_data)
        self.update_interval = 1000

    # --- Connection ---

    def connect(self, port: str) -> bool:
        try:
            self.logger.log_bms("INFO", f"Opening serial port for CAN: {port}")
            self.serial_connection = serial.Serial(
                port=port,
                baudrate=self.baud_rate,
                timeout=self.timeout,
                write_timeout=1,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
            )
            time.sleep(0.1)
            if not self.serial_connection.is_open:
                raise OSError(f"Failed to open {port}")

            try:
                self.serial_connection.dtr = False
            except Exception:
                pass

            try:
                self.serial_connection.reset_input_buffer()
            except Exception:
                pass

            self._rx_buffer.clear()
            self._reset_rx_state()
            self._last_any_frame_time = 0.0

            if self.post_open_boot_delay_s > 0:
                self.logger.log_bms(
                    "INFO",
                    f"Waiting {self.post_open_boot_delay_s:.1f}s for device after serial open "
                    "(Arduino reset / boot)…",
                )
                time.sleep(self.post_open_boot_delay_s)

            if self._utility_connect():
                self.is_connected = True
                self.consecutive_failures = 0
                self.connection_status_changed.emit(True)
                self.logger.log_bms("INFO", f"CAN link up on {port}")
                self.update_timer.start(self.update_interval)
                return True

            self.serial_connection.close()
            self.serial_connection = None
            self.connection_error.emit(
                f"No response on {port} after utility connect. "
                f"If using Arduino, keep post_open_boot_delay_s (~2s); "
                f"check 115200 8N1 and v1.2 20-byte frames."
            )
            return False

        except Exception as e:
            self.logger.log_bms("ERROR", f"Connection error: {e}")
            self.connection_error.emit(str(e))
            return False

    def _reset_rx_state(self):
        self.pack_voltage = 0.0
        self.pack_current = 0.0
        self.master_cell_voltages = [0.0] * 16
        self.master_temperatures = [0.0] * 4
        self.master_die_temps = [0.0, 0.0]
        self._soc = 0
        self._soh = 0
        self._balance_lo = 0
        self._balance_hi = 0

    def disconnect(self):
        self.is_connected = False
        self.consecutive_failures = 0
        self.logger.log_bms("INFO", "Disconnecting (CAN)")
        if self.update_timer.isActive():
            self.update_timer.stop()
        self._utility_disconnect()
        if self.serial_connection and self.serial_connection.is_open:
            try:
                self.serial_connection.close()
            except Exception:
                pass
        self.serial_connection = None
        self._rx_buffer.clear()
        self.connection_status_changed.emit(False)

    def _utility_connect(self) -> bool:
        if not self.serial_connection or not self.serial_connection.is_open:
            return False
        frame = can_bms.pack_frame(can_bms.CID_UTILITY_CTRL, can_bms.build_utility_control(True))
        for attempt in range(self.utility_connect_retries):
            self._write_raw(frame)
            self.logger.log_bms(
                "INFO",
                f"TX utility connect (attempt {attempt + 1}/{self.utility_connect_retries}): {frame.hex()}",
            )
            deadline = time.time() + self.utility_connect_wait_per_try_s
            while time.time() < deadline:
                self._drain_serial()
                if self._last_any_frame_time > 0:
                    return True
                time.sleep(0.02)
            time.sleep(0.05)
        self.logger.log_bms(
            "ERROR",
            "No v1.2 CAN frames received after utility connect retries — "
            "BMS may not have seen connect (Arduino boot timing) or baud/framing mismatch.",
        )
        return False

    def _utility_disconnect(self):
        if not self.serial_connection or not self.serial_connection.is_open:
            return
        try:
            frame = can_bms.pack_frame(can_bms.CID_UTILITY_CTRL, can_bms.build_utility_control(False))
            self._write_raw(frame)
            self.logger.log_bms("INFO", f"TX utility disconnect: {frame.hex()}")
        except Exception as e:
            self.logger.log_bms("WARNING", f"Disconnect frame failed: {e}")

    def _write_raw(self, data: bytes):
        self.serial_connection.write(data)
        self.serial_connection.flush()

    # --- Protocol: Modbus-era API mapped to CAN ---

    def start_communication(self) -> bool:
        return self._utility_connect()

    def stop_communication(self) -> bool:
        self._utility_disconnect()
        return True

    def set_num_slaves(self, num_slaves: int) -> bool:
        if not 0 <= num_slaves <= 0x3C:
            return False
        old = self.num_slaves
        self.num_slaves = num_slaves
        if num_slaves < old:
            for sn in range(num_slaves + 1, old + 1):
                sid = self.get_slave_device_id(sn)
                self.slave_data.pop(sid, None)
        return True

    def set_num_cells_top_bms(self, num_cells: int) -> bool:
        if not 0 <= num_cells <= 16:
            return False
        self.num_cells_top_bms = num_cells
        if num_cells <= 0:
            return True
        payload = can_bms.build_system_config(
            cell_count=num_cells,
            ntc_count=self._ntc_count,
            nominal_capacity_ah=self._nominal_capacity_ah,
            bms_address=1,
        )
        ok = self._send_config_expect_ack(can_bms.CID_SYSTEM_CONFIG, payload)
        if ok:
            self.logger.log_bms("INFO", f"System config ACK (cells={num_cells})")
        else:
            self.logger.log_bms("WARNING", "System config: no ACK (cells may still apply on BMS)")
        return ok

    def set_balance_thresholds(self, start_voltage_x100: int, threshold_mv: int) -> None:
        """Store §3.2.8 fields used for CID 0x1A2 (2.50–5.00 V → ×100, threshold 1–500 mV)."""
        self._balance_start_x100 = max(250, min(500, int(start_voltage_x100)))
        self._balance_threshold_mv = max(1, min(500, int(threshold_mv)))

    def apply_balance_params_only(self, device_id: int) -> bool:
        """§3.2.8: send start voltage, threshold, manual balance OFF (0x00)."""
        if device_id != self.DEVICE_MASTER:
            return True
        payload = can_bms.build_balance_params(
            self._balance_start_x100,
            self._balance_threshold_mv,
            0x00,
        )
        return self._send_config_expect_ack(can_bms.CID_BALANCE_PARAMS, payload)

    def set_balancing(self, device_id: int, enable: bool) -> bool:
        if device_id != self.DEVICE_MASTER:
            return True
        payload = can_bms.build_balance_params(
            self._balance_start_x100,
            self._balance_threshold_mv,
            0x01 if enable else 0x00,
        )
        ok = self._send_config_expect_ack(can_bms.CID_BALANCE_PARAMS, payload)
        return ok

    def read_balancing_status(self, device_id: int) -> Optional[int]:
        if device_id != self.DEVICE_MASTER:
            return 0x0000
        self._drain_serial()
        return 0x0001 if self._mos_balance_active else 0x0000

    def read_balancing_state(self, device_id: int) -> Optional[int]:
        if device_id != self.DEVICE_MASTER:
            return 0
        self._drain_serial()
        return self._balance_lo & 0xFFFF

    def send_debug_command(self, command_bytes: bytes) -> Optional[bytes]:
        self.logger.log_bms("WARNING", "Debug raw command not supported on CAN protocol")
        return None

    def _send_config_expect_ack(self, can_id: int, payload: bytes) -> bool:
        if not self.serial_connection or not self.serial_connection.is_open:
            return False
        frame = can_bms.pack_frame(can_id, payload)
        self.logger.log_bms("DEBUG", f"TX cfg 0x{can_id:03X}: {frame.hex()}")
        self._ack_wait_id = can_id
        self._pending_ack = None
        self._write_raw(frame)
        deadline = time.time() + self.CONFIG_ACK_WAIT_S
        while time.time() < deadline:
            self._drain_serial()
            if self._pending_ack == can_id:
                self._ack_wait_id = None
                return True
            time.sleep(0.01)
        self._ack_wait_id = None
        self.logger.log_bms("WARNING", f"No ACK for 0x{can_id:03X}")
        return False

    # --- Serial RX ---

    def _apply_frame(self, can_id: int, data: bytes):
        self._last_any_frame_time = time.time()
        d = data + bytes(8 - len(data))
        d = d[:8]

        if can_id == can_bms.CID_BATTERY_STATUS:
            p = can_bms.parse_battery_status(d)
            if p:
                self.pack_voltage = p.get("pack_voltage", self.pack_voltage)
                self.pack_current = p.get("pack_current", self.pack_current)
                self._soc = p.get("soc", self._soc)
                self._soh = p.get("soh", self._soh)

        elif can_bms.CID_CELL_VOLT_BASE <= can_id <= can_bms.CID_CELL_VOLT_BASE + 3:
            idx = can_id - can_bms.CID_CELL_VOLT_BASE
            vals = can_bms.parse_cell_voltage_block(d)
            for j, v in enumerate(vals):
                c = idx * 4 + j
                if c < 16:
                    self.master_cell_voltages[c] = v

        elif can_id == can_bms.CID_MOS_STATUS:
            m = can_bms.parse_mos_status(d)
            self._mos_balance_active = m.get("balance_active", False)

        elif can_id == can_bms.CID_CELL_BALANCE_BITMAP:
            lo, hi = can_bms.parse_balance_bitmaps(d)
            self._balance_lo = lo
            self._balance_hi = hi

        elif can_id == can_bms.CID_BATTERY_TEMP:
            self.master_temperatures = can_bms.parse_ntc_temps(d)
            while len(self.master_temperatures) < 4:
                self.master_temperatures.append(0.0)

        elif can_id == can_bms.CID_DIE_TEMP:
            self.master_die_temps = can_bms.parse_die_temps(d)

        aw = self._ack_wait_id
        if aw is not None and can_id == aw and len(d) >= 1 and d[0] == can_bms.ACK_BYTE:
            self._pending_ack = can_id

    def _drain_serial(self):
        if not self.serial_connection or not self.serial_connection.is_open:
            return
        try:
            n = self.serial_connection.in_waiting
            if n:
                self._rx_buffer.extend(self.serial_connection.read(n))
        except Exception as e:
            self.logger.log_bms("ERROR", f"Serial read error: {e}")
            self.consecutive_failures += 1
            return

        buf = self._rx_buffer
        safety = 0
        while safety < 5000:
            safety += 1

            if buf[0] == 0xAA if len(buf) >= 1 else False:
                if len(buf) < 2:
                    break
                if buf[1] != 0x55:
                    del buf[:1]
                    continue
                if len(buf) < 20:
                    break
                unpacked = can_bms.unpack_wire_frame(bytes(buf[:20]))
                if unpacked:
                    cid, payload = unpacked
                    self._apply_frame(cid, payload)
                    del buf[:20]
                    continue
                del buf[:1]
                continue

            if len(buf) >= 1 and buf[0] == ord("t"):
                cr = buf.find(b"\r")
                lf = buf.find(b"\n")
                if cr < 0 and lf < 0:
                    break
                idx = cr if cr >= 0 and (lf < 0 or cr < lf) else lf
                line = bytes(buf[:idx])
                del buf[: idx + 1]
                if buf and buf[0] in (0x0A, 0x0D):
                    del buf[:1]
                parsed = can_bms.parse_slcan_line(line)
                if parsed:
                    cid, payload = parsed
                    self._apply_frame(cid, payload)
                continue

            if len(buf) >= 2:
                cid = struct.unpack(">H", buf[0:2])[0]
                if 0x0180 <= cid <= 0x01FF:
                    if len(buf) < can_bms.LEGACY_FRAME_SIZE:
                        break
                    unpacked = can_bms.unpack_legacy_frame(
                        bytes(buf[: can_bms.LEGACY_FRAME_SIZE])
                    )
                    if unpacked:
                        cid2, payload = unpacked
                        self._apply_frame(cid2, payload)
                        del buf[: can_bms.LEGACY_FRAME_SIZE]
                        continue

            if len(buf) < 1:
                break
            del buf[:1]

        if len(self._rx_buffer) > 8192:
            del self._rx_buffer[: len(self._rx_buffer) - 4096]

    def update_data(self):
        if not self.is_connected:
            return
        self._drain_serial()

        ncells = self.num_cells_top_bms if self.num_cells_top_bms > 0 else 16
        cells = [self.master_cell_voltages[i] for i in range(min(ncells, 16))]

        if self.num_slaves > 0:
            allowed_slave_ids = {
                self.get_slave_device_id(i) for i in range(1, self.num_slaves + 1)
            }
        else:
            allowed_slave_ids = None

        def _slave_entry(v: Dict) -> Dict:
            return {
                "voltages": v["voltages"].copy(),
                "temperatures": v["temperatures"].copy(),
                "die_temps": v.get("die_temps", [0.0, 0.0]).copy(),
            }

        slave_payload: Dict[int, Dict] = {}
        for k, v in self.slave_data.items():
            if allowed_slave_ids is None or k in allowed_slave_ids:
                slave_payload[k] = _slave_entry(v)

        data = {
            "pack_voltage": self.pack_voltage,
            "pack_current": self.pack_current,
            "master_cell_voltages": cells,
            "master_temperatures": list(self.master_temperatures[:4]),
            "master_die_temps": list(self.master_die_temps),
            "slave_data": slave_payload,
            "soc": self._soc,
            "soh": self._soh,
        }

        now = time.time()
        if self._last_any_frame_time > 0:
            if (now - self._last_any_frame_time) <= 15.0:
                self.consecutive_failures = 0
            else:
                self.consecutive_failures += 1
                if self.consecutive_failures >= self.max_consecutive_failures:
                    self.logger.log_bms("ERROR", "No CAN frames for extended period — disconnecting.")
                    self.connection_error.emit("AUTO_DISCONNECT")
                    self.disconnect()
                    return

        self.data_received.emit(dict(data))

    def set_update_frequency(self, frequency: float):
        if frequency == 0.5:
            self.update_interval = 2000
        else:
            self.update_interval = 1000
        if self.update_timer.isActive():
            self.update_timer.setInterval(self.update_interval)

    @staticmethod
    def get_available_ports() -> List[str]:
        ports = serial.tools.list_ports.comports()
        available = []
        for port in ports:
            desc_lower = port.description.lower() if port.description else ""
            device_lower = port.device.lower()
            skip_keywords = ["bluetooth", "bt ", "rfcomm", "debug", "n/a", "(null)"]
            if any(kw in desc_lower or kw in device_lower for kw in skip_keywords):
                continue
            if port.description and port.description.lower().strip() in ["n/a", "na"]:
                continue
            if port.description and port.description != port.device:
                available.append(f"{port.device} - {port.description}")
            else:
                available.append(port.device)
        return available

    @staticmethod
    def extract_port_name(port_string: str) -> str:
        if " - " in port_string:
            return port_string.split(" - ")[0]
        return port_string
