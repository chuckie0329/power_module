"""Exercise the upgrade window with real Qt signals and a simulated BLE link."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from pc_client import pc_upgrade as h
from pc_client.app import Window, start_pc_handoff
from pc_client.connection import LinkWorker
from pc_client.theme import icon


class SimulatedWorker(LinkWorker):
    def __init__(self):
        # Retain the production Qt signals without starting a thread or radio.
        QObject.__init__(self)
        self.client = Mock(unanswered_ble_request=None)
        self.submit = Mock()
        self.stop = Mock()


class PcSwitchWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = root / h.TX_DIR
        self.folder.mkdir()
        resume = {"mode": "ble", "target": "00:01:02:03:04:05", "device_id": "PM-test"}
        self.handoff = h.Handoff(self.folder, root / h.CANONICAL, 42, resume)
        self.exited = self.enterContext(patch.object(h, "_exited", return_value=False))
        self.close_handle = self.enterContext(patch.object(h, "_close"))
        self.mcp_service = self.enterContext(patch("pc_client.mcp_control.LocalMcp"))
        with patch("pc_client.app.LinkWorker", SimulatedWorker), patch("pc_client.app.usb_ports", return_value=[]):
            self.window = Window()
        self.addCleanup(self.finish_window)
        self.window.setWindowIcon(icon())
        self.window.show()
        self.worker = self.window.worker
        self.info = dict(device_id="PM-test", firmware="1.2.8", direct_control=True, group_select=True)
        self.state = dict(state_rev=1, uptime_ms=1200, mode="off", measured=dict(fresh=True),
                          applied=dict(group=0, voltage_mV=3000, current_mA=1000,
                                       enabled=False, relay1=False, relay2=False))
        self.application = Mock()

    def start_switch(self):
        self.timer = start_pc_handoff(self.window, self.handoff, self.application)
        self.addCleanup(self.timer.stop)
        self.app.processEvents()  # Run the scheduled resume without sleeping for the poll interval.
        self.worker.client.connect.assert_called_once_with("ble", self.handoff.resume["target"], expected_device="PM-test")
        self.worker.submit.assert_called_once_with("pc-reconnect", self.worker.client.connect.return_value)

    def connect_successor(self):
        self.start_switch()
        self.worker.connected.emit(self.info, self.state)
        self.worker.finished.emit("pc-reconnect", None, "")
        self.assertTrue((self.folder / "ready").is_file())

    def finish_window(self):
        self.window.pc_handoff = False
        self.window.info = {}
        self.window.jobs.clear()
        self.window.close()

    def test_success_unlocks_controls_before_helper_exits_and_cleanup_preserves_new_messages(self):
        self.connect_successor()
        w = self.window
        self.timer.timeout.emit()
        self.assertTrue(w.pc_handoff)
        self.mcp_service.assert_not_called()
        self.assertTrue(self.worker.suspend_auto_recovery)
        self.assertFalse(w.isEnabled())
        self.assertEqual(w.link_badge.text(), "升级确认中")
        self.assertNotIn("可以直接操作", w.message.text())
        self.assertFalse(w.apply_output.isEnabled())
        self.assertFalse(w.relay[1].isEnabled())

        h._mark(self.folder, "success")
        self.timer.timeout.emit()
        self.assertTrue(self.timer.isActive())
        self.assertTrue(w.pc_cleanup)
        self.assertFalse(w.pc_handoff)
        self.assertFalse(self.worker.suspend_auto_recovery)
        self.assertTrue(w.isEnabled())
        self.mcp_service.assert_called_once()
        self.assertEqual(w.link_badge.text(), "已连接")
        self.assertTrue(w.apply_output.isEnabled())
        self.assertTrue(w.relay[1].isEnabled())
        self.assertTrue(w.connect_button.isEnabled())
        self.close_handle.assert_not_called()

        self.worker.disconnected.emit("蓝牙已断开")
        self.timer.timeout.emit()
        self.assertFalse((self.folder / "rejected").exists())
        w.announce("正在重新扫描设备…")
        self.exited.return_value = True
        self.timer.timeout.emit()
        self.assertFalse(self.timer.isActive())
        self.assertFalse(w.pc_cleanup)
        self.close_handle.assert_called_once_with(42)
        self.assertEqual(w.message.text(), "正在重新扫描设备…")
        self.application.exit.assert_not_called()

    def test_abort_before_success_keeps_window_locked_and_stops_without_commands(self):
        self.connect_successor()
        h._mark(self.folder, "abort")
        self.timer.timeout.emit()
        self.assertFalse(self.timer.isActive())
        self.assertFalse(self.window.isEnabled())
        self.assertTrue(self.worker.suspend_auto_recovery)
        self.worker.stop.assert_called_once_with()
        self.application.exit.assert_called_once_with(1)
        self.mcp_service.assert_not_called()
        self.worker.submit.assert_called_once_with("pc-reconnect", self.worker.client.connect.return_value)
        self.worker.client.close.assert_not_called()
        self.worker.client.change.assert_not_called()

    def test_close_during_cleanup_starts_normal_device_disconnect(self):
        self.connect_successor()
        h._mark(self.folder, "success")
        self.timer.timeout.emit()
        self.assertTrue(self.timer.isActive())
        self.window.close()
        self.assertTrue(self.window.exit_requested)
        self.worker.client.close.assert_called_once_with()
        self.worker.submit.assert_called_with("disconnect", self.worker.client.close.return_value)
        self.worker.disconnected.emit("")
        self.worker.finished.emit("disconnect", True, "")
        self.assertTrue(self.window.isHidden())
        self.worker.stop.assert_called_once_with()
        self.assertTrue(self.window.pc_cleanup)
        self.assertFalse((self.folder / "rejected").exists())
        self.worker.client.change.assert_not_called()

    def test_success_only_restores_supported_sampling_once_after_unlock(self):
        self.info.update(stream_period=True, min_stream_period_ms=200, stream_period_ms=500)
        self.connect_successor()
        self.worker.client.set_sampling_period.assert_not_called()
        h._mark(self.folder, "success")
        self.timer.timeout.emit()
        self.timer.timeout.emit()
        self.worker.client.set_sampling_period.assert_called_once_with(200)
        self.worker.finished.emit("采样频率", dict(self.info, stream_period_ms=200), "")
        self.assertEqual(self.window.sampling.currentText(), "5 Hz")
        self.assertEqual(self.window.period_ms, 200)
        self.assertEqual(self.window.requested_period_ms, 50)
        self.assertIn("5 Hz", self.window.message.text())
        self.worker.client.change.assert_not_called()

    def test_rollback_waits_for_reconnect_even_if_helper_has_exited(self):
        self.handoff.recovery = True
        self.exited.return_value = True
        self.start_switch()
        self.timer.timeout.emit()
        self.assertFalse(self.window.isEnabled())
        self.assertTrue(self.worker.suspend_auto_recovery)
        self.close_handle.assert_not_called()
        self.worker.connected.emit(self.info, self.state)
        self.timer.timeout.emit()
        self.assertFalse(self.window.isEnabled())
        self.worker.finished.emit("pc-reconnect", None, "")
        self.timer.timeout.emit()
        self.assertFalse(self.timer.isActive())
        self.assertTrue(self.window.isEnabled())
        self.assertTrue(self.window.apply_output.isEnabled())
        self.assertFalse(self.worker.suspend_auto_recovery)
        self.close_handle.assert_called_once_with(42)

    def test_device_info_alone_does_not_claim_controls_are_ready(self):
        self.worker.connected.emit(self.info, {})
        self.assertEqual(self.window.link_badge.text(), "等待数据")
        self.assertNotIn("可以直接操作", self.window.message.text())
        self.assertFalse(self.window.apply_output.isEnabled())
        self.assertFalse(self.window.relay[1].isEnabled())
        self.assertTrue(self.window.connect_button.isEnabled())
