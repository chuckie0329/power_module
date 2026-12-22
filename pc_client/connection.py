import asyncio
from base64 import b64encode
from datetime import datetime, timezone
import re
import secrets
import sys
import struct
import threading
import time

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from PySide6.QtCore import QObject, Signal
import serial
from serial.tools import list_ports

from pc_client.diagnostics import InvalidDiagnosticReply, read_snapshot
from pc_client.relay_sequence import output_profile, validate_steps
from pc_client.protocol import (
    COMMAND, HEADER, HEARTBEAT, RESPONSE, SERVICE, STATE, VERSION,
    Fragments, Lines, decode, encode, fragments,
)


def usb_ports():
    def is_ch340(port):
        if port.vid is not None and port.vid != 0x1A86:
            return False
        if port.vid == 0x1A86 and port.pid == 0x7523:
            return True
        if port.vid is not None and port.pid is not None:
            return False
        # Some drivers report a friendly name but omit the USB identifiers.
        return bool(re.search(r"\bCH340[A-Z]?\b", port.description or "", re.IGNORECASE))

    ports = sorted((port for port in list_ports.comports() if is_ch340(port)), key=lambda port: port.device)
    return [
        (f"{port.device}  ·  {(port.description or 'CH340').removesuffix(f' ({port.device})')}", port.device)
        for port in ports
    ]


def firmware_version(info):
    try:
        return tuple(map(int, info.get("firmware", "").split(".")))
    except (AttributeError, ValueError):
        return ()


def retains_outputs(info):
    return firmware_version(info) >= (1, 2, 1)


class DeviceError(Exception):
    def __init__(self, code, detail=None):
        super().__init__(f"{code}:{detail}" if detail else code)
        self.code = code


def _winrt_enum(value):
    name = getattr(value, "name", None)
    if isinstance(name, str) and re.fullmatch(r"[A-Z][A-Z_0-9]{0,47}", name):
        return name
    return "UNKNOWN"


class SerialLink:
    name = "usb"
    timeout = 3.0

    def __init__(self, port, baudrate=921600):
        self.port = serial.Serial(baudrate=baudrate, timeout=0, write_timeout=0.5)
        self.port.port = port
        self.port.dtr = False
        self.port.rts = False
        self.reader = None

    async def open(self, received, disconnected):
        self.port.open()
        # A bare LF could commit an old control frame missing only its LF.
        # NUL also invalidates that frame on firmware predating explicit discard.
        await self.send(b"\x00\n")
        self.reader = asyncio.create_task(self.read(received, disconnected))
        await asyncio.sleep(0.15)

    async def read(self, received, disconnected):
        lines = Lines()
        try:
            while self.port.is_open:
                chunk = self.port.read(2048)
                for line in lines.feed(chunk):
                    received(line)
                await asyncio.sleep(0.02)
        except (OSError, serial.SerialException):
            disconnected("串口已断开")

    async def send(self, line):
        if self.port.write(line) != len(line):
            raise DeviceError("LINK_ERROR")

    async def close(self):
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.port.close()


async def pair_windows_device(target):
    # Query pairing first. An unpaired device must use the user-entered
    # firmware PIN using authenticated WinRT ProvidePin, not Basic PairAsync.
    from winrt.windows.devices.bluetooth import BluetoothAddressType, BluetoothLEDevice
    from winrt.windows.devices.enumeration import (
        DeviceInformation, DevicePairingKinds, DevicePairingProtectionLevel, DevicePairingResultStatus,
    )

    details = getattr(target, "details", None)
    packets = (getattr(details, "adv", None), getattr(details, "scan", None))
    advertisement = packets[0] or packets[1]
    address = getattr(advertisement, "bluetooth_address", None)
    advertised_services = {
        str(service).lower()
        for packet in packets
        for service in getattr(getattr(packet, "advertisement", None), "service_uuids", ())
    }
    if address is None or SERVICE.lower() not in advertised_services:
        raise DeviceError("BLE_RESCAN")
    address_type = getattr(advertisement, "bluetooth_address_type", None)
    device = operation = custom = token = None
    stage = "DEVICE"
    try:
        async with asyncio.timeout(50):
            if address_type in (BluetoothAddressType.PUBLIC, BluetoothAddressType.RANDOM):
                device = await BluetoothLEDevice.from_bluetooth_address_with_bluetooth_address_type_async(
                    address, address_type)
            else:
                device = await BluetoothLEDevice.from_bluetooth_address_async(address)
            if device is None:
                raise DeviceError("BLE_RESCAN")
            stage = "INFORMATION"
            device_id = device.device_information.id
            info = await DeviceInformation.create_from_id_async(device_id)
            pairing = info.pairing
            if pairing.is_paired:
                return
            level = DevicePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION
            stage = "CUSTOM"
            custom = pairing.custom

            def provide_pin(_sender, args):
                if args.pairing_kind == DevicePairingKinds.PROVIDE_PIN:
                    # This is the project's documented fixed firmware PIN.
                    # Never acknowledge other ceremonies or click system consent.
                    args.accept_with_pin("112233")

            token = custom.add_pairing_requested(provide_pin)
            operation = custom.pair_with_protection_level_async(DevicePairingKinds.PROVIDE_PIN, level)
            result = await operation
            status = result.status
            if status == DevicePairingResultStatus.ALREADY_PAIRED:
                return
            if status == DevicePairingResultStatus.PAIRED and result.protection_level_used == level:
                return
            if status == DevicePairingResultStatus.PAIRED and _winrt_enum(result.protection_level_used) == "NONE":
                # Some WinRT stacks report NONE in the immediate result even
                # though a secure bond was made. Require a fresh OS readback.
                stage = "PROTECTION"
                for attempt in range(3):
                    if attempt:
                        await asyncio.sleep(.2)
                    fresh = await DeviceInformation.create_from_id_async(device_id)
                    if fresh.id != device_id:
                        raise DeviceError("BLE_PAIR_FAILED", "PROTECTION/WRONG_DEVICE")
                    state = fresh.pairing
                    if state.is_paired and state.protection_level == level:
                        return
                    if _winrt_enum(state.protection_level) not in ("NONE", "DEFAULT"):
                        break
            detail = f"{_winrt_enum(status)}/{_winrt_enum(result.protection_level_used)}"
            if status == DevicePairingResultStatus.PAIRING_CANCELED:
                raise DeviceError("BLE_PAIR_CANCELLED", detail)
            raise DeviceError("BLE_PAIR_FAILED", detail)
    except (TimeoutError, asyncio.CancelledError) as error:
        if operation is not None:
            try:
                operation.cancel()
            except OSError:
                pass  # The Windows operation may already have completed.
        if isinstance(error, TimeoutError):
            raise DeviceError("BLE_PAIR_TIMEOUT", stage) from error
        raise
    except OSError as error:
        hresult = getattr(error, "winerror", None)
        if type(hresult) is not int and error.args and type(error.args[0]) is int and error.args[0] < 0:
            hresult = error.args[0]
        detail = f"{stage}/0x{hresult & 0xffffffff:08X}" if type(hresult) is int else stage
        raise DeviceError("BLE_PAIR_FAILED", detail) from error
    finally:
        if token is not None:
            try:
                custom.remove_pairing_requested(token)
            except OSError:
                pass
        if device is not None:
            try:
                device.close()
            except OSError:
                pass  # Preserve the pairing result if WinRT already closed its handle.


class BleLink:
    name = "ble"
    timeout = 12.0

    def __init__(self, target):
        self.target = target
        self.client = None
        self.lock = asyncio.Lock()
        self.number = 0
        self.allow_pairing = False
        self.stage = "建立蓝牙连接和发现服务"
        # A new WinRT session can initially report the previous MTU. Start
        # with 20-byte ATT values until this peer demonstrates a larger size.
        self.command_mtu = 23

    @staticmethod
    async def scan():
        found = await BleakScanner.discover(timeout=4, return_adv=True, service_uuids=[SERVICE])
        return [
            (f"{adv.local_name or device.name or 'SX150C'}  ·  {device.address}", device)
            for device, adv in found.values()
        ]

    async def open(self, received, disconnected):
        if self.allow_pairing and sys.platform == "win32":
            if isinstance(self.target, str):
                # A PC upgrade preserves only the address. A later manual
                # connection needs the original device's WinRT advertisement.
                try:
                    found = await BleakScanner.find_device_by_address(
                        self.target, timeout=4, service_uuids=[SERVICE])
                except (BleakError, OSError) as error:
                    raise DeviceError("BLE_RESCAN") from error
                if found is None or found.address.lower() != self.target.lower():
                    raise DeviceError("BLE_RESCAN")
                self.target = found
            await pair_windows_device(self.target)
        self.received = received
        # WinRT's UUID-filtered discovery can fail with ERROR_BAD_COMMAND.
        self.client = BleakClient(
            self.target, timeout=15,
            disconnected_callback=lambda _client: disconnected("蓝牙已断开"),
            winrt={"use_cached_services": False},
        )
        await self.client.connect()
        self.stage = "订阅命令应答"
        await self._subscribe(RESPONSE)
        self.stage = "订阅状态"
        await self._subscribe(STATE)
        await asyncio.sleep(0.25)

    async def _subscribe(self, characteristic):
        reader = Fragments()

        def on_notify(_sender, packet):
            if line := reader.feed(packet):
                if characteristic == RESPONSE:
                    self.received(line, reader.payload_size + HEADER.size + 3)
                else:
                    self.received(line)

        async with asyncio.timeout(self.timeout):
            await self.client.start_notify(characteristic, on_notify)

    async def resubscribe_response(self):
        # Unregister the previous callback before installing a new assembler.
        # Repeated start_notify alone leaks WinRT handlers.
        self.stage = "重新订阅命令应答"
        async with asyncio.timeout(5):
            await self.client.stop_notify(RESPONSE)
            await self._subscribe(RESPONSE)

    async def send(self, line, *, before_write=None):
        async with self.lock:
            # Revalidate after competing writes, before sending any fragment.
            if before_write is not None:
                before_write()
            self.number = (self.number + 1) & 0xFFFF
            mtu = min(self.command_mtu, self.client.mtu_size)
            for fragment in fragments(line, self.number, mtu):
                await self.client.write_gatt_char(COMMAND, fragment, response=True)

    async def beat(self, client_id):
        await self.client.write_gatt_char(HEARTBEAT, struct.pack("<I", client_id), response=True)

    async def close(self):
        if self.client:
            await self.client.disconnect()


BLE_RECOVERY_DELAYS = (1, 2, 4, 8)


async def _refresh_ble_target(target, address):
    found = await BleakScanner.find_device_by_address(address, timeout=3, service_uuids=[SERVICE])
    if found is not None and found.address.lower() == address.lower():
        return found
    return target


def _recovery_problem(error):
    # Never include a raw WinRT exception, device address or command bytes.
    if isinstance(error, asyncio.CancelledError):
        return "系统取消了本次蓝牙操作"
    if isinstance(error, DeviceError):
        return {
            "BAD_FRAGMENT": "命令分片不完整",
            "REPLY_TIMEOUT": "等待应答超时",
            "BLE_AUTH_REQUIRED": "认证失败",
            "BAD_VERSION": "设备信息与当前协议不兼容",
            "READBACK_MISMATCH": "输出或继电器状态不完整",
            "OTA_DEVICE": "设备身份不匹配",
            "SX_TIMEOUT": "测量数据已过期",
            "LINK_ERROR": "连接已中断",
            "BUSY": "上一条连接仍在关闭",
        }.get(error.code, "设备拒绝请求")
    if isinstance(error, TimeoutError):
        return "操作超时"
    return "系统蓝牙服务返回错误"


class Client:
    def __init__(self, worker):
        self.worker = worker
        self.link = None
        self.ready = False
        self.info = {}
        self.latest = {}
        self.client_id = 0
        self.sequence = secrets.randbelow(1 << 28)
        self.pending = {}
        self.handshake_waiter = None
        self.unanswered_ble_request = None
        self.heartbeat = None
        self.monitor = None
        self.time_received = 0.0
        self.closing = False
        self.updating = False
        self.diagnosing = False
        self.relay_epoch = 0
        self.recovery_task = None
        self.recovery_stage = ""
        self.last_ble_recovery = None
        self.lost_link = None
        self.state_received = 0.0

    async def connect(self, mode, target, expected_device=None, *, allow_pairing=False, recovery=False):
        if self.link or self.closing or (self.recovery_task and not recovery):
            raise DeviceError("BUSY")
        self.latest = {}
        self.info = {}
        self.state_received = 0.0
        self.unanswered_ble_request = None
        self.client_id = secrets.randbits(32) or 1
        link = SerialLink(target) if mode == "usb" else BleLink(target)
        if mode == "ble" and allow_pairing and expected_device is None:
            link.allow_pairing = True
        try:
            try:
                info = await self.identify(link)
            except (DeviceError, serial.SerialException) as error:
                if mode != "usb" or (isinstance(error, DeviceError) and error.code != "REPLY_TIMEOUT"):
                    raise
                await link.close()
                self.latest = {}
                link = SerialLink(target, baudrate=115200)
                info = await self.identify(link)
            if (not isinstance(info, dict) or info.get("v") != VERSION
                    or not isinstance(info.get("device_id"), str) or not info["device_id"]):
                raise DeviceError("BAD_VERSION")
            if self.link is not link or self.lost_link is link:
                raise DeviceError("LINK_ERROR")
            if expected_device is not None:
                if info["device_id"] != expected_device:
                    if recovery:
                        link.stage = "核对设备身份"
                    raise DeviceError("OTA_DEVICE")
                reply = await self._handshake_read(link, "get_state")
                if self.link is not link or self.lost_link is link:
                    raise DeviceError("LINK_ERROR")
                self._check_readback(reply, require_fresh=recovery)
            self.info = info
            self.ready = True
            self.monitor = asyncio.create_task(self.monitor_link(link))
            if info.get("direct_control") and not retains_outputs(info):
                self.heartbeat = asyncio.create_task(self.keep_alive(link))
            self.worker.connected.emit(info, self.latest)
        except asyncio.CancelledError:
            await self.close(graceful=False)
            raise
        except Exception as error:
            await self.close(graceful=False)
            if mode == "ble" and isinstance(error, BleakError) and (
                "Protocol Error 0x05:" in str(error) or "Protocol Error 0x0F:" in str(error)
            ):
                raise DeviceError("BLE_AUTH_REQUIRED") from error
            raise
        finally:
            if recovery:
                self.recovery_stage = getattr(link, "stage", "建立蓝牙连接")

    def _check_readback(self, reply, *, require_fresh):
        applied = reply.get("applied")
        if not isinstance(applied, dict) or any(
                type(applied.get(k)) is not bool for k in ("enabled", "relay1", "relay2")):
            raise DeviceError("READBACK_MISMATCH")
        measured = reply.get("measured")
        if require_fresh and (not isinstance(measured, dict) or measured.get("fresh") is not True
                              or self.latest.get("measured", {}).get("fresh") is not True):
            raise DeviceError("SX_TIMEOUT")

    async def identify(self, link):
        self.link = link
        self.lost_link = None
        await link.open(
            lambda line, mtu=None: self.receive(line, mtu) if self.link is link else None,
            lambda reason: self.lost(link, reason),
        )
        return (await self._handshake_read(link, "get_info")).get("data")

    async def _handshake_read(self, link, op):
        if op not in ("get_info", "get_state"):
            raise ValueError("Only read-only handshake requests can be retried")
        if link.name != "ble":
            return await self.call(op)
        stage = "读取设备信息" if op == "get_info" else "读回设备状态"
        link.stage = stage
        try:
            return await self.call(op)
        except DeviceError as error:
            if (error.code not in ("REPLY_TIMEOUT", "BAD_FRAGMENT")
                    or self.link is not link or self.lost_link is link or self.closing):
                raise
            link.command_mtu = 23
            if error.code == "REPLY_TIMEOUT":
                await link.resubscribe_response()
        if self.link is not link or self.lost_link is link or self.closing:
            raise DeviceError("LINK_ERROR")
        link.stage = stage
        return await self.call(op)  # One retry with a fresh request ID.

    def receive(self, line, response_mtu=None):
        message = decode(line)
        if message is None or message.get("type") not in ("reply", "state"):
            return
        self.time_received = time.monotonic()
        uptime = message.get("uptime_ms")
        if isinstance(uptime, int) and isinstance(message.get("applied"), dict):
            previous = self.latest.get("uptime_ms")
            if (previous is not None and 1000 < previous - uptime < 0x80000000
                    and self.link.name == "usb" and message["type"] == "state"):
                self.info = {**self.info, "sx_model_raw": None, "sx_version_raw": None}
                previous = None
                self.relay_epoch += 1
                if self.ready:
                    # Invalidate the GUI's old conversion before the first
                    # state of this boot, not at the next monitor tick.
                    self.worker.info_updated.emit(self.info)
                self.worker.notice.emit("设备已重新启动", "")
            # An older response can arrive after a newer snapshot over BLE.
            if previous is None or not ((uptime - previous) & 0x80000000):
                self.state_received = self.time_received
                self.latest = {
                    key: value for key, value in message.items()
                    if key in ("state_rev", "uptime_ms", "mode", "applied", "measured", "protection", "fault")
                }
                if self.ready:
                    self.worker.state.emit(self.latest, self.time_received, message["type"] == "state")
        if message["type"] != "reply":
            return
        request_id = message.get("id")
        waiter = self.pending.get(request_id) if type(request_id) is int else None
        # The firmware cannot recover a request ID from invalid fragments.
        # Only a single outstanding handshake read can consume this error.
        if (request_id is None and message.get("ok") is False
                and isinstance(message.get("fault"), dict) and message["fault"].get("code") == "BAD_FRAGMENT"
                and len(self.pending) == 1 and self.handshake_waiter is not None):
            waiter = self.handshake_waiter
        if waiter and not waiter.done():
            if response_mtu is not None and message.get("ok") is True:
                self.link.command_mtu = max(self.link.command_mtu, response_mtu)
            waiter.set_result(message)

    def request(self, op, args=None, expected=None):
        self.sequence += 1
        request = {
            "v": VERSION, "id": self.sequence, "client_id": self.client_id, "op": op, "args": args or {},
        }
        if expected is not None:
            request["expected_rev"] = expected
        return request

    def _check_reply_channel(self, op):
        if (self.unanswered_ble_request is not None
                and op not in ("get_info", "get_state", "output_off", "all_off", "disconnect")):
            raise DeviceError("BLE_CHECKING_REPLY")

    async def call(self, op, args=None, expected=None, *, before_write=None):
        if (not self.link or self.lost_link is self.link
                or (self.recovery_task and op not in ("get_info", "get_state"))):
            raise DeviceError("LINK_ERROR")
        self._check_reply_channel(op)
        request = self.request(op, args, expected)
        link = self.link
        waiter = asyncio.get_running_loop().create_future()
        self.pending[request["id"]] = waiter
        if not self.ready and link.name == "ble" and op in ("get_info", "get_state"):
            self.handshake_waiter = waiter
        try:
            async with asyncio.timeout(link.timeout):
                if link.name == "ble":
                    def check_write():
                        if self.link is not link or self.lost_link is link:
                            raise DeviceError("LINK_ERROR")
                        self._check_reply_channel(op)
                        if before_write is not None:
                            before_write()

                    await link.send(encode(request), before_write=check_write)
                else:
                    await link.send(encode(request))
                reply = await waiter
        except (TimeoutError, asyncio.CancelledError, BleakError, OSError) as error:
            if isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling():
                raise
            if self.ready and self.link is link and link.name == "ble" and not self.updating:
                # A live STATE subscription says nothing about RSP. Only a
                # later, matched readback may release controls on this session.
                self.unanswered_ble_request = request["id"]
            if isinstance(error, TimeoutError):
                raise DeviceError("REPLY_TIMEOUT") from error
            if isinstance(error, asyncio.CancelledError):
                raise DeviceError("LINK_ERROR") from error
            raise
        finally:
            self.pending.pop(request["id"], None)
            if self.handshake_waiter is waiter:
                self.handshake_waiter = None
            if not waiter.done():
                waiter.cancel()
            elif not waiter.cancelled():
                waiter.exception()
        if reply.get("ok") is not True:
            raise DeviceError(reply.get("fault", {}).get("code") or "COMMAND_FAILED")
        return reply

    async def set_sampling_period(self, period):
        """Set this link's subscription rate once and confirm the negotiated period."""
        link, epoch = self.link, self.relay_epoch
        if not self.ready or self.closing or not link:
            raise DeviceError("LINK_ERROR")
        await self.call("set_stream_period", {"period_ms": period})
        if self.link is not link or self.relay_epoch != epoch or not self.ready or self.closing:
            raise DeviceError("LINK_ERROR")
        info = (await self.call("get_info")).get("data")
        if self.link is not link or self.relay_epoch != epoch or not self.ready or self.closing:
            raise DeviceError("LINK_ERROR")
        if (not isinstance(info, dict) or info.get("device_id") != self.info.get("device_id")
                or type(info.get("stream_period_ms")) is not int
                or info["stream_period_ms"] not in (33, 50, 100, 200, 500, 1000, 2000, 2500)
                or type(info.get("min_stream_period_ms", 1)) is not int
                or not 0 < info.get("min_stream_period_ms", 1) <= info["stream_period_ms"]):
            raise DeviceError("READBACK_MISMATCH")
        self.info = {**self.info, **info}
        return self.info

    async def keep_alive(self, link):
        try:
            while self.link is link:
                await asyncio.sleep(0.85)
                if self.updating or self.link is not link:
                    continue
                if link.name == "ble":
                    await asyncio.wait_for(link.beat(self.client_id), timeout=2)
                else:
                    await link.send(encode(self.request("heartbeat")))
        except Exception:
            self.lost(link, "设备心跳已中断")

    async def change(self, operation, args, revision, *, before_write=None):
        if not self.info.get("direct_control"):
            raise DeviceError("FIRMWARE_UPDATE")
        return await self.call(operation, args, revision, before_write=before_write)

    async def run_relay_sequence(self, device, steps, cancelled, profile=None, expected_enabled=None, *,
                                 guard=None, initial_state=None):
        steps = validate_steps(steps)
        if any(step.named for step in steps):
            raise ValueError("继电器名称尚未解析为物理通道。")
        link, epoch = self.link, self.relay_epoch
        done, pending = 0, None
        sent = False
        opens_output = any(step.output is True for step in steps)
        # Only an acknowledged action may advance this snapshot. Never adopt
        # a new revision from an unrelated notification just before enabling.
        initial = self.latest if initial_state is None else initial_state
        expected = dict(initial.get("applied", {}))
        protection = dict(initial.get("protection", {}))
        expected_rev = initial.get("state_rev")

        def check():
            if cancelled():
                raise DeviceError("RELAY_STOPPED")
            if (link is None or self.link is not link or not self.ready or self.closing
                    or self.relay_epoch != epoch or self.info.get("device_id") != device):
                raise DeviceError("LINK_ERROR")
            if (not self.info.get("direct_control") or self.updating or self.diagnosing
                    or time.monotonic() - self.state_received >= 6
                    or self.latest.get("measured", {}).get("fresh") is not True
                    or self.latest.get("mode") in ("protect", "initializing", "stopping", "unknown")
                    or not all(type(self.latest.get("applied", {}).get(f"relay{k}")) is bool for k in (1, 2))):
                raise DeviceError("RELAY_NOT_READY")
            if opens_output and (profile is None or output_profile(self.latest) != profile
                                 or type(expected_enabled) is not bool
                                 or self.latest.get("applied", {}).get("enabled") is not expected_enabled):
                raise DeviceError("RELAY_OUTPUT_CHANGED")
            if guard is not None and not guard(self, not sent):
                raise DeviceError("MCP_CONTEXT_CHANGED")
            if (self.latest.get("applied") != expected
                    or self.latest.get("protection", {}) != protection
                    or self.latest.get("state_rev") != expected_rev):
                raise DeviceError("RELAY_STATE_CHANGED")

        async def write(action, op, args, revision):
            def begin():
                nonlocal pending, sent
                check()
                pending, sent = action, True

            if getattr(link, "name", None) == "ble":
                return await self.change(op, args, revision, before_write=begin)
            begin()  # Serial writes are synchronous.
            return await self.change(op, args, revision)

        def accept(reply, key, value, error):
            nonlocal pending, expected_rev
            expected[key] = value
            if (reply.get("applied", {}).get(key) is not value or reply["applied"] != expected
                    or reply.get("protection", {}) != protection
                    or reply.get("measured", {}).get("fresh") is not True
                    or self.link is not link or self.relay_epoch != epoch or not self.ready):
                raise DeviceError(error)
            expected_rev = reply.get("state_rev")
            pending = None
            check()

        async def set_output(enabled):
            nonlocal expected_enabled
            check()
            args, revision = {}, None
            if enabled:
                _, voltage, current = profile
                revision = expected_rev
                if type(revision) is not int or not 0 <= revision <= 0xFFFFFFFF:
                    raise DeviceError("RELAY_OUTPUT_CHANGED")
                args = {"voltage_mV": voltage, "current_mA": current, "enabled": True}
            reply = await write("output", "set_output" if enabled else "output_off", args, revision)
            expected_enabled = enabled
            accept(reply, "enabled", enabled, "RELAY_OUTPUT_READBACK")

        try:
            check()
            for index, step in enumerate(steps, 1):
                check()
                self.worker.relay_progress.emit(index, len(steps), step.wait_ms)
                deadline = time.monotonic() + step.wait_ms / 1000
                while (remaining := deadline - time.monotonic()) > 0:
                    await asyncio.sleep(min(remaining, 0.1))
                    check()
                if step.output is False:
                    await set_output(False)
                for channel in step.order:
                    state = step.k1 if channel == 1 else step.k2
                    if state is None:
                        continue
                    check()
                    reply = await write(channel, "set_relay", {"channel": channel, "enabled": state}, None)
                    accept(reply, f"relay{channel}", state, "RELAY_READBACK")
                if step.output is True:
                    await set_output(True)
                done = index
        except Exception as error:
            return {"done": done, "total": len(steps), "pending": pending,
                    "error": str(error) or "LINK_ERROR"}
        return {"done": done, "total": len(steps), "pending": None, "error": ""}

    async def apply_protection(self, group, revision, operations):
        """Apply requested blocks in order, carrying the verified revision forward."""
        link = self.link
        verified = []
        for operation, args in operations:
            try:
                if link is None or self.link is not link or not self.ready:
                    raise DeviceError("LINK_ERROR")
                reply = await self.change(operation, args, revision)
                applied = reply.get("applied", {})
                protection = reply.get("protection", {})
                next_revision = reply.get("state_rev")
                if (applied.get("group") != group or applied.get("enabled") is not False
                        or type(next_revision) is not int
                        or any(type(protection.get(key)) is not int or protection[key] != value
                               for key, value in args.items())):
                    raise DeviceError("READBACK_MISMATCH")
            except Exception as error:
                return {"group": group, "verified": verified, "error": str(error) or "LINK_ERROR"}
            verified.append(operation)
            revision = next_revision
        return {"group": group, "verified": verified, "error": ""}

    async def read_diagnostics(self):
        if not self.ready or self.link is None or self.link.name != "usb":
            raise DeviceError("DIAG_USB")
        if self.info.get("diag_log") is not True:
            raise DeviceError("DIAG_UNSUPPORTED")
        if self.updating or self.diagnosing:
            raise DeviceError("BUSY")
        link = self.link
        firmware = self.info.get("firmware", "")
        self.diagnosing = True
        try:
            async def read(op, args):
                for _ in range(5):
                    # Limit serial bandwidth use and give control traffic priority.
                    await asyncio.sleep(0.12)
                    if self.link is not link or not self.ready or self.closing:
                        raise DeviceError("LINK_ERROR")
                    if self.pending:
                        continue
                    try:
                        reply = await self.call(op, args)
                    except DeviceError as error:
                        if error.code == "DIAG_BUSY":
                            continue
                        raise
                    if self.link is not link or not self.ready or self.closing:
                        raise DeviceError("LINK_ERROR")
                    return reply
                raise DeviceError("DIAG_BUSY")

            snapshot = await read_snapshot(read)
            device = self.info.get("device_id")
            if self.last_ble_recovery and device and hash(device) == self.last_ble_recovery[0]:
                snapshot["pc_ble_recovery"] = self.last_ble_recovery[1]
            return snapshot, firmware
        except InvalidDiagnosticReply as error:
            raise DeviceError("DIAG_PROTOCOL") from error
        finally:
            self.diagnosing = False

    async def update_firmware(self, image, cancelled, *, expected_link=None):
        if expected_link is not None and self.link is not expected_link:
            raise DeviceError("OTA_DEVICE")
        if not self.ready or self.updating or self.diagnosing:
            raise DeviceError("BUSY")
        link = self.link
        mode = link.name
        target = link.port.port if mode == "usb" else link.target
        device_id = self.info["device_id"]
        size = len(image.data)
        self.updating = True
        started = committed = False
        try:
            status = (await self.call("ota_info"))["data"]
            slot = status.get("next_slot")
            if not slot or not 0 < size <= status.get("max_size", 0):
                raise DeviceError("OTA_NO_SLOT")
            if status.get("busy") or status.get("pending_verify"):
                raise DeviceError("OTA_BUSY")
            if not status.get("outputs_off"):
                raise DeviceError("OTA_OUTPUT")
            if cancelled():
                raise DeviceError("OTA_CANCELLED")
            chunk_size = status.get("max_chunk", 0)
            if not 324 <= chunk_size <= 600:
                raise DeviceError("OTA_PROTOCOL")
            started = True
            await self.call("ota_begin", {"size": size, "sha256": image.digest})
            self.worker.update_progress.emit(0, size, "transfer")
            for offset in range(0, size, chunk_size):
                if cancelled():
                    raise DeviceError("OTA_CANCELLED")
                chunk = image.data[offset:offset + chunk_size]
                args = {"offset": offset, "data": b64encode(chunk).decode("ascii")}
                try:
                    reply = await self.call("ota_write", args)
                except DeviceError as error:
                    if error.code != "REPLY_TIMEOUT" or self.link is not link or cancelled():
                        raise
                    reply = await self.call("ota_write", args)
                written = offset + len(chunk)
                if reply.get("data", {}).get("offset") != written:
                    raise DeviceError("OTA_PROTOCOL")
                if written * 100 // size != offset * 100 // size:
                    self.worker.update_progress.emit(written, size, "transfer")
            if cancelled():
                raise DeviceError("OTA_CANCELLED")
            self.worker.update_progress.emit(size, size, "restart")
            try:
                await self.call("ota_finish")
            except DeviceError as error:
                if error.code not in ("REPLY_TIMEOUT", "LINK_ERROR"):
                    raise
            except (OSError, BleakError):
                pass
            committed = True
            return await self.confirm_update(mode, target, device_id, image.version, slot)
        finally:
            if started and not committed and self.link is link and not self.closing:
                try:
                    await self.call("ota_abort")
                except (DeviceError, OSError, BleakError):
                    pass
            self.updating = False

    async def confirm_update(self, mode, target, device_id, version, slot):
        await self.close(graceful=False)
        await asyncio.sleep(2)
        deadline = time.monotonic() + 80
        address = target if isinstance(target, str) else getattr(target, "address", None)
        attempts = 0
        confirmed = False
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if self.closing:
                    await asyncio.sleep(0.25)
                    continue
                try:
                    async with asyncio.timeout(min(30, remaining)):
                        if not self.link:
                            attempts += 1
                            if mode == "ble" and address and attempts % 2 == 0:
                                target = await _refresh_ble_target(target, address)
                            # Check identity and read back outputs before publishing this session.
                            await self.connect(mode, target, expected_device=device_id)
                        if self.info.get("device_id") != device_id:
                            raise DeviceError("OTA_DEVICE")
                        status = (await self.call("ota_info"))["data"]
                        if status.get("slot") == slot and self.info.get("firmware") == version:
                            await self.call("ota_confirm", {"slot": slot})
                            confirmed = True
                            return {"firmware": version, "slot": slot}
                except DeviceError as error:
                    if error.code == "OTA_DEVICE":
                        raise
                    if error.code in ("BUSY", "OTA_OUTPUT"):
                        await asyncio.sleep(0.5)
                        continue
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                except (OSError, BleakError, TimeoutError):
                    pass
                await self.close(graceful=False)
                await asyncio.sleep(1)
            raise DeviceError("OTA_BOOT")
        finally:
            # A connected device may still be waiting to roll back.
            if not confirmed:
                await self.close(graceful=False)

    async def monitor_link(self, link):
        while self.ready and self.link is link:
            await asyncio.sleep(1)
            if self.updating or self.link is not link:
                continue
            probe = self.unanswered_ble_request
            if probe is not None or time.monotonic() - self.time_received > 6:
                try:
                    # One bounded read, never a replay of the failed operation.
                    # On failure use ordinary recovery, including new subscriptions.
                    reply = await self.call("get_state")
                    if self.link is not link or not self.ready:
                        return
                    if probe is not None:
                        self._check_readback(reply, require_fresh=True)
                        if probe == self.unanswered_ble_request:
                            self.unanswered_ble_request = None
                except Exception:
                    self.lost(link, "设备状态读取超时")
                    return
            if ((self.info.get("sx_model_raw") is None or self.info.get("sx_version_raw", 0) is None)
                    and self.latest.get("measured", {}).get("fresh")):
                try:
                    epoch = self.relay_epoch
                    info = (await self.call("get_info"))["data"]
                    if (self.link is not link or not self.ready or epoch != self.relay_epoch
                            or info.get("device_id") != self.info.get("device_id")):
                        continue
                    self.info = info
                    self.worker.info_updated.emit(self.info)
                except Exception:
                    pass

    def lost(self, link, reason):
        if self.link is not link or self.closing or self.lost_link is link:
            return
        self.lost_link = link
        was_ready = self.ready
        self.ready = False
        self.relay_epoch += 1
        device = self.info.get("device_id")
        if (was_ready and link.name == "ble" and device and retains_outputs(self.info)
                and not self.updating and not self.recovery_task
                and not getattr(self.worker, "suspend_auto_recovery", False)):
            self.recovery_task = asyncio.create_task(self.recover_ble(link.target, device, reason))
        else:
            asyncio.create_task(self.close(graceful=False, reason=reason))

    async def recover_ble(self, target, device, reason):
        self.worker.recovery.emit(True, "蓝牙已断开，正在自动重连；主输出和继电器状态待查。")
        message = "蓝牙自动重连未成功，请手动连接。"
        report = {"started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "outcome": "failed", "attempts": []}
        try:
            await self.close(graceful=False, reason=reason)
            address = target if isinstance(target, str) else getattr(target, "address", None)
            for attempt, delay in enumerate(BLE_RECOVERY_DELAYS):
                await asyncio.sleep(delay)
                self.recovery_stage = "建立蓝牙连接"
                problem = ""
                try:
                    async with asyncio.timeout(30):
                        # Keep the first attempt fast. Refresh a stale WinRT
                        # device on alternate retries, matching only its address.
                        if address and attempt % 2:
                            self.recovery_stage = "重新扫描原设备"
                            target = await _refresh_ble_target(target, address)
                            self.recovery_stage = "建立蓝牙连接"
                        await self.connect("ble", target, expected_device=device, recovery=True)
                except (asyncio.CancelledError, DeviceError, BleakError, OSError, TimeoutError) as error:
                    # WinRT may cancel an individual GATT operation without
                    # the user cancelling the surrounding recovery task.
                    if isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling():
                        problem = "已取消"
                        raise
                    problem = _recovery_problem(error)
                    if isinstance(error, DeviceError) and error.code == "OTA_DEVICE":
                        report["outcome"] = "wrong_device"
                        message = "重连目标不是原设备，已停止。"
                        break
                    message = f"蓝牙自动重连失败，{self.recovery_stage}时{problem}。请重新扫描连接。"
                else:
                    report["outcome"] = "success"
                    message = "蓝牙已重连并读回状态，监看已恢复；中断的操作不会重放。"
                    break
                finally:
                    report["attempts"].append({"attempt": attempt + 1, "stage": self.recovery_stage,
                                               "reason": problem})
        except asyncio.CancelledError:
            report["outcome"] = "cancelled"
            message = "已取消蓝牙自动重连。"
            raise
        finally:
            # Use a process-local match key only to avoid attaching a PC log
            # to a different unit's USB export. Never export this key.
            self.last_ble_recovery = (hash(device), report)
            self.recovery_task = None
            self.worker.recovery.emit(False, message)

    async def close(self, graceful=True, reason=""):
        if graceful and self.recovery_task and self.recovery_task is not asyncio.current_task():
            task = self.recovery_task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self.recovery_task is task:
                self.recovery_task = None
                self.worker.recovery.emit(False, "已取消蓝牙自动重连。")
        if self.closing or not self.link:
            return
        self.closing = True
        self.ready = False
        link = self.link
        if self.monitor:
            self.monitor.cancel()
            self.monitor = None
        try:
            if graceful and self.info.get("direct_control"):
                try:
                    await self.call("disconnect")
                except Exception:
                    reason = ("连接已关闭，设备未应答断开确认" if retains_outputs(self.info)
                              else "连接已关闭，ESP32 将在心跳超时后关断本次开启的输出")
        finally:
            self.link = None
            if self.heartbeat:
                self.heartbeat.cancel()
                self.heartbeat = None
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(DeviceError("LINK_ERROR"))
            cleanup = asyncio.create_task(asyncio.wait_for(link.close(), timeout=5))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.gather(cleanup, return_exceptions=True)
                if asyncio.current_task().cancelling():
                    raise
                if not reason:
                    reason = "设备连接已失效"
            except Exception:
                if not reason:
                    reason = "设备连接已失效"
            finally:
                self.closing = False
                self.worker.disconnected.emit(reason)
        return not reason


class LinkWorker(QObject):
    connected = Signal(object, object)
    info_updated = Signal(object)
    disconnected = Signal(str)
    recovery = Signal(bool, str)
    suspend_auto_recovery = False
    state = Signal(object, float, bool)
    notice = Signal(str, str)
    relay_progress = Signal(int, int, int)
    update_progress = Signal(int, int, str)
    finished = Signal(str, object, str)

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.client = Client(self)
        self.thread = threading.Thread(target=self.run, name="PowerModule link", daemon=True)
        self.thread.start()

    def run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()
        tasks = asyncio.all_tasks(self.loop)
        for task in tasks:
            task.cancel()
        if tasks:
            self.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        self.loop.close()

    def submit(self, action, coroutine):
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)

        def finished(result):
            try:
                self.finished.emit(action, result.result(), "")
            except Exception as error:
                self.finished.emit(action, None, str(error) or "LINK_ERROR")

        future.add_done_callback(finished)

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
