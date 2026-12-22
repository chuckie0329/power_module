"""Exercise the actual BLE framers and client without requiring a radio."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bleak.exc import BleakError

from pc_client.connection import BleLink, Client, DeviceError
from pc_client.diagnostics import serialize
from pc_client.protocol import COMMAND, RESPONSE, SERVICE, STATE, Fragments, decode, encode, fragments


class Peripheral:
    """WinRT can report a larger MTU than the one used for indications."""

    def __init__(self, *actions, peer_mtu=247):
        self.mtu_size = 247
        self.peer_mtu = peer_mtu
        self.actions = iter(actions)
        self.requests = []
        self.sizes = []
        self.callbacks = {}
        self.subscriptions = []
        self.reader = Fragments()
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()

    async def start_notify(self, uuid, callback):
        assert uuid not in self.callbacks
        self.callbacks[uuid] = callback
        self.subscriptions.append(uuid)

    async def stop_notify(self, uuid):
        del self.callbacks[uuid]
        self.subscriptions.append(("stop", uuid))

    def reply(self, message, mtu):
        for frame in fragments(encode(message), len(self.requests), mtu):
            self.callbacks[RESPONSE](None, frame)

    async def write_gatt_char(self, uuid, frame, response):
        assert uuid == COMMAND and response
        if self.reader.message is None:
            self.sizes.append([])
        self.sizes[-1].append(len(frame))
        line = self.reader.feed(frame)
        if line is None:
            return
        request = decode(line)
        self.requests.append(request)
        action = next(self.actions)
        if action == "silent":
            return
        if action == "fragment":
            self.reply(dict(v=1, type="reply", id=None, ok=False, fault=dict(code="BAD_FRAGMENT")), 247)
            return
        reply = dict(v=1, type="reply", id=request["id"], ok=True, uptime_ms=len(self.requests),
                     applied=dict(enabled=False, relay1=True, relay2=False), measured=dict(fresh=action != "stale"))
        if request["op"] == "get_info":
            reply["data"] = dict(v=1, firmware="1.2.7", direct_control=True, device_id="original",
                                 capabilities="x" * 180)
        if action == "unmatched":
            self.reply(dict(reply, id=request["id"] - 1), 247)
        self.reply(reply, self.peer_mtu)

    @property
    def operations(self):
        return [r["op"] for r in self.requests]


class HandshakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = Mock(suspend_auto_recovery=False)
        self.client = Client(self.worker)
        self.enterContext(patch.object(BleLink, "timeout", .08))
        self.factory = self.enterContext(patch("pc_client.connection.BleakClient"))

    async def asyncTearDown(self):
        await self.client.close(graceful=False)

    async def test_small_initial_frames_then_verified_throughput_without_state_notifications(self):
        gatt = self.factory.return_value = Peripheral("ok", "ok", "ok")
        await self.client.connect("ble", "original", expected_device="original", recovery=True)
        self.assertTrue(self.client.ready)
        self.assertEqual(gatt.operations, ["get_info", "get_state"])
        self.assertEqual(max(gatt.sizes[0]), 20)
        self.assertEqual(len(gatt.sizes[1]), 1)
        await self.client.call("ota_write", {"offset": 0, "data": "a" * 800})
        self.assertEqual(max(gatt.sizes[2]), 244)

    async def test_mtu_is_per_session_bounded_by_local_mtu_and_matched_replies_only(self):
        fast = Peripheral("ok", "ok")
        slow = Peripheral("unmatched", "ok", peer_mtu=23)
        self.factory.side_effect = [fast, slow]
        await self.client.connect("ble", "original")
        fast.mtu_size = 64
        await self.client.call("get_state")
        self.assertEqual(max(fast.sizes[-1]), 61)
        await self.client.close(graceful=False)
        await self.client.connect("ble", "original")
        await self.client.call("get_state")
        self.assertEqual([max(s) for s in slow.sizes], [20, 20])

    async def test_idless_fragment_error_retries_only_handshake_with_fresh_id(self):
        gatt = self.factory.return_value = Peripheral("ok", "fragment", "ok", "fragment")
        await self.client.connect("ble", "original", expected_device="original", recovery=True)
        self.assertEqual(gatt.operations, ["get_info", "get_state", "get_state"])
        self.assertNotEqual(gatt.requests[1]["id"], gatt.requests[2]["id"])
        self.assertEqual(max(gatt.sizes[2]), 20)
        self.assertEqual(gatt.subscriptions, [RESPONSE, STATE])
        with self.assertRaisesRegex(DeviceError, "REPLY_TIMEOUT"):
            await self.client.change("set_relay", {"channel": 1, "enabled": False}, 1)
        self.assertEqual(gatt.operations.count("set_relay"), 1)
        self.assertFalse(self.client.pending)

    async def test_timeout_resubscribes_response_only_once_and_ignores_old_request(self):
        gatt = self.factory.return_value = Peripheral("silent", "unmatched", peer_mtu=23)
        await self.client.connect("ble", "original")
        self.assertEqual(gatt.operations, ["get_info", "get_info"])
        self.assertEqual(gatt.subscriptions, [RESPONSE, STATE, ("stop", RESPONSE), RESPONSE])
        self.assertEqual(self.client.link.command_mtu, 23)

    async def test_repeated_idless_fragment_error_is_bounded(self):
        gatt = self.factory.return_value = Peripheral("fragment", "fragment")
        with self.assertRaisesRegex(DeviceError, "BAD_FRAGMENT"):
            await self.client.connect("ble", "original")
        self.assertEqual(gatt.operations, ["get_info", "get_info"])
        self.assertIsNone(self.client.handshake_waiter)
        self.assertFalse(self.client.ready)
        gatt.disconnect.assert_awaited_once()

    async def test_rescan_uses_original_address_and_still_requires_fresh_readback(self):
        old = SimpleNamespace(address="12:34:56:78:9A:BC")
        fresh = SimpleNamespace(address=old.address)
        broken = Peripheral()
        broken.connect.side_effect = BleakError("private detail")
        retried = Peripheral("ok", "stale")
        self.factory.side_effect = [broken, retried]
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0, 0)), patch(
            "pc_client.connection.BleakScanner.find_device_by_address", return_value=fresh
        ) as scan:
            await self.client.recover_ble(old, "original", "disconnected")
        scan.assert_awaited_once_with(old.address, timeout=3, service_uuids=[SERVICE])
        self.assertIs(self.factory.call_args.args[0], fresh)
        self.assertFalse(self.client.ready)
        self.worker.connected.emit.assert_not_called()
        message = self.worker.recovery.emit.call_args.args[1]
        self.assertIn("读回设备状态", message)
        self.assertIn("已过期", message)
        self.client.link = SimpleNamespace(name="usb", close=AsyncMock())
        self.client.ready = True
        self.client.info = dict(device_id="original", firmware="1.2.7", diag_log=True)
        header = dict(schema=1, boot_id=8, oldest=1, next=1, capacity=64)
        with patch.object(self.client, "call", AsyncMock(return_value={"data": header})):
            snapshot, firmware = await self.client.read_diagnostics()
            self.client.info["device_id"] = "another"
            unrelated, _ = await self.client.read_diagnostics()
        self.assertNotIn("pc_ble_recovery", unrelated)
        payload = serialize(snapshot, firmware, "test").decode()
        for sensitive in (old.address, "original", "private detail", "get_info", "get_state", "device_id"):
            self.assertNotIn(sensitive, payload)
        exported = json.loads(payload)
        self.assertEqual(exported["events"], [])
        report = exported["pc_ble_recovery"]
        self.assertEqual(set(report), {"started_at_utc", "outcome", "attempts"})
        self.assertEqual(report["outcome"], "failed")
        self.assertEqual(report["attempts"], [
            {"attempt": 1, "stage": "建立蓝牙连接和发现服务", "reason": "系统蓝牙服务返回错误"},
            {"attempt": 2, "stage": "读回设备状态", "reason": "测量数据已过期"},
        ])

    async def test_subscription_error_reports_stage_without_raw_exception(self):
        gatt = self.factory.return_value = Peripheral()
        gatt.start_notify = AsyncMock(side_effect=BleakError("private detail"))
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0,)):
            await self.client.recover_ble("original", "original", "disconnected")
        message = self.worker.recovery.emit.call_args.args[1]
        self.assertIn("订阅命令应答", message)
        self.assertIn("蓝牙服务", message)
        self.assertNotIn("private detail", message)
        self.assertFalse(gatt.requests)

    async def test_live_state_cannot_clear_reply_timeout_but_matched_readback_can(self):
        peer = self.factory.return_value = Peripheral("ok", "silent", "ok", "ok", "ok", "ok")
        c = self.client
        await c.connect("ble", "original")
        c.info["sx_model_raw"] = 4008
        with self.assertRaisesRegex(DeviceError, "REPLY_TIMEOUT"):
            await c.change("set_relay", {"channel": 1, "enabled": True}, None)
        stale_id = peer.requests[-1]["id"]
        peer.reply(dict(v=1, type="reply", id=stale_id, ok=True), 247)
        state = dict(v=1, type="state", uptime_ms=3, applied=dict(enabled=False, relay1=True, relay2=False),
                     measured=dict(fresh=True))
        for packet in fragments(encode(state), 7, 247):
            peer.callbacks[STATE](None, packet)
        self.worker.state.emit.assert_called_once()
        for op in ("set_output", "set_relay", "set_stream_period"):
            with self.assertRaisesRegex(DeviceError, "BLE_CHECKING_REPLY"):
                await c.call(op)
        # The safety paths must remain available even with an uncertain result.
        await c.call("output_off")
        await c.call("all_off")
        self.assertEqual(c.unanswered_ble_request, stale_id)
        async with asyncio.timeout(3):
            while c.unanswered_ble_request is not None:
                await asyncio.sleep(.01)
        await c.call("set_stream_period", {"period_ms": 200})
        self.assertEqual(peer.operations, [
            "get_info", "set_relay", "output_off", "all_off", "get_state", "set_stream_period",
        ])
        self.worker.recovery.emit.assert_not_called()

    async def test_failed_probe_reconnects_with_read_only_handshake_without_replaying(self):
        peer, restored = Peripheral("ok", "silent", "silent"), Peripheral("ok", "ok")
        self.factory.side_effect = [peer, restored]
        c = self.client
        await c.connect("ble", "original")
        connected = asyncio.Event()
        self.worker.connected.emit.side_effect = lambda *_: connected.set()
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0,)):
            with self.assertRaisesRegex(DeviceError, "REPLY_TIMEOUT"):
                await c.change("set_output", {"enabled": True}, 1)
            await asyncio.wait_for(connected.wait(), 3)
        self.assertEqual(peer.operations, ["get_info", "set_output", "get_state"])
        self.assertEqual(restored.operations, ["get_info", "get_state"])
        self.assertEqual(restored.subscriptions, [RESPONSE, STATE])
        self.assertTrue(c.ready)
        self.assertIsNone(c.unanswered_ble_request)
        self.assertEqual(c.last_ble_recovery[1]["outcome"], "success")

    async def test_queued_command_rechecks_reply_health_after_send_lock(self):
        peer = self.factory.return_value = Peripheral("ok", "silent")
        c = self.client
        await c.connect("ble", "original")
        first = asyncio.create_task(c.call("set_relay"))
        await asyncio.sleep(0)
        async with c.link.lock:
            c.link.timeout = 1
            queued = asyncio.create_task(c.call("set_output"))
            await asyncio.sleep(0)
            self.assertEqual(len(c.pending), 2)
            with self.assertRaisesRegex(DeviceError, "REPLY_TIMEOUT"):
                await first
        with self.assertRaisesRegex(DeviceError, "BLE_CHECKING_REPLY"):
            await queued
        self.assertEqual(peer.operations, ["get_info", "set_relay"])

    async def test_winrt_cancel_does_not_cancel_recovery_task(self):
        old, broken, healthy = Peripheral("ok"), Peripheral(), Peripheral("ok", "ok")
        old.disconnect.side_effect = asyncio.CancelledError()
        broken.connect.side_effect = asyncio.CancelledError()
        self.factory.side_effect = [old, broken, healthy]
        c = self.client
        await c.connect("ble", "original")
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0, 0)), patch(
            "pc_client.connection.BleakScanner.find_device_by_address", return_value=None
        ):
            c.lost(c.link, "disconnected")
            await c.recovery_task
        report = c.last_ble_recovery[1]
        self.assertEqual(report["outcome"], "success")
        self.assertEqual(len(report["attempts"]), 2)
        self.assertIn("系统取消", report["attempts"][0]["reason"])
        self.assertEqual(healthy.operations, ["get_info", "get_state"])

    async def test_user_cancel_during_connect_abandons_recovery(self):
        started = asyncio.Event()

        async def pending():
            started.set()
            await asyncio.Event().wait()

        old, retry = Peripheral("ok"), Peripheral()
        retry.connect.side_effect = pending
        self.factory.side_effect = [old, retry]
        c = self.client
        await c.connect("ble", "original")
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0, 0)):
            c.lost(c.link, "disconnected")
            await asyncio.wait_for(started.wait(), 1)
            await c.close()
        retry.disconnect.assert_awaited_once()
        self.assertEqual(c.last_ble_recovery[1]["outcome"], "cancelled")
        self.assertIsNone(c.link)
        self.assertIsNone(c.recovery_task)
        self.assertEqual(self.factory.call_count, 2)
