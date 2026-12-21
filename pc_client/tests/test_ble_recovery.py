import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pc_client.connection import Client, DeviceError


class BleRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = Mock(suspend_auto_recovery=False)
        self.client = Client(self.worker)
        self.target = object()
        self.old = SimpleNamespace(name="ble", target=self.target, close=AsyncMock())
        self.client.link = self.old
        self.client.ready = True
        self.client.info = dict(device_id="expected", firmware="1.2.6", direct_control=True)

    async def test_readback_required_before_recovering_only_same_device(self):
        c = self.client
        new = SimpleNamespace(name="ble", close=AsyncMock(), allow_pairing=False)
        async def identify(link):
            c.link = link
            return dict(v=1, device_id="expected", firmware="1.2.6", direct_control=True)
        async def call(operation):
            self.assertEqual(operation, "get_state")
            self.assertFalse(c.ready)
            c.latest = dict(applied=dict(enabled=True, relay1=False, relay2=True), measured=dict(fresh=True))
            return c.latest
        c.identify = AsyncMock(side_effect=identify)
        c.call = AsyncMock(side_effect=call)
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0,)), \
             patch("pc_client.connection.BleLink", return_value=new) as factory:
            c.lost(self.old, "link lost")
            c.lost(self.old, "duplicate callback")
            self.assertFalse(c.ready)
            self.assertEqual(c.relay_epoch, 1)
            await c.recovery_task
        factory.assert_called_once_with(self.target)
        self.assertFalse(new.allow_pairing)
        self.assertTrue(c.ready)
        self.assertTrue(c.latest["applied"]["enabled"])
        c.call.assert_awaited_once_with("get_state")
        self.worker.connected.emit.assert_called_once()
        self.assertEqual(c.last_ble_recovery[1]["outcome"], "success")
        self.assertEqual(c.last_ble_recovery[1]["attempts"][0]["reason"], "")
        await c.close(graceful=False)

    async def test_wrong_identity_stops_without_readback(self):
        c = self.client
        new = SimpleNamespace(name="ble", close=AsyncMock())
        async def identify(link):
            c.link = link
            return dict(v=1, device_id="other", firmware="1.2.6")
        c.identify = AsyncMock(side_effect=identify)
        c.call = AsyncMock()
        with patch("pc_client.connection.BLE_RECOVERY_DELAYS", (0, 0)), \
             patch("pc_client.connection.BleLink", return_value=new) as factory:
            c.lost(self.old, "link lost")
            await c.recovery_task
        factory.assert_called_once_with(self.target)
        c.call.assert_not_awaited()
        self.worker.connected.emit.assert_not_called()
        self.assertFalse(c.ready)
        self.assertEqual(c.last_ble_recovery[1]["outcome"], "wrong_device")
        self.assertEqual(c.last_ble_recovery[1]["attempts"], [
            {"attempt": 1, "stage": "核对设备身份", "reason": "设备身份不匹配"},
        ])

    async def test_cancellation_waits_for_transport_cleanup(self):
        c = self.client
        started, allowed = asyncio.Event(), asyncio.Event()
        async def close_transport():
            started.set()
            await allowed.wait()
        self.old.close = AsyncMock(side_effect=close_transport)
        c.connect = AsyncMock()
        c.lost(self.old, "link lost")
        await asyncio.wait_for(started.wait(), 1)
        cancel = asyncio.create_task(c.close())
        await asyncio.sleep(0)
        self.assertFalse(cancel.done())
        allowed.set()
        await asyncio.wait_for(cancel, 1)
        self.assertIsNone(c.recovery_task)
        self.assertFalse(c.closing)
        self.assertEqual(c.last_ble_recovery[1]["outcome"], "cancelled")
        self.assertFalse(c.last_ble_recovery[1]["attempts"])
        c.connect.assert_not_awaited()

    async def test_ota_loss_does_not_schedule_normal_recovery(self):
        c = self.client
        c.updating = True
        c.lost(self.old, "link lost")
        self.assertIsNone(c.recovery_task)
        for _ in range(8):
            await asyncio.sleep(0)
        self.old.close.assert_awaited_once()

    async def test_background_recovery_rejects_writes(self):
        c = self.client
        c.recovery_task = asyncio.current_task()
        for op in ("set_relay", "set_output", "set_stream_period"):
            with self.assertRaisesRegex(DeviceError, "LINK_ERROR"):
                await c.call(op)
        c.recovery_task = None
