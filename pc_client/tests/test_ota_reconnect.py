"""Boot confirmation and file selection are bound to the chosen power module."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from bleak.exc import BleakError

from pc_client import connection as c
from pc_client.tests.test_update_cache import firmware


class BootConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = Mock()
        self.client = c.Client(self.worker)
        self.client.updating = True
        self.client.monitor_link = AsyncMock()
        self.elapsed = 0
        self.enterContext(patch.object(c, "time", SimpleNamespace(monotonic=lambda: self.elapsed)))
        self.enterContext(patch.object(c.asyncio, "sleep", side_effect=self.advance))
        self.scan = self.enterContext(patch.object(c.BleakScanner, "find_device_by_address"))
        self.address = "AA:BB:CC:DD:EE:01"
        self.target = SimpleNamespace(address=self.address)
        self.scan.return_value = SimpleNamespace(address=self.address)
        self.info = dict(v=1, device_id="original", firmware="1.2.8")
        self.slot = "app1"
        self.confirm_error = None
        self.client.call = AsyncMock(side_effect=self.reply)
        self.client.identify = AsyncMock(side_effect=self.identify)

    async def asyncTearDown(self):
        await self.client.close(graceful=False)

    async def advance(self, seconds):
        self.elapsed += seconds
        self.assertLess(self.elapsed, 90)

    async def identify(self, link):
        self.client.link = link
        link.close = AsyncMock()
        if getattr(link, "target", None) is self.target:
            raise BleakError("stale device")
        return self.info

    async def reply(self, operation, args=None):
        if operation == "get_state":
            self.client.latest = dict(measured=dict(fresh=True), applied=dict(enabled=False, relay1=False, relay2=False))
            return self.client.latest
        if operation == "ota_info":
            return dict(data=dict(slot=self.slot, pending_verify=True))
        self.assertEqual(operation, "ota_confirm")
        self.assertEqual(args, {"slot": "app1"})
        if self.confirm_error:
            raise c.DeviceError(self.confirm_error)
        return {}

    async def confirm(self, mode="ble"):
        return await self.client.confirm_update(mode, self.target if mode == "ble" else "COM4",
                                                "original", "1.2.8", "app1")

    async def test_stale_ble_device_is_rediscovered_without_pairing(self):
        self.assertEqual(await self.confirm(), {"firmware": "1.2.8", "slot": "app1"})
        self.scan.assert_awaited_once_with(self.address, timeout=3, service_uuids=[c.SERVICE])
        self.assertTrue(self.client.ready)
        self.assertIs(self.client.link.target, self.scan.return_value)
        self.assertFalse(self.client.link.allow_pairing)
        self.assertEqual(self.client.call.await_args_list, [
            call("get_state"), call("ota_info"), call("ota_confirm", {"slot": "app1"})])

    async def test_mismatched_address_is_not_followed(self):
        self.scan.return_value = SimpleNamespace(address="AA:BB:CC:DD:EE:02")
        with self.assertRaisesRegex(c.DeviceError, "OTA_BOOT"):
            await self.confirm()
        self.assertFalse(self.client.ready)
        self.client.call.assert_not_awaited()

    async def test_wrong_device_stops_before_readback_or_confirmation(self):
        self.info["device_id"] = "another"
        with self.assertRaisesRegex(c.DeviceError, "OTA_DEVICE"):
            await self.confirm("usb")
        self.scan.assert_not_awaited()
        self.worker.connected.emit.assert_not_called()
        self.client.call.assert_not_awaited()
        self.assertIsNone(self.client.link)

    async def test_wrong_slot_or_version_cannot_be_confirmed(self):
        for slot, version in (("app0", "1.2.8"), ("app1", "1.2.7")):
            with self.subTest(slot=slot, firmware=version):
                self.slot = slot
                self.info["firmware"] = version
                self.elapsed = 0
                with self.assertRaisesRegex(c.DeviceError, "OTA_BOOT"):
                    await self.confirm("usb")
                self.assertFalse(any(a.args[0] == "ota_confirm" for a in self.client.call.await_args_list))
                self.assertFalse(self.client.ready)
                self.assertIsNone(self.client.link)

    async def test_pending_boot_timeout_closes_session_without_graceful_command(self):
        for code in ("BUSY", "OTA_OUTPUT"):
            with self.subTest(code=code):
                self.confirm_error = code
                self.elapsed = 0
                with self.assertRaisesRegex(c.DeviceError, "OTA_BOOT"):
                    await self.confirm("usb")
                self.assertFalse(self.client.ready)
                self.assertIsNone(self.client.link)
                self.assertIsNone(self.client.monitor)
                self.worker.disconnected.emit.assert_called_with("")
                self.assertFalse(any(a.args[0] == "disconnect" for a in self.client.call.await_args_list))

    async def test_scheduled_transfer_does_not_start_after_session_change(self):
        self.client.updating = False
        self.client.ready = True
        self.client.link = SimpleNamespace(close=AsyncMock())
        with self.assertRaisesRegex(c.DeviceError, "OTA_DEVICE"):
            await self.client.update_firmware(None, None, expected_link=object())
        self.client.call.assert_not_awaited()


class FirmwareDialogTests(unittest.TestCase):
    def setUp(self):
        from pc_client.app import Window
        self.start = Window.start_firmware_update
        self.path = Path(self.enterContext(TemporaryDirectory())) / "firmware.bin"
        self.path.write_bytes(firmware("1.2.8"))
        self.window = Mock(info=dict(device_id="PM-A", firmware="1.2.7"))
        self.window.worker.client.link = object()
        self.window.firmware_upgrade_allowed.return_value = True

    def test_disconnect_inside_file_picker_does_not_access_missing_device(self):
        def choose(*_):
            self.window.info = {}
            self.window.worker.client.link = None
            return str(self.path), ""

        with patch("pc_client.app.QFileDialog.getOpenFileName", side_effect=choose), \
                patch("pc_client.app.QMessageBox.question") as ask:
            self.assertFalse(self.start(self.window))
            ask.assert_not_called()
        self.window.launch.assert_not_called()

    def test_dialog_does_not_allow_confirming_a_new_connection_to_same_device(self):
        from pc_client.app import QMessageBox

        def confirm(*_):
            self.window.worker.client.link = object()
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm):
            self.assertFalse(self.start(self.window, str(self.path)))
        self.window.launch.assert_not_called()
