from __future__ import annotations

from dataclasses import dataclass
from typing import Any


try:
    from pymodbus.client import ModbusSerialClient, ModbusTcpClient
except Exception:  # pragma: no cover - import compatibility depends on environment
    ModbusSerialClient = None
    ModbusTcpClient = None


@dataclass(frozen=True)
class ModbusTransportConfig:
    transport: str
    unit: int = 1
    timeout_sec: float = 3.0
    host: str | None = None
    port: int = 502
    serial_port: str | None = None
    baudrate: int = 9600
    parity: str = "N"
    stopbits: int = 1
    bytesize: int = 8


class ModbusTransport:
    def __init__(self, config: ModbusTransportConfig, *, client: Any | None = None) -> None:
        self.config = config
        self.client = client

    def _build_client(self):
        transport = self.config.transport.strip().lower()
        if transport == "tcp":
            if ModbusTcpClient is None:
                raise RuntimeError("pymodbus tcp client not available")
            return ModbusTcpClient(
                host=str(self.config.host or ""),
                port=int(self.config.port),
                timeout=float(self.config.timeout_sec),
            )
        if transport == "serial":
            if ModbusSerialClient is None:
                raise RuntimeError("pymodbus serial client not available")
            return ModbusSerialClient(
                port=str(self.config.serial_port or ""),
                baudrate=int(self.config.baudrate),
                parity=str(self.config.parity),
                stopbits=int(self.config.stopbits),
                bytesize=int(self.config.bytesize),
                timeout=float(self.config.timeout_sec),
            )
        raise RuntimeError(f"unsupported transport '{self.config.transport}'")

    def ensure_connected(self) -> None:
        if self.client is None:
            self.client = self._build_client()
        if getattr(self.client, "connected", None) is True:
            return
        if not self.client.connect():
            raise RuntimeError(f"failed to connect modbus via {self.config.transport}")

    def close(self) -> None:
        if self.client is None:
            return
        try:
            self.client.close()
        except Exception:
            return

    def read_holding_registers(self, address: int, count: int) -> list[int]:
        self.ensure_connected()
        kwargs_candidates = (
            {"address": int(address), "count": int(count), "slave": int(self.config.unit)},
            {"address": int(address), "count": int(count), "unit": int(self.config.unit)},
        )
        last_error: Exception | None = None
        for kwargs in kwargs_candidates:
            try:
                response = self.client.read_holding_registers(**kwargs)
                if hasattr(response, "isError") and response.isError():
                    raise RuntimeError(str(response))
                registers = getattr(response, "registers", None)
                if registers is None:
                    raise RuntimeError("missing registers in modbus response")
                return [int(item) for item in registers]
            except TypeError as exc:
                last_error = exc
                continue
        if last_error is not None:
            raise last_error
        raise RuntimeError("unable to read holding registers")

    def read_register(self, address: int) -> int:
        return int(self.read_holding_registers(address, 1)[0])

    def read_long(self, address: int, *, signed: bool = False) -> int:
        hi, lo = self.read_holding_registers(address, 2)
        value = (int(hi) << 16) | int(lo)
        if signed and value >= 0x80000000:
            value -= 0x100000000
        return int(value)
